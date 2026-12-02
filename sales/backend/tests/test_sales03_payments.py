"""SALES-03 支付链（契约 §D）：签名/金额、下单尝试、通知处理、对账。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from sales_api import claims, orders, payments, provisioning
from sales_api.payments import (
    CilipayClient,
    PaymentConfig,
    epay_sign,
    format_money,
    handle_notify,
    parse_money,
    verify_sign,
)

from conftest import NOW
from payment_fixtures import KEY, PID, FakeGateway, force_attempt_status, make_unpaid_order, signed_notify

CONFIG = PaymentConfig(pid=PID, key=KEY)


def client(fake: FakeGateway) -> CilipayClient:
    return CilipayClient(CONFIG, transport=fake)


def job_count(conn, order_no: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM provisioning_jobs WHERE order_id=?",
        (order_no,),
    ).fetchone()["n"]


# ---------------------------------------------------------------- 签名/金额


def test_sign_roundtrip_and_tamper():
    params = {"pid": PID, "money": "9.90", "out_trade_no": "SMX", "empty": ""}
    params["sign"] = epay_sign(params, KEY)
    params["sign_type"] = "MD5"
    assert verify_sign(params, KEY)
    tampered = dict(params, money="0.01")
    assert not verify_sign(tampered, KEY)
    assert not verify_sign(params, "wrong-key")
    # 空值与 sign/sign_type 不参与签名：加空字段不影响验签
    with_empty = dict(params, param="")
    assert verify_sign(with_empty, KEY)


def test_money_format_parse():
    assert format_money(15000) == "150.00"
    assert format_money(990) == "9.90"
    assert format_money(5) == "0.05"
    assert parse_money("150.00") == 15000
    assert parse_money("9.9") == 990
    assert parse_money("10") == 1000
    for bad in ("9.999", "abc", "1,000.00", "-1.00", ""):
        with pytest.raises(ValueError):
            parse_money(bad)


# ---------------------------------------------------------------- 下单尝试


def test_attempt_first_uses_order_no_and_reuses(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    assert attempt["out_trade_no"] == order_no
    submitted = payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    assert submitted["attempt_status"] == "SUBMITTED"
    assert submitted["gateway_trade_no"]
    assert submitted["pay_kind"] == "payurl"
    # 重提同一尝试：复用 out_trade_no，不再调网关
    again = payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    assert again["out_trade_no"] == order_no
    assert len(fake.mapi_calls) == 1
    # 建尝试时同方式复用既有可用尝试
    reused = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    assert reused["id"] == attempt["id"]


def test_attempt_submit_unknown_then_same_trade_no(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    fake.fail_transport = True
    unknown = payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    assert unknown["attempt_status"] == "UNKNOWN"
    fake.fail_transport = False
    ok = payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    assert ok["attempt_status"] == "SUBMITTED"
    assert ok["out_trade_no"] == order_no  # 未知不换号


def test_attempt_gateway_reject_then_new_attempt_new_trade_no(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    first = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake.mapi_code = -1
    failed = payments.submit_attempt(conn, client(fake), first["id"], NOW)
    assert failed["attempt_status"] == "FAILED"
    fake.mapi_code = 1
    second = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    assert second["id"] != first["id"]
    assert second["out_trade_no"] != order_no
    assert second["order_no"] == order_no  # 新号映射回原订单


# ---------------------------------------------------------------- 通知处理


def test_notify_happy_path(conn):
    order_no = make_unpaid_order(conn)
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    assert body == "success"
    assert outcome.disposition == "APPLIED"
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "PAID"
    # mark_paid 落 PAID 后，同事务入队开户把主状态推进到 PROVISIONING（§E）
    assert order["order_status"] == "PROVISIONING"
    assert order["paid_at"] is not None
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_type"] == "PAID_PROVISIONING"
    assert job_count(conn, order_no) == 1
    events = payments.list_events(conn, order_no)
    assert [e["disposition"] for e in events] == ["APPLIED"]


def test_notify_replay_20x_idempotent(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no)
    bodies = set()
    for _ in range(20):
        body, _ = handle_notify(conn, CONFIG, params, NOW)
        bodies.add(body)
    assert bodies == {"success"}
    assert job_count(conn, order_no) == 1
    dispositions = [e["disposition"] for e in payments.list_events(conn, order_no)]
    assert dispositions.count("APPLIED") == 1
    assert dispositions.count("DUPLICATE") == 19


def test_notify_bad_signature_rejected(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no)
    params["sign"] = "0" * 32
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_SIGNATURE"
    assert orders.get_order(conn, order_no)["payment_status"] == "UNPAID"
    assert job_count(conn, order_no) == 0


def test_notify_wrong_pid_rejected(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no, pid="9999")
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_PID"
    assert orders.get_order(conn, order_no)["payment_status"] == "UNPAID"


def test_notify_amount_mismatch_rejected_and_alerted(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no, money="0.01")  # 签名自洽但金额不符
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_AMOUNT"
    assert orders.get_order(conn, order_no)["payment_status"] == "UNPAID"
    assert job_count(conn, order_no) == 0
    alerts = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE "
        "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=?", (order_no,)
    ).fetchone()["n"]
    assert alerts == 1


def test_notify_unknown_order_rejected(conn):
    body, outcome = handle_notify(
        conn, CONFIG, signed_notify("SM" + "F" * 32), NOW
    )
    assert body == "fail"
    assert outcome.disposition == "REJECTED_UNKNOWN_ORDER"


def test_notify_missing_field_and_bad_money_format(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no)
    del params["money"]
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_FORMAT"
    params = signed_notify(order_no, money="9.999")
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "fail"
    assert outcome.disposition == "REJECTED_FORMAT"


def test_notify_non_success_status_acked_without_effect(conn):
    order_no = make_unpaid_order(conn)
    params = signed_notify(order_no, trade_status="WAIT_BUYER_PAY")
    body, outcome = handle_notify(conn, CONFIG, params, NOW)
    assert body == "success"
    assert outcome.disposition == "IGNORED_NOT_SUCCESS"
    assert orders.get_order(conn, order_no)["payment_status"] == "UNPAID"
    assert job_count(conn, order_no) == 0


def test_notify_trade_no_conflict_across_orders(conn):
    order_a = make_unpaid_order(conn, address="buyera")
    body, _ = handle_notify(
        conn, CONFIG, signed_notify(order_a, trade_no="TSHARED"), NOW
    )
    assert body == "success"
    order_b = make_unpaid_order(conn, address="buyerb")
    body, outcome = handle_notify(
        conn, CONFIG, signed_notify(order_b, trade_no="TSHARED"), NOW
    )
    assert body == "fail"
    assert outcome.disposition == "REJECTED_CONFLICT"
    assert orders.get_order(conn, order_b)["payment_status"] == "UNPAID"


def test_duplicate_payment_creates_refund_ledger_row(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    assert a1["id"] != a2["id"]
    payments.submit_attempt(conn, client(fake), a2["id"], NOW)
    force_attempt_status(conn, a1["id"], "SUBMITTED")
    body, _ = handle_notify(
        conn, CONFIG,
        signed_notify(a1["out_trade_no"], trade_no=fake.orders[a1["out_trade_no"]]["trade_no"]),
        NOW,
    )
    assert body == "success"
    # 第二笔真实付款（不同平台单号）：钱落账、权益不重复、自动进退款台账
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(a2["out_trade_no"], trade_no=fake.orders[a2["out_trade_no"]]["trade_no"]),
        NOW,
    )
    assert body == "success"
    assert outcome.disposition == "APPLIED_DUPLICATE_PAYMENT"
    assert job_count(conn, order_no) == 1
    refunds = payments.list_refunds(conn, order_no)
    assert len(refunds) == 1
    assert refunds[0]["kind"] == "DUPLICATE_PAYMENT"
    assert refunds[0]["reason_category"] == "DUPLICATE_PAYMENT"
    assert refunds[0]["refund_status"] == "PENDING_REVIEW"
    assert refunds[0]["amount_minor"] == 990


# ---------------------------------------------------------------- 主动对账


def test_reconcile_query_paid_then_notify_duplicate(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    fake.pay(attempt["out_trade_no"])
    outcome = payments.reconcile_attempt(conn, client(fake), attempt["id"], NOW)
    assert outcome == "PAID_APPLIED"
    assert orders.get_order(conn, order_no)["payment_status"] == "PAID"
    assert job_count(conn, order_no) == 1
    # 通知随后到达：同一资金事实 → DUPLICATE，仍只一个开户任务
    trade_no = fake.orders[attempt["out_trade_no"]]["trade_no"]
    body, outcome2 = handle_notify(
        conn, CONFIG, signed_notify(order_no, trade_no=trade_no), NOW
    )
    assert body == "success"
    assert outcome2.disposition == "DUPLICATE"
    assert job_count(conn, order_no) == 1


def test_reconcile_unpaid_within_window_noop(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    outcome = payments.reconcile_attempt(conn, client(fake), attempt["id"], NOW)
    assert outcome == "UNPAID"
    assert orders.get_order(conn, order_no)["order_status"] == "PENDING_PAYMENT"


def test_reconcile_query_failure_keeps_state(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    fake.fail_transport = True
    outcome = payments.reconcile_attempt(conn, client(fake), attempt["id"], NOW)
    assert outcome == "QUERY_FAILED"
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "PENDING_PAYMENT"
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_status"] == "ACTIVE"  # 状态不明绝不释放锁


def test_reconcile_expires_after_deadline_then_late_payment(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    after = NOW + timedelta(minutes=16)
    outcome = payments.reconcile_attempt(conn, client(fake), attempt["id"], after)
    assert outcome == "UNPAID_EXPIRED"
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "PAYMENT_EXPIRED"
    # M-06：关单只结束本地窗口——地址不凭查单释放，锁名转资金保护
    # （funds_unresolved），容量预留同样保留，待生命周期批次处置
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_status"] == "ACTIVE"
    assert claim["funds_unresolved"] == 1
    reservation = conn.execute(
        "SELECT status FROM capacity_reservations WHERE id=?",
        (order["capacity_reservation_id"],),
    ).fetchone()
    assert reservation["status"] == "RESERVED"
    # 迟到付款到达：落账进复核，不自动开户、不抢占
    fake.pay(attempt["out_trade_no"])
    trade_no = fake.orders[attempt["out_trade_no"]]["trade_no"]
    body, outcome2 = handle_notify(
        conn, CONFIG, signed_notify(order_no, trade_no=trade_no), after
    )
    assert body == "success"
    assert outcome2.disposition == "APPLIED_LATE"
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "LATE_PAYMENT_REVIEW"
    assert order["payment_status"] == "PAID"
    assert job_count(conn, order_no) == 0


def test_due_reconciliation_cadence(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake), attempt["id"], NOW)
    # 从未查过 → 到期应查
    assert payments.due_reconciliation_attempts(conn, NOW) == [attempt["id"]]
    payments.reconcile_attempt(conn, client(fake), attempt["id"], NOW)
    # 45 秒节奏内不再查
    assert payments.due_reconciliation_attempts(conn, NOW + timedelta(seconds=10)) == []
    # 超过节奏 → 再查
    assert payments.due_reconciliation_attempts(conn, NOW + timedelta(seconds=50)) == [attempt["id"]]
    summary = payments.run_reconciliation(conn, client(fake), NOW + timedelta(seconds=50))
    assert summary == {"UNPAID": 1}


def test_daily_funds_summary(conn):
    order_no = make_unpaid_order(conn)
    handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    summary = payments.daily_funds_summary(conn, "2026-12-02")
    assert summary["events"]["APPLIED"]["count"] == 1
    assert summary["events"]["APPLIED"]["total_minor"] == 990
    assert summary["events"]["DUPLICATE"]["count"] == 1


# ---------------------------------------------------------------- HTTP 端点


def test_notify_endpoint_roundtrip(tmp_path):
    from fastapi.testclient import TestClient

    from sales_api import db as db_mod
    from sales_api.app import create_app

    db_path = tmp_path / "sales-http.db"
    app = create_app(db_path, payment_config=CONFIG)
    conn = db_mod.connect(db_path)
    try:
        # 与 conftest 同口径备种子（运营已显式开启销售）
        from sales_api import capacity, pricing, reserved

        pricing.seed_pricing(conn)
        reserved.seed_reserved(conn, NOW)
        capacity.seed_plan(conn)
        capacity.seed_capacity_config(conn)
        capacity.set_config(conn, "sales_enabled", "true")
        order_no = make_unpaid_order(conn)
    finally:
        conn.close()
    with TestClient(app) as http:
        resp = http.get(
            "/api/v1/payments/cilipay/notify", params=signed_notify(order_no)
        )
        assert resp.status_code == 200
        assert resp.text == "success"
        bad = signed_notify(order_no)
        bad["sign"] = "f" * 32
        resp = http.get("/api/v1/payments/cilipay/notify", params=bad)
        assert resp.text == "fail"
