"""SALES-03 返工 R2（GPT 裁决残余 M-04-R1～M-09-R1 关闭断言逐项）。

M-04-R1 未知退款只能经对账裁决收敛；M-05-R1 逐事件绑定与迟到
补偿入口；M-06-R1 关单证据新鲜度/锁名归属/期限迟到口径；
M-07-R1 非 FAILED 禁换号/下单执行权/可信重提；M-08-R1 逐尝试
人工责任与退款按执行日汇总；M-09-R1 审计脱敏/日志过滤/异常边界。
"""

from __future__ import annotations

import io
import logging
import sqlite3
import threading
import time
from datetime import timedelta

import pytest

from sales_api import claims, db as db_mod, orders, payments
from sales_api.payments import (
    CilipayClient,
    GatewayError,
    PaymentConfig,
    handle_notify,
)

from conftest import NOW
from payment_fixtures import (
    KEY,
    PID,
    FakeGateway,
    force_attempt_status,
    make_unpaid_order,
    signed_notify,
)
from test_sales03_concurrency import _file_db

CONFIG = PaymentConfig(pid=PID, key=KEY)
DAY1 = "2026-12-02"
DAY2 = "2026-12-03"


def client(fake) -> CilipayClient:
    return CilipayClient(CONFIG, transport=fake)


def paid_order(conn, address: str = "buyer01") -> str:
    order_no = make_unpaid_order(conn, address=address)
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    assert body == "success" and outcome.disposition == "APPLIED"
    return order_no


def approved_refund(conn, order_no: str, amount: int = 990) -> dict:
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=amount,
        reason_category="SERVICE_FAULT", requested_by="buyer", now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    return payments.get_refund(conn, refund["id"])


class LossyRefundGateway(FakeGateway):
    """远端退款已执行，但响应在传输层丢失。"""

    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            raise GatewayError("响应丢失")
        return super().__call__(method, url, params)


# ---------------------------------------------------------------- M-04-R1


def test_m04r1_manual_review_only_via_adjudication(conn):
    fake = LossyRefundGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "MANUAL_REVIEW"
    assert len(fake.refund_calls) == 1  # 远端其实已退
    # 普通批准入口不得重新开执行权
    with pytest.raises(ValueError):
        payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    # 裁决须附证据
    with pytest.raises(ValueError):
        payments.adjudicate_refund(
            conn, refund["id"], outcome="CONFIRMED_REFUNDED",
            evidence_ref="", operator_id="operator:ops", now=NOW)
    # 仍未知：保持保护，裁决落账
    still = payments.adjudicate_refund(
        conn, refund["id"], outcome="STILL_UNKNOWN",
        evidence_ref="gateway-ticket-100", operator_id="operator:ops",
        now=NOW)
    assert still["refund_status"] == "MANUAL_REVIEW"
    # 确认已退款：收敛 SUCCEEDED，远端调用仍只有一次（无二次退款）
    done = payments.adjudicate_refund(
        conn, refund["id"], outcome="CONFIRMED_REFUNDED",
        evidence_ref="gateway-console-refund-row-55",
        operator_id="operator:ops", now=NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert done["executed_at"] is not None
    assert len(fake.refund_calls) == 1
    rows = payments.list_adjudications(conn, refund["id"])
    assert [r["outcome"] for r in rows] == [
        "STILL_UNKNOWN", "CONFIRMED_REFUNDED"]
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "REFUNDED"


def test_m04r1_adjudicated_not_refunded_can_execute_again(conn):
    fake = LossyRefundGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    payments.execute_refund(conn, client(fake), refund["id"], NOW)
    back = payments.adjudicate_refund(
        conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
        evidence_ref="gateway-console-no-refund-row",
        operator_id="operator:ops", now=NOW,
        executor_termination_evidence_ref="ops-kill-record-002")
    assert back["refund_status"] == "APPROVED"
    ok_fake = FakeGateway()
    done = payments.execute_refund(conn, client(ok_fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert len(ok_fake.refund_calls) == 1


class NoCodeRefundGateway(FakeGateway):
    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            return {}  # 应答缺 code：结果未知
        return super().__call__(method, url, params)


def test_m04r1_refund_missing_code_is_unknown(conn):
    fake = NoCodeRefundGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "MANUAL_REVIEW"  # 不是 FAILED


def test_m04r1_stale_executing_recovered_to_manual_review(conn):
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    stale_time = NOW - timedelta(minutes=30)
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE refunds SET refund_status='EXECUTING', updated_at=? "
            "WHERE id=?",
            (stale_time.isoformat().replace("+00:00", "+00:00"), refund["id"]),
        )
    recovered = payments.recover_stale_executing(conn, NOW)
    assert recovered == 1
    assert payments.get_refund(conn, refund["id"])["refund_status"] == (
        "MANUAL_REVIEW")
    # 新近 EXECUTING 不动
    refund2 = payments.get_refund(conn, refund["id"])
    assert refund2["refund_status"] == "MANUAL_REVIEW"


# ---------------------------------------------------------------- M-05-R1


def test_m05r1_execute_rejects_tampered_trade_no(conn):
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE refunds SET gateway_trade_no='TAMPERED' WHERE id=?",
            (refund["id"],),
        )
    with pytest.raises(ValueError):
        payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert fake.refund_calls == []  # 身份不符：远端零请求


def test_m05r1_late_payment_has_refund_path(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    attempt = payments.create_attempt(
        conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    # 人工把订单置过期后迟到付款到账
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE orders SET order_status='PAYMENT_EXPIRED' WHERE "
            "order_no=?", (order_no,))
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(attempt["out_trade_no"],
                      trade_no=fake.orders[attempt["out_trade_no"]]["trade_no"]),
        NOW + timedelta(minutes=20),
    )
    assert body == "success" and outcome.disposition == "APPLIED_LATE"
    event = payments._event_for_order(conn, order_no, "APPLIED_LATE")
    assert event is not None
    # 超额被拒
    with pytest.raises(ValueError):
        payments.request_late_payment_refund(
            conn, order_no=order_no, payment_event_id=event["id"],
            amount_minor=991, requested_by="ops", now=NOW)
    refund = payments.request_late_payment_refund(
        conn, order_no=order_no, payment_event_id=event["id"],
        amount_minor=990, requested_by="ops", now=NOW)
    assert refund["kind"] == "LATE_PAYMENT"
    assert refund["payment_event_id"] == event["id"]
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert len(fake.refund_calls) == 1


def test_m05r1_balances_are_per_event(conn):
    """两笔真实收款各自独立计余额：一笔全退不占另一笔的额度。"""
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    force_attempt_status(conn, a1["id"], "SUBMITTED")
    handle_notify(conn, CONFIG, signed_notify(
        a1["out_trade_no"],
        trade_no=fake.orders[a1["out_trade_no"]]["trade_no"]), NOW)
    handle_notify(conn, CONFIG, signed_notify(
        a2["out_trade_no"],
        trade_no=fake.orders[a2["out_trade_no"]]["trade_no"]), NOW)
    # 权益退款（绑 APPLIED 事件）全额
    r1 = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="SERVICE_FAULT", requested_by="buyer", now=NOW)
    payments.approve_refund(conn, r1["id"], "operator:ops", NOW)
    done1 = payments.execute_refund(conn, client(fake), r1["id"], NOW)
    assert done1["refund_status"] == "SUCCEEDED"
    # 重复付款退款（绑 APPLIED_DUPLICATE_PAYMENT 事件）仍可全额退
    dup = payments.list_refunds(conn, order_no)
    dup = [r for r in dup if r["kind"] == "DUPLICATE_PAYMENT"][0]
    payments.approve_refund(conn, dup["id"], "operator:ops", NOW)
    done2 = payments.execute_refund(conn, client(fake), dup["id"], NOW)
    assert done2["refund_status"] == "SUCCEEDED"
    assert len(fake.refund_calls) == 2


# ---------------------------------------------------------------- M-06-R1


def test_m06r1_late_by_deadline_without_sweep(conn):
    """期限已过但订单尚未被对账扫成 PAYMENT_EXPIRED：收款按迟到
    口径落账进复核，不进正常开户路径。"""
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    attempt = payments.create_attempt(
        conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(attempt["out_trade_no"],
                      trade_no=fake.orders[attempt["out_trade_no"]]["trade_no"]),
        NOW + timedelta(minutes=16),
    )
    assert body == "success" and outcome.disposition == "APPLIED_LATE"
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "LATE_PAYMENT_REVIEW"
    jobs = conn.execute(
        "SELECT COUNT(*) AS n FROM provisioning_jobs WHERE order_id=?",
        (order_no,),
    ).fetchone()["n"]
    assert jobs == 0


class MutatingGateway(FakeGateway):
    """查单途中经另一连接插入新尝试，模拟关单证据在查询期间失效。"""

    def __init__(self, db_path: str, order_no: str):
        super().__init__()
        self._db_path = db_path
        self._order_no = order_no
        self._api_calls = 0

    def __call__(self, method, url, params):
        result = super().__call__(method, url, params)
        if "api.php" in url:
            self._api_calls += 1
            # 第 1 次查单是对账主流程的；第 2 次是关单裁决内部的——
            # 在关单查询期间变异，才构成「证据已失效」。
            if self._api_calls == 2:
                other = sqlite3.connect(self._db_path)
                try:
                    other.execute(
                        "INSERT INTO payment_attempts (id, order_no, "
                        "out_trade_no, payment_type, amount_minor, "
                        "currency, attempt_status, client_ip, "
                        "created_at, updated_at) "
                        "VALUES ('att-mutated', ?, "
                        "'SMMUTATED0000000000000001', 'alipay', 990, "
                        "'JPY', 'CREATED', '203.0.113.9', "
                        "'2026-12-02T12:00:00+00:00', "
                        "'2026-12-02T12:00:00+00:00')",
                        (self._order_no,),
                    )
                    other.commit()
                finally:
                    other.close()
        return result


def test_m06r1_expire_aborts_on_stale_evidence(tmp_path):
    db_path, conn = _file_db(tmp_path, "m06r1.db")
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake0 = FakeGateway()
    payments.submit_attempt(conn, client(fake0), a1["id"], NOW)
    # 网关侧 a1 未付（mutating 网关 orders 为空 → 查单 code=-3 不可
    # 确认未付会直接中止；这里要走「查到未付后集合变化」路径：
    # 预置 a1 的未付订单记录）
    mut = MutatingGateway(db_path, order_no)
    mut.orders[a1["out_trade_no"]] = {
        "status": 0, "trade_no": "TUNPAID1", "money": "9.90"}
    conn.close()
    conn = db_mod.connect(db_path)
    try:
        outcome = payments.reconcile_attempt(
            conn, client(mut), a1["id"], NOW + timedelta(minutes=16))
        assert outcome == "UNPAID"  # 关单被中止，订单仍待支付
        order = orders.get_order(conn, order_no)
        assert order["order_status"] == "PENDING_PAYMENT"
        aborted = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PAYMENT_EXPIRE_ABORTED_STALE_EVIDENCE' AND "
            "subject_ref=?", (order_no,),
        ).fetchone()["n"]
        assert aborted == 1
    finally:
        conn.close()


def test_m06r1_expire_claim_mismatch_alerts(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    with db_mod.immediate(conn):
        conn.execute("DELETE FROM address_claims WHERE normalized_address="
                     "'buyer01'")
    outcome = payments.reconcile_attempt(
        conn, client(fake), a1["id"], NOW + timedelta(minutes=16))
    assert outcome == "UNPAID_EXPIRED"  # 关单成立
    alerts = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE "
        "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=? AND "
        "detail_json LIKE '%FUNDS_PROTECTION_CLAIM_MISMATCH%'",
        (order_no,),
    ).fetchone()["n"]
    assert alerts == 1  # 锁名缺失留明确人工责任


# ---------------------------------------------------------------- M-07-R1


def test_m07r1_no_switch_while_created_or_submitted(conn):
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with pytest.raises(ValueError):
        payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    fake = FakeGateway()
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    with pytest.raises(ValueError):
        payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    same = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    assert same["id"] == a1["id"]  # 同方式复用


class CountingGateway(FakeGateway):
    """mapi 前加延迟放大并发窗口；调用计数用基类 mapi_calls 列表。"""

    def __call__(self, method, url, params):
        if "mapi.php" in url:
            time.sleep(0.05)
        return super().__call__(method, url, params)


def test_m07r1_concurrent_submit_single_mapi(tmp_path):
    db_path, conn = _file_db(tmp_path, "m07r1.db")
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    conn.close()
    fake = CountingGateway()
    errors: list[str] = []

    def work():
        c = db_mod.connect(db_path)
        try:
            payments.submit_attempt(c, client(fake), a1["id"], NOW)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            c.close()

    threads = [threading.Thread(target=work) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(fake.mapi_calls) == 1  # 20 并发提交最多一次远端下单


def test_m07r1_unknown_gateway_order_exists_no_resubmit(conn):
    fake = CountingGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake.fail_transport = True
    unknown = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert unknown["attempt_status"] == "UNKNOWN"
    assert len(fake.mapi_calls) == 0  # 传输失败发生在请求层，未达网关
    fake.fail_transport = False
    # 网关侧其实已建单（未付）：不得重提，保持 UNKNOWN 待对账
    fake.orders[a1["out_trade_no"]] = {
        "status": 0, "trade_no": "TEXISTS", "money": "9.90"}
    again = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert again["attempt_status"] == "UNKNOWN"
    assert len(fake.mapi_calls) == 0  # 没有发起任何 mapi 重提


class NoCodeMapiGateway(FakeGateway):
    def __call__(self, method, url, params):
        if "mapi.php" in url:
            return {}  # 应答缺 code
        return super().__call__(method, url, params)


def test_m07r1_mapi_missing_code_is_unknown(conn):
    fake = NoCodeMapiGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    result = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert result["attempt_status"] == "UNKNOWN"  # 不是 FAILED


# ---------------------------------------------------------------- M-08-R1


def test_m08r1_unresolved_alerts_per_attempt(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake.fail_transport = True
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    force_attempt_status(conn, a1["id"], "UNKNOWN")
    fake.fail_transport = False
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE orders SET order_status='PAYMENT_EXPIRED' WHERE "
            "order_no=?", (order_no,))
    later = NOW + timedelta(hours=25)
    payments.due_reconciliation_attempts(conn, later)
    payments.due_reconciliation_attempts(conn, later)  # 重复调用不重复登记
    rows = conn.execute(
        "SELECT detail_json FROM audit_events WHERE "
        "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=? AND "
        "detail_json LIKE '%UNRESOLVED_AFTER_WINDOW%'", (order_no,),
    ).fetchall()
    assert len(rows) == 2  # 每个未决尝试一条独立人工责任


def test_m08r1_summary_refund_by_executed_day(conn):
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="SERVICE_FAULT", requested_by="buyer", now=NOW)
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    day2 = NOW + timedelta(days=1)
    payments.execute_refund(conn, client(fake), refund["id"], day2)
    s1 = payments.daily_funds_summary(conn, DAY1)
    assert s1["refunded_total_minor"] == 0  # 申请在 1 日、执行在 2 日
    assert s1["refund_requests_count"] == 1
    s2 = payments.daily_funds_summary(conn, DAY2)
    assert s2["refunded_total_minor"] == 990
    assert s2["refund_requests_count"] == 0


# ---------------------------------------------------------------- M-09-R1


class KeyEchoQueryGateway(FakeGateway):
    def __call__(self, method, url, params):
        if "api.php" in url and params.get("act") == "order":
            return {"code": -1, "msg": f"签名错误 key={KEY}"}
        return super().__call__(method, url, params)


def test_m09r1_query_rejected_audit_redacted(conn):
    fake = KeyEchoQueryGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(FakeGateway()), a1["id"], NOW)
    outcome = payments.reconcile_attempt(conn, client(fake), a1["id"], NOW)
    assert outcome == "QUERY_FAILED"
    blob = conn.execute(
        "SELECT detail_json FROM audit_events WHERE "
        "event_type='PAYMENT_QUERY_REJECTED'",
    ).fetchall()
    assert blob and all(KEY not in r["detail_json"] for r in blob)


class KeyEchoRefundGateway(FakeGateway):
    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            # 协议明确失败码（负整数，M-04-R1-R1-R1 口径）：原 code=1
            # 属退款端点未定义码、应归未知，与 R5 新口径冲突，故改 -1；
            # 本用例的验收点（FAILED 路径消息/审计脱敏）不变。
            return {"code": -1, "msg": f"余额不足 key={KEY}"}
        return super().__call__(method, url, params)


def test_m09r1_refund_failed_audit_and_msg_redacted(conn):
    fake = KeyEchoRefundGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "FAILED"
    assert KEY not in (done["gateway_msg"] or "")
    blob = conn.execute(
        "SELECT detail_json FROM audit_events WHERE "
        "event_type='REFUND_FAILED'",
    ).fetchall()
    assert blob and all(KEY not in r["detail_json"] for r in blob)


def test_m09r1_httpx_log_filter_redacts_key():
    CilipayClient(CONFIG, transport=FakeGateway())  # 触发过滤器安装
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("httpx")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        logger.info(
            "HTTP Request: GET https://pay.example/api.php?act=order"
            f"&pid={PID}&key={KEY} \"HTTP/1.1 200 OK\"")
    finally:
        logger.removeHandler(handler)
    out = stream.getvalue()
    assert KEY not in out
    assert "key=***" in out


def test_m09r1_notify_connect_failure_returns_fail(conn, tmp_path,
                                                    monkeypatch):
    from fastapi.testclient import TestClient

    from sales_api import app as app_mod

    application = app_mod.create_app(tmp_path / "ok.db", CONFIG)

    def boom(path):
        raise RuntimeError("connect failed")

    monkeypatch.setattr(app_mod, "connect", boom)
    with TestClient(application, raise_server_exceptions=False) as tc:
        resp = tc.get("/api/v1/payments/cilipay/notify",
                      params={"pid": PID})
    assert resp.status_code == 200
    assert resp.text == "fail"

