"""SALES-07-A 风控（契约 §H）：限流限购冻结值、阈值可调、IP 解析纪律。

判定口径：频率类先计数后判定；限购只认 record_outcome 落账与业务
表事实（账户/待开通订单/锁名/支付尝试）。所有被拒只断言内部原因
码，HTTP 层细节（429＋Retry-After、不披露细节）由 app 测试覆盖。
"""

from __future__ import annotations

from datetime import timedelta

from sales_api import capacity, claims, orders, risk, verification
from sales_api.db import immediate, utc_iso

from conftest import NOW, fresh_empty_sync

IP = "203.0.113.7"


def _set(conn, key, value):
    with immediate(conn):
        capacity.set_config(conn, key, str(value))


# ------------------------------------------------------------ IP 解析

def test_resolve_client_ip_trusts_only_trusted_proxy():
    assert risk.resolve_client_ip("10.0.0.1", "1.2.3.4, 5.6.7.8", ()) == "10.0.0.1"
    assert risk.resolve_client_ip("10.0.0.1", "1.2.3.4, 5.6.7.8", ("10.0.0.9",)) == "10.0.0.1"
    assert risk.resolve_client_ip("10.0.0.1", "1.2.3.4, 5.6.7.8", ("10.0.0.1",)) == "1.2.3.4"
    assert risk.resolve_client_ip("10.0.0.1", None, ("10.0.0.1",)) == "10.0.0.1"
    assert risk.resolve_client_ip(None, "1.2.3.4", ("0.0.0.0",)) == "0.0.0.0"


# ------------------------------------------------------------ 可用性查询

def test_availability_minute_limit_and_retry_after(conn):
    _set(conn, "risk_availability_per_minute", 3)
    _set(conn, "risk_availability_burst_10s", 100)
    for i in range(3):
        out = risk.admit(conn, "availability_query", ip=IP,
                         now=NOW + timedelta(seconds=11 * i))
        assert out.allowed
    out = risk.admit(conn, "availability_query", ip=IP,
                     now=NOW + timedelta(seconds=33))
    assert not out.allowed and out.reason == "AVAILABILITY_RATE"
    assert out.retry_after_seconds and 1 <= out.retry_after_seconds <= 60
    # 被拒尝试同样计数（持续撞限不会越撞越松）；越过整个分钟桶后恢复
    out = risk.admit(conn, "availability_query", ip=IP,
                     now=NOW + timedelta(seconds=121))
    assert out.allowed


def test_availability_burst_limit(conn):
    _set(conn, "risk_availability_burst_10s", 3)
    for i in range(3):
        out = risk.admit(conn, "availability_query", ip=IP,
                         now=NOW + timedelta(seconds=i))
        assert out.allowed
    out = risk.admit(conn, "availability_query", ip=IP,
                     now=NOW + timedelta(seconds=3))
    assert not out.allowed and out.reason == "AVAILABILITY_BURST"
    assert out.retry_after_seconds and out.retry_after_seconds <= 10


def test_availability_default_limits_are_frozen_values(conn):
    assert risk.get_limit(conn, "risk_availability_per_minute") == 60
    assert risk.get_limit(conn, "risk_availability_burst_10s") == 10
    # 其他 IP 互不影响
    for _ in range(10):
        risk.admit(conn, "availability_query", ip=IP, now=NOW)
    out = risk.admit(conn, "availability_query", ip="198.51.100.9", now=NOW)
    assert out.allowed


# ------------------------------------------------------------ 建单频率与限购

def test_create_order_frequency_limits(conn):
    _set(conn, "risk_create_order_per_10min", 2)
    for i in range(2):
        out = risk.admit(conn, "create_order", ip=IP, now=NOW + timedelta(seconds=i))
        assert out.allowed
    out = risk.admit(conn, "create_order", ip=IP, now=NOW + timedelta(seconds=2))
    assert not out.allowed and out.reason == "CREATE_ORDER_RATE_10MIN"


def test_purchase_cap_ip_24h_and_30d(conn):
    for i in range(3):
        risk.record_outcome(conn, "purchase_created", ip=IP,
                            now=NOW - timedelta(hours=i + 1))
    out = risk.admit(conn, "create_order", ip=IP, now=NOW)
    assert not out.allowed and out.reason == "PURCHASE_IP_24H"
    # 30 天窗：24h 外、30d 内的 10 笔同样触顶（换一个 IP 隔离 24h 窗）
    ip2 = "203.0.113.8"
    for i in range(10):
        risk.record_outcome(conn, "purchase_created", ip=ip2,
                            now=NOW - timedelta(days=2, hours=i))
    out = risk.admit(conn, "create_order", ip=ip2, now=NOW)
    assert not out.allowed and out.reason == "PURCHASE_IP_30D"


def test_purchase_cap_payer_dimension(conn):
    # payer_key 为空时该维度跳过（§H 前提未备，不声称实现）
    out = risk.admit(conn, "create_order", ip=None, payer_key=None, now=NOW)
    assert out.allowed
    for i in range(3):
        risk.record_outcome(conn, "purchase_created", payer_key="buyer-42",
                            now=NOW - timedelta(hours=i + 1))
    out = risk.admit(conn, "create_order", payer_key="buyer-42", now=NOW)
    assert not out.allowed and out.reason == "PURCHASE_PAYER_24H"


def test_recovery_account_cap_counts_accounts_and_paid_pending(conn):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "cap@example.com", NOW)
    # 4 个已开通账户（其订单已付款已履约——R2/M-03 起未付款未过期
    # 订单也计入恢复邮箱上限，这 4 张历史单据此口径标为已结清，
    # 本用例只数「账户」维度本身）
    for i in range(4):
        order_no = orders.create_order(
            conn, customer_id=customer, normalized_address=f"cap{i}",
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key=f"cap-{i}", recovery_identity_id=identity["id"],
            now=NOW)
        with immediate(conn):
            conn.execute(
                "UPDATE orders SET payment_status='PAID', "
                "fulfillment_status='COMPLETED' WHERE order_no=?",
                (order_no,))
            conn.execute(
                "INSERT INTO mail_accounts (id, normalized_address, "
                "stalwart_principal_id, customer_id, order_id, "
                "recovery_identity_id, quota_bytes, ownership_epoch, "
                "sending_tier, status, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
                (f"acct-cap-{i}", f"cap{i}", f"principal-cap-{i}", customer,
                 order_no, identity["id"], utc_iso(NOW), utc_iso(NOW)))
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=identity["id"], now=NOW)
    assert out.allowed  # 4 < 5
    # 第 5 个以「已付款待开通订单」形态出现 → 触顶
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address="cap-pending",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="cap-pending", recovery_identity_id=identity["id"],
        now=NOW)
    with immediate(conn):
        conn.execute(
            "UPDATE orders SET payment_status='PAID', "
            "fulfillment_status='PROVISIONING' WHERE order_no=?", (order_no,))
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=identity["id"], now=NOW)
    assert not out.allowed and out.reason == "RECOVERY_ACCOUNT_LIMIT"


def test_session_claim_limit(conn):
    fresh_empty_sync(conn, NOW)
    result = claims.create_claim(
        conn, "first-name", NOW, phase="PRE_CHECKOUT",
        checkout_session_id="sess-1")
    assert result.ok
    # 同名重入放行、异名被拒
    out = risk.admit(conn, "claim", session_id="sess-1",
                     address="first-name", now=NOW)
    assert out.allowed
    out = risk.admit(conn, "claim", session_id="sess-1",
                     address="second-name", now=NOW)
    assert not out.allowed and out.reason == "SESSION_CLAIM_LIMIT"
    out = risk.admit(conn, "create_order", session_id="sess-1",
                     address="second-name", now=NOW)
    assert not out.allowed and out.reason == "SESSION_CLAIM_LIMIT"
    out = risk.admit(conn, "create_order", session_id="sess-1",
                     address="first-name", now=NOW)
    assert out.allowed


def test_ip_pending_claims_cap(conn):
    fresh_empty_sync(conn, NOW)
    customer = verification.create_customer(conn, NOW)
    for i in range(3):
        order_no = orders.create_order(
            conn, customer_id=customer, normalized_address=f"pend{i}",
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key=f"pend-{i}", now=NOW, client_ip=IP)
        result = claims.create_claim(
            conn, f"pend{i}", NOW, phase="CHECKOUT", order_id=order_no)
        assert result.ok
    out = risk.admit(conn, "create_order", ip=IP, now=NOW)
    assert not out.allowed and out.reason == "IP_PENDING_CLAIMS"
    # 他 IP 不受影响
    out = risk.admit(conn, "create_order", ip="198.51.100.9", now=NOW)
    assert out.allowed


# ------------------------------------------------------------ 重发支付

def _attempt_row(conn, order_no: str, at):
    with immediate(conn):
        conn.execute(
            "INSERT INTO payment_attempts (id, order_no, out_trade_no, "
            "payment_type, amount_minor, currency, attempt_status, "
            "created_at, updated_at) VALUES (?, ?, ?, 'alipay', 990, "
            "'CNY', 'SUBMITTED', ?, ?)",
            (f"att-{order_no}-{at.timestamp()}", order_no,
             f"{order_no}-{int(at.timestamp())}",
             utc_iso(at), utc_iso(at)))


def test_payment_resend_rate_and_max(conn):
    customer = verification.create_customer(conn, NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address="resend",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="resend-1", now=NOW)
    out = risk.admit(conn, "payment_attempt", order_no=order_no, now=NOW)
    assert out.allowed
    _attempt_row(conn, order_no, NOW)
    out = risk.admit(conn, "payment_attempt", order_no=order_no,
                     now=NOW + timedelta(seconds=30))
    assert not out.allowed and out.reason == "PAYMENT_RESEND_RATE"
    assert out.retry_after_seconds == 30
    out = risk.admit(conn, "payment_attempt", order_no=order_no,
                     now=NOW + timedelta(seconds=61))
    assert out.allowed
    # 总上限：补满 5 笔历史尝试（均在 1 分钟外）→ 硬顶
    for i in range(4):
        _attempt_row(conn, order_no, NOW - timedelta(hours=i + 1))
    out = risk.admit(conn, "payment_attempt", order_no=order_no,
                     now=NOW + timedelta(seconds=61))
    assert not out.allowed and out.reason == "PAYMENT_RESEND_MAX"


# ------------------------------------------------------------ 阈值可调

def test_threshold_override_and_fallback(conn):
    assert risk.get_limit(conn, "risk_payment_resend_max") == 5
    _set(conn, "risk_payment_resend_max", 2)
    assert risk.get_limit(conn, "risk_payment_resend_max") == 2
    _set(conn, "risk_payment_resend_max", "not-a-number")
    assert risk.get_limit(conn, "risk_payment_resend_max") == 5
    limits = risk.get_limits(conn)
    assert set(limits) == set(risk.LIMIT_DEFAULTS)
