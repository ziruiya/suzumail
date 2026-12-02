"""SALES-03 退款链（契约 §D / U-04 裁决）：必退四类、无理由不退、
部分退款、重复付款退款、网关失败与权限未开的处置。"""

from __future__ import annotations

import pytest

from sales_api import orders, payments
from sales_api.payments import CilipayClient, PaymentConfig, handle_notify

from conftest import NOW
from payment_fixtures import KEY, PID, FakeGateway, force_attempt_status, make_unpaid_order, signed_notify

CONFIG = PaymentConfig(pid=PID, key=KEY)


def paid_order(conn, address: str = "buyer01", amount: int = 990) -> str:
    order_no = make_unpaid_order(conn, address=address, amount_minor=amount)
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no, money=f"{amount // 100}.{amount % 100:02d}"), NOW)
    assert body == "success" and outcome.disposition == "APPLIED"
    return order_no


def test_refund_not_provisioned_full_cycle(conn):
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops", now=NOW,
    )
    assert refund["refund_status"] == "PENDING_REVIEW"
    assert orders.get_order(conn, order_no)["refund_status"] == "PENDING"
    approved = payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    assert approved["refund_status"] == "APPROVED"
    assert orders.get_order(conn, order_no)["payment_status"] == "REFUND_PENDING"
    done = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert done["executed_at"] is not None
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "REFUNDED"
    assert order["refund_status"] == "REFUNDED"
    assert order["order_status"] == "REFUNDED"
    # 退款调用按原单定位（有平台单号时以 trade_no 为准，协议口径）、金额两位小数串
    assert fake.refund_calls[0]["trade_no"] == "20261202000000001"
    assert fake.refund_calls[0]["money"] == "9.90"


def test_refund_no_reason_rejected_by_policy(conn):
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NO_REASON", requested_by="operator:ops", now=NOW,
    )
    assert refund["refund_status"] == "REJECTED"
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "PAID"  # 政策拒绝不动任何状态
    assert order["refund_status"] == "NONE"


def test_refund_partial(conn):
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=400,
        reason_category="SERVICE_FAULT", requested_by="operator:ops", now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    done = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "PARTIALLY_REFUNDED"
    assert order["order_status"] != "REFUNDED"


def test_refund_not_provisioned_rejected_when_completed(conn):
    order_no = paid_order(conn)
    orders.set_fulfillment(conn, order_no, "COMPLETED", NOW, order_status="COMPLETED")
    with pytest.raises(ValueError):
        payments.request_refund(
            conn, order_no=order_no, amount_minor=990,
            reason_category="NOT_PROVISIONED", requested_by="operator:ops",
            now=NOW,
        )
    # 服务方责任在已开通订单上仍可退
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="SERVICE_FAULT", requested_by="operator:ops", now=NOW,
    )
    assert refund["refund_status"] == "PENDING_REVIEW"


def test_refund_amount_over_remaining_rejected(conn):
    order_no = paid_order(conn)
    with pytest.raises(ValueError):
        payments.request_refund(
            conn, order_no=order_no, amount_minor=991,
            reason_category="LEGAL", requested_by="operator:ops", now=NOW,
        )
    with pytest.raises(ValueError):
        payments.request_refund(
            conn, order_no="SM" + "E" * 32, amount_minor=1,
            reason_category="LEGAL", requested_by="operator:ops", now=NOW,
        )


def test_refund_gateway_failure_and_retry(conn):
    fake = FakeGateway()
    fake.refund_response = {"code": -1, "msg": "未开启退款API"}  # D-08 第 6 项未开时的形状
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops", now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    failed = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert failed["refund_status"] == "FAILED"
    assert failed["gateway_msg"] == "未开启退款API"
    assert orders.get_order(conn, order_no)["refund_status"] == "FAILED"
    # 权限开通后：重新批准 → 再执行 → 成功（不冒充、不丢单）
    fake.refund_response = {"code": 0, "msg": "退款成功"}
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    done = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert orders.get_order(conn, order_no)["payment_status"] == "REFUNDED"


def test_refund_transport_unknown_goes_manual_review(conn):
    """M-04：退款结果未知绝不恢复可自动重试状态——进 MANUAL_REVIEW，
    未经对账重批不得再次执行（防远端已退成功＋响应丢失后二次退款）。"""
    fake = FakeGateway()
    order_no = paid_order(conn)
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="LEGAL", requested_by="operator:ops", now=NOW,
    )
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    fake.fail_transport = True
    after = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert after["refund_status"] == "MANUAL_REVIEW"  # 结果未知不冒充失败/成功
    # 未经重批直接再执行：拒绝，且不产生第二次远端退款请求
    with pytest.raises(ValueError):
        payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert len(fake.refund_calls) == 0  # 传输失败发生在请求层，未达网关
    alerts = conn.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE "
        "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=?", (order_no,)
    ).fetchone()["n"]
    assert alerts == 1
    # 普通批准入口不得为结果未知退款重新开执行权（M-04-R1）
    with pytest.raises(ValueError):
        payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    # 经对账裁决确认未退款后才可再执行（此时网关恢复，退款成功）
    fake.fail_transport = False
    payments.adjudicate_refund(
        conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
        evidence_ref="gateway-console-check-001",
        operator_id="operator:ops", now=NOW,
        executor_termination_evidence_ref="ops-kill-record-001",
    )
    done = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert len(fake.refund_calls) == 1


def test_duplicate_payment_refund_keeps_order_entitlement(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, CilipayClient(CONFIG, transport=fake), a1["id"], NOW)
    force_attempt_status(conn, a1["id"], "FAILED")
    a2 = payments.create_attempt(conn, order_no, "wxpay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, CilipayClient(CONFIG, transport=fake), a2["id"], NOW)
    force_attempt_status(conn, a1["id"], "SUBMITTED")
    handle_notify(conn, CONFIG, signed_notify(a1["out_trade_no"], trade_no=fake.orders[a1["out_trade_no"]]["trade_no"]), NOW)
    handle_notify(conn, CONFIG, signed_notify(a2["out_trade_no"], trade_no=fake.orders[a2["out_trade_no"]]["trade_no"]), NOW)
    orders.set_fulfillment(conn, order_no, "COMPLETED", NOW, order_status="COMPLETED")
    refund = payments.list_refunds(conn, order_no)[0]
    assert refund["kind"] == "DUPLICATE_PAYMENT"
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    done = payments.execute_refund(conn, CilipayClient(CONFIG, transport=fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    order = orders.get_order(conn, order_no)
    # 退的是多余的第二笔：原订单权益与已付状态不受影响
    assert order["payment_status"] == "PAID"
    assert order["order_status"] == "COMPLETED"
    # 退款按第二笔的平台单号定位
    assert fake.refund_calls[0]["trade_no"] == fake.orders[a2["out_trade_no"]]["trade_no"]
