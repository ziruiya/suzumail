"""SALES-03 返工 R1（GPT MUSTFIX M-01～M-09 关闭断言逐项）。

M-01 不同交易并发同订单只应用一次；M-02 付款交接（容量/锁名）
驱动开户 Saga；M-03 完整资金身份；M-04 退款原子领取与未知保护；
M-05 退款余额与原始交易绑定；M-06 安全关单；M-07 尝试纪律；
M-08 对账完整性与每日汇总；M-09 HTTP 入口严格性。
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest

from sales_api import claims, db as db_mod, orders, payments, provisioning
from sales_api.payments import (
    CilipayClient,
    GatewayError,
    PaymentConfig,
    handle_notify,
)

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from payment_fixtures import KEY, PID, FakeGateway, force_attempt_status, make_unpaid_order, signed_notify


def _force_attempt_status(conn, attempt_id: str, status: str) -> None:
    force_attempt_status(conn, attempt_id, status)
from test_sales03_concurrency import _file_db

CONFIG = PaymentConfig(pid=PID, key=KEY)


def client(fake) -> CilipayClient:
    return CilipayClient(CONFIG, transport=fake)


def job_count(conn, order_no: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM provisioning_jobs WHERE order_id=?",
        (order_no,),
    ).fetchone()["n"]


def paid_order(conn, address: str = "buyer01", amount: int = 990) -> str:
    order_no = make_unpaid_order(conn, address=address, amount_minor=amount)
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(order_no, money=f"{amount // 100}.{amount % 100:02d}"),
        NOW,
    )
    assert body == "success" and outcome.disposition == "APPLIED"
    return order_no


# ---------------------------------------------------------------- M-01


def test_m01_concurrent_distinct_trade_nos_single_application(tmp_path):
    db_path, conn = _file_db(tmp_path, "m01.db")
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    _force_attempt_status(conn, a1["id"], "FAILED")  # 历史：旧单曾判失败
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    _force_attempt_status(conn, a1["id"], "SUBMITTED")  # 旧单实际仍存活
    conn.close()
    params = [
        signed_notify(a1["out_trade_no"],
                      trade_no=fake.orders[a1["out_trade_no"]]["trade_no"]),
        signed_notify(a2["out_trade_no"],
                      trade_no=fake.orders[a2["out_trade_no"]]["trade_no"]),
    ]
    results, errors = [], []

    def work(p):
        c = db_mod.connect(db_path)
        try:
            results.append(handle_notify(c, CONFIG, dict(p), NOW))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            c.close()

    threads = [
        threading.Thread(target=work, args=(params[i % 2],)) for i in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all(body == "success" for body, _ in results)
    conn = db_mod.connect(db_path)
    try:
        dispositions = [
            e["disposition"] for e in payments.list_events(conn, order_no)
        ]
        assert dispositions.count("APPLIED") == 1
        assert dispositions.count("APPLIED_DUPLICATE_PAYMENT") == 1
        assert job_count(conn, order_no) == 1
        refunds = payments.list_refunds(conn, order_no)
        assert len(refunds) == 1
        assert refunds[0]["kind"] == "DUPLICATE_PAYMENT"
    finally:
        conn.close()


# ---------------------------------------------------------------- M-02


def test_m02_notify_drives_provisioning_saga(conn):
    emu = JmapEmulator()
    order_no = make_unpaid_order(conn)
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    assert body == "success" and outcome.disposition == "APPLIED"
    order = orders.get_order(conn, order_no)
    reservation = conn.execute(
        "SELECT status FROM capacity_reservations WHERE id=?",
        (order["capacity_reservation_id"],),
    ).fetchone()
    assert reservation["status"] == "PAID"  # 付款事务内同步转 PAID
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_type"] == "PAID_PROVISIONING"
    job = provisioning.get_job_by_order(conn, order_no)
    assert job is not None
    status = provisioning.run_job(
        conn, make_client(emu), job["job_id"], "w1", NOW, "p0.local"
    )
    assert status == "SUCCEEDED"  # 无需夹具预标任何已付状态
    assert len(emu.accounts) == 1


def test_m02_handover_mismatch_goes_manual_not_enqueued(conn):
    order_no = make_unpaid_order(conn)
    # 模拟归属异常：锁名被改绑到别的订单（资金仍须照常入账）
    conn.execute(
        "UPDATE address_claims SET order_id='SMOTHER' WHERE "
        "normalized_address='buyer01'"
    )
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    assert body == "success" and outcome.disposition == "APPLIED"
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "PAID"  # 真实收款可靠入账
    assert order["fulfillment_status"] == "MANUAL_REVIEW"  # 明确人工状态
    assert job_count(conn, order_no) == 0  # 不按正常路径入队
    alerts = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE "
        "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=?", (order_no,)
    ).fetchone()["n"]
    assert alerts == 1


# ---------------------------------------------------------------- M-03


def test_m03_replay_with_different_amount_is_conflict_not_duplicate(conn):
    order_no = paid_order(conn)
    params = signed_notify(order_no, money="1.00")  # 同交易号、金额不同
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_CONFLICT"


def test_m03_replay_via_other_attempt_is_conflict(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    _force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    _force_attempt_status(conn, a1["id"], "SUBMITTED")
    t1 = fake.orders[a1["out_trade_no"]]["trade_no"]
    body, _ = handle_notify(
        conn, CONFIG, signed_notify(a1["out_trade_no"], trade_no=t1), NOW
    )
    assert body == "success"
    # 同一平台交易号经另一尝试重放：尝试绑定不一致 → 冲突，不回 success
    body, outcome = handle_notify(
        conn, CONFIG, signed_notify(a2["out_trade_no"], trade_no=t1), NOW
    )
    assert body == "fail"
    assert outcome.disposition == "REJECTED_CONFLICT"


def test_m03_notify_trade_no_must_match_mapi_registration(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    body, outcome = handle_notify(
        conn, CONFIG, signed_notify(order_no, trade_no="TFORGED0001"), NOW
    )
    assert body == "fail"
    assert outcome.disposition == "REJECTED_CONFLICT"
    assert orders.get_order(conn, order_no)["payment_status"] == "UNPAID"


# ---------------------------------------------------------------- M-04


class LossyRefundGateway(FakeGateway):
    """远端退款已成功、但响应在传输中丢失（M-04 核心反例）。"""

    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            raise GatewayError("响应传输丢失")
        return super().__call__(method, url, params)


def test_m04_response_lost_refund_never_auto_reexecuted(conn):
    fake = LossyRefundGateway()
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops",
        now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    after = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert after["refund_status"] == "MANUAL_REVIEW"
    assert len(fake.refund_calls) == 1  # 远端已执行一次
    with pytest.raises(ValueError):
        payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert len(fake.refund_calls) == 1  # 绝不自动发出第二次退款


def test_m04_concurrent_execute_single_remote_call(tmp_path):
    db_path, conn = _file_db(tmp_path, "m04.db")
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops",
        now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    refund_id = refund["id"]
    conn.close()
    oks, errors = [], []

    def work():
        c = db_mod.connect(db_path)
        try:
            oks.append(
                payments.execute_refund(c, client(fake), refund_id, NOW)
            )
        except ValueError as exc:
            errors.append(str(exc))
        finally:
            c.close()

    threads = [threading.Thread(target=work) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(oks) == 1 and oks[0]["refund_status"] == "SUCCEEDED"
    assert len(errors) == 19
    assert len(fake.refund_calls) == 1  # 20 并发最多一次远端请求


# ---------------------------------------------------------------- M-05


def test_m05_concurrent_refund_requests_capped(tmp_path):
    db_path, conn = _file_db(tmp_path, "m05.db")
    order_no = make_unpaid_order(conn)
    handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    conn.close()
    created, errors = [], []

    def work():
        c = db_mod.connect(db_path)
        try:
            created.append(
                payments.request_refund(
                    c, order_no=order_no, amount_minor=990,
                    reason_category="LEGAL", requested_by="operator:ops",
                    now=NOW,
                )
            )
        except ValueError as exc:
            errors.append(str(exc))
        finally:
            c.close()

    threads = [threading.Thread(target=work) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(created) == 1  # 10 并发申请只有一笔能占用全额额度
    assert len(errors) == 9


def test_m05_failed_reapproval_rechecks_balance(conn):
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund_a = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops",
        now=NOW,
    )
    payments.approve_refund(conn, refund_a["id"], "operator:ops", NOW)
    fake.refund_response = {"code": -1, "msg": "通道失败"}
    failed = payments.execute_refund(conn, client(fake), refund_a["id"], NOW)
    assert failed["refund_status"] == "FAILED"
    # FAILED 不占额度：退款 B 可申请并成功退全款
    refund_b = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="SERVICE_FAULT", requested_by="operator:ops",
        now=NOW,
    )
    payments.approve_refund(conn, refund_b["id"], "operator:ops", NOW)
    fake.refund_response = {"code": 0, "msg": "退款成功"}
    done = payments.execute_refund(conn, client(fake), refund_b["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    # 此时再重批 A 将叠加超额：必须被余额重验拒绝
    with pytest.raises(ValueError):
        payments.approve_refund(conn, refund_a["id"], "operator:ops", NOW)


def test_m05_entitlement_refund_binds_applied_event(conn):
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=400,
        reason_category="SERVICE_FAULT", requested_by="operator:ops",
        now=NOW,
    )
    applied = conn.execute(
        "SELECT * FROM payment_events WHERE order_no=? AND "
        "disposition='APPLIED'", (order_no,),
    ).fetchone()
    assert refund["payment_event_id"] == applied["id"]
    assert refund["gateway_trade_no"] == applied["gateway_trade_no"]
    assert refund["attempt_id"] == applied["attempt_id"]


# ---------------------------------------------------------------- M-06


def test_m06_other_attempt_unknown_blocks_expiry(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    _force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    fake.fail_transport = True
    unknown = payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    assert unknown["attempt_status"] == "UNKNOWN"
    _force_attempt_status(conn, a1["id"], "SUBMITTED")
    fake.fail_transport = False
    after = NOW + timedelta(minutes=16)
    outcome = payments.reconcile_attempt(conn, client(fake), a1["id"], after)
    assert outcome == "UNPAID"  # a2 无法当场确认 → 不得关单
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "PENDING_PAYMENT"
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_status"] == "ACTIVE"
    assert claim["claim_type"] == "CHECKOUT"  # 未被释放、未被转换
    # 注：CHECKOUT 锁按 SALES-01 口径创建即 funds_unresolved=1（默认
    # 资金保护），此处不重复断言该标志，只验未关单/未释放。


class BadStatusGateway(FakeGateway):
    def __call__(self, method, url, params):
        if params.get("act") == "order":
            return {"code": 1, "status": "paid?", "trade_no": "TX",
                    "money": "9.90"}
        return super().__call__(method, url, params)


def test_m06_invalid_query_status_never_treated_unpaid(conn):
    fake = BadStatusGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    after = NOW + timedelta(minutes=16)
    outcome = payments.reconcile_attempt(conn, client(fake), a1["id"], after)
    assert outcome == "QUERY_FAILED"  # 非法 status 归未知，绝不当未付
    assert orders.get_order(conn, order_no)["order_status"] == "PENDING_PAYMENT"


# ---------------------------------------------------------------- M-07


def test_m07_unknown_attempt_blocks_type_switch(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake.fail_transport = True
    unknown = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert unknown["attempt_status"] == "UNKNOWN"
    fake.fail_transport = False
    with pytest.raises(ValueError):
        payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    reused = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    assert reused["id"] == a1["id"]  # 同方式复用未决尝试


def test_m07_unknown_submit_reconciles_before_resubmit(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake.fail_transport = True
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    fake.fail_transport = False
    # 网关侧其实已收款（下单落地、响应丢失）：重提前先查单命中
    fake.orders[a1["out_trade_no"]] = {
        "status": 1, "trade_no": "TQ-RECONCILED", "money": "9.90",
    }
    after = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert after["attempt_status"] == "PAID"
    assert orders.get_order(conn, order_no)["payment_status"] == "PAID"
    assert fake.mapi_calls == []  # 没有盲目重提下单


class NoTargetGateway(FakeGateway):
    def __call__(self, method, url, params):
        if url.endswith("mapi.php"):
            self.mapi_calls.append(dict(params))
            return {"code": 1, "trade_no": "TNOTARGET"}  # 成功但无支付目标
        return super().__call__(method, url, params)


def test_m07_mapi_success_without_target_is_unknown_not_failed(conn):
    fake = NoTargetGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    after = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert after["attempt_status"] == "UNKNOWN"  # 远端订单可能已存在


def test_m07_submit_after_deadline_refused(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with pytest.raises(ValueError):
        payments.submit_attempt(
            conn, client(fake), a1["id"], NOW + timedelta(minutes=16)
        )
    assert fake.mapi_calls == []


# ---------------------------------------------------------------- M-08


def test_m08_completed_order_second_payment_still_discovered(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    _force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    fake.fail_transport = True
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    fake.fail_transport = False
    _force_attempt_status(conn, a1["id"], "SUBMITTED")
    body, _ = handle_notify(
        conn, CONFIG,
        signed_notify(a1["out_trade_no"],
                      trade_no=fake.orders[a1["out_trade_no"]]["trade_no"]),
        NOW,
    )
    assert body == "success"
    # 第一笔已完成开户（模拟 Saga 完成态）
    orders.set_fulfillment(conn, order_no, "COMPLETED", NOW,
                           order_status="COMPLETED")
    # 第二笔在网关已付但从未通知：主动对账必须仍能发现
    fake.orders[a2["out_trade_no"]] = {
        "status": 1, "trade_no": "TSECOND", "money": "9.90",
    }
    summary = payments.run_reconciliation(conn, client(fake), NOW)
    assert summary.get("PAID_DUPLICATE_PAYMENT") == 1
    refunds = payments.list_refunds(conn, order_no)
    assert len(refunds) == 1 and refunds[0]["kind"] == "DUPLICATE_PAYMENT"


def test_m08_daily_summary_separates_received_from_duplicates(conn):
    order_no = paid_order(conn)
    handle_notify(conn, CONFIG, signed_notify(order_no), NOW)  # 重复通知
    summary = payments.daily_funds_summary(conn, "2026-12-02")
    assert summary["received_total_minor"] == 990  # 重复通知不计入收款
    assert summary["duplicate_notice_count"] == 1
    assert summary["refunded_total_minor"] == 0
    assert summary["rejected_count"] == 0


# ---------------------------------------------------------------- M-09


def _http_app(tmp_path):
    from sales_api import capacity, pricing, reserved
    from sales_api.app import create_app

    db_path = tmp_path / "sales-m09.db"
    app = create_app(db_path, payment_config=CONFIG)
    conn = db_mod.connect(db_path)
    try:
        pricing.seed_pricing(conn)
        reserved.seed_reserved(conn, NOW)
        capacity.seed_plan(conn)
        capacity.seed_capacity_config(conn)
        capacity.set_config(conn, "sales_enabled", "true")
        order_no = make_unpaid_order(conn)
    finally:
        conn.close()
    return app, order_no


def test_m09_duplicate_query_params_rejected(tmp_path):
    from fastapi.testclient import TestClient

    app, order_no = _http_app(tmp_path)
    params = signed_notify(order_no)
    dup = list(params.items()) + [("money", "0.01")]  # 同名参数出现两次
    with TestClient(app) as http:
        resp = http.get("/api/v1/payments/cilipay/notify", params=dup)
        assert resp.text == "fail"
    conn = db_mod.connect(tmp_path / "sales-m09.db")
    try:
        assert payments.list_events(conn, order_no) == []  # 未进资金路径
    finally:
        conn.close()


def test_m09_handler_exception_returns_fail_not_500(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import sales_api.app as app_mod

    app, order_no = _http_app(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("模拟持久化失败")

    monkeypatch.setattr(app_mod, "handle_notify", boom)
    with TestClient(app, raise_server_exceptions=False) as http:
        resp = http.get(
            "/api/v1/payments/cilipay/notify", params=signed_notify(order_no)
        )
        assert resp.status_code == 200
        assert resp.text == "fail"  # 绝不回 success、绝不裸 500


def test_m09_notify_response_time_measured(tmp_path):
    from fastapi.testclient import TestClient

    app, order_no = _http_app(tmp_path)
    with TestClient(app) as http:
        start = time.perf_counter()
        resp = http.get(
            "/api/v1/payments/cilipay/notify", params=signed_notify(order_no)
        )
        elapsed = time.perf_counter() - start
    assert resp.text == "success"
    # 网关通知重试门槛 10 秒：本地落账实测须远低于该值（实测证据，
    # 非注释预支）；本断言上限取 5 秒，正常应在毫秒级。
    assert elapsed < 5.0
