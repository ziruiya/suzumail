"""SALES-04 返工 R1 回归测试（GPT 双审 M-01～M-08 关闭条件）。

夹具与全链助手复用 test_sales04_storefront（同目录导入）。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import account_access as access_mod
from sales_api import credentials as credentials_mod
from sales_api import orders as orders_mod
from sales_api import storefront as sf
from sales_api.db import connect, utc_iso

from test_sales04_storefront import (  # noqa: F401  (stack 为 fixture)
    PASSWORD,
    _conn,
    _outbox_token,
    _pay_and_provision,
    _purchase,
    _verify_recovery,
    stack,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _verified_client(stack, email: str) -> tuple[TestClient, str]:
    client = TestClient(stack["app"])
    identity_id = _verify_recovery(client, email=email)
    token = _outbox_token(stack, "RECOVERY_VERIFY")
    # _outbox_token 取最新一封；逐客户确认即可
    resp = client.post(
        "/api/v1/sales/recovery-verifications/confirm", json={"token": token}
    )
    assert resp.status_code == 200, resp.text
    return client, identity_id


def _order_payload(name: str, identity_id: str, key: str, **over) -> dict:
    payload = {
        "name": name, "term_code": "month", "password": PASSWORD,
        "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
        "idempotency_key": key, "terms_accepted": True,
    }
    payload.update(over)
    return payload


# ------------------------------------------------------------------- M-01


def test_m01_cross_session_order_read_and_attempt_denied(stack):
    order = _purchase(stack)
    other = TestClient(stack["app"])
    resp = other.get(f"/api/v1/sales/orders/{order['order_no']}")
    assert resp.status_code == 404  # 未归属按不存在处理，不泄露存在性
    resp = other.post(
        f"/api/v1/sales/orders/{order['order_no']}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert resp.status_code == 404


def test_m01_idempotency_key_cross_customer_rejected(stack):
    client_a, identity_a = _verified_client(stack, "a@example.com")
    resp = client_a.post(
        "/api/v1/sales/orders",
        json=_order_payload("sakura", identity_a, "shared-key"),
    )
    assert resp.status_code == 200, resp.text
    client_b, identity_b = _verified_client(stack, "b@example.com")
    resp = client_b.post(
        "/api/v1/sales/orders",
        json=_order_payload("ume", identity_b, "shared-key"),
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "STATE"


# ------------------------------------------------------------------- M-02


def test_m02_reset_token_single_execution_under_concurrency(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token = _outbox_token(stack, "PASSWORD_RESET")

    calls: list[str] = []
    outcomes: list[str] = []

    def worker():
        conn = connect(stack["db_path"])
        try:
            sf.confirm_password_reset(
                conn, token, "brand-new-pass-77", "brand-new-pass-77",
                lambda pid, phc: calls.append(pid), _now(),
            )
            outcomes.append("ok")
        except sf.StorefrontError:
            outcomes.append("rejected")
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1, outcomes
    assert len(calls) == 1  # 远端改密最多执行一次


def test_m02_renewal_bind_twice_rejected(stack):
    order = _purchase(stack, name="momo")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/renewal-access", json={"address": "momo@nopei.com"})
    token = _outbox_token(stack, "RENEWAL_ACCESS")
    resp = client.post("/api/v1/sales/renewal-access/bind", json={"token": token})
    assert resp.status_code == 200, resp.text
    other = TestClient(stack["app"])
    resp = other.post("/api/v1/sales/renewal-access/bind", json={"token": token})
    assert resp.status_code == 409  # 消费失败者不得取得续租授权


def test_m02_stale_recovery_identity_rejected(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        # 账户换绑另一个真实恢复身份后，旧身份签发的令牌不得继续生效
        from sales_api import verification as verification_mod

        other_customer = verification_mod.create_customer(conn, _now())
        other_identity = verification_mod.get_or_create_identity(
            conn, other_customer, "other@example.com", _now()
        )
        conn.execute(
            "UPDATE mail_accounts SET recovery_identity_id=? "
            "WHERE normalized_address='ume'",
            (other_identity["id"],),
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "brand-new-pass-77",
              "password_confirm": "brand-new-pass-77"},
    )
    assert resp.status_code == 409


# ------------------------------------------------------------------- M-03


def test_m03_fault_injection_leaves_no_partial_order(stack, monkeypatch):
    client, identity_id = _verified_client(stack, "fault@example.com")

    def boom(conn, order_id, phc, now):
        raise RuntimeError("injected fault at credential preset")

    monkeypatch.setattr(credentials_mod, "store_preset", boom)
    raw_client = TestClient(stack["app"], raise_server_exceptions=False)
    raw_client.cookies.update(client.cookies)
    resp = raw_client.post(
        "/api/v1/sales/orders",
        json=_order_payload("sakura", identity_id, "idem-fault"),
    )
    assert resp.status_code >= 400
    conn = _conn(stack)
    try:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE normalized_address='sakura'"
        ).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM address_claims "
            "WHERE normalized_address='sakura'"
        ).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM capacity_reservations "
            "WHERE status='RESERVED'"
        ).fetchone()["n"] == 0
    finally:
        conn.close()
    # 名字仍可正常购买（无半成品占用）
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "available"


def test_m03_payment_attempt_requires_complete_order(stack):
    conn = _conn(stack)
    try:
        from sales_api import verification as verification_mod

        customer_id = verification_mod.create_customer(conn, _now())
        session_id = sf.new_session(conn, _now())
        session = sf.get_session(conn, session_id, _now())
        order_no = orders_mod.create_order(
            conn, customer_id=customer_id, normalized_address="sakura",
            plan_code="P", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key="bare-order", now=_now(), order_type="PURCHASE",
            checkout_session_id=session_id,
        )
        with pytest.raises(sf.StorefrontError) as excinfo:
            sf.start_payment_attempt(
                conn, session, order_no, "alipay", "127.0.0.1", None, _now()
            )
        assert excinfo.value.code == sf.ERR_STATE
    finally:
        conn.close()


# ------------------------------------------------------------------- M-04


def test_m04_default_admission_provider_fails_closed(stack):
    from sales_api.app import _default_admission_provider

    provider = _default_admission_provider(stack["db_path"])
    conn = _conn(stack)
    try:
        _disk, inputs = provider(conn, _now())
    finally:
        conn.close()
    # 未显式提供真实健康信号时一律不健康（未知≠健康）
    assert inputs.host_ok is False
    assert inputs.backup_ok is False
    assert inputs.relay_ok is False


# ------------------------------------------------------------------- M-05


def test_m05_availability_override_requires_precheckout_phase(stack):
    client = stack["client"]
    resp = client.post("/api/v1/sales/preclaims", json={"name": "520"})
    assert resp.status_code == 200, resp.text
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE address_claims SET claim_phase='CHECKOUT' "
            "WHERE normalized_address='520'"
        )
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/v1/sales/availability", params={"name": "520"})
    assert r.json()["status"] == "occupied"  # 非 PRE_CHECKOUT 不得放行


def test_m05_expired_preclaim_not_shown_in_session_view(stack):
    client = stack["client"]
    client.post("/api/v1/sales/preclaims", json={"name": "520"})
    conn = _conn(stack)
    try:
        session_row = conn.execute(
            "SELECT id FROM web_sessions ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        session = sf.get_session(conn, session_row["id"], _now())
        past = _now() - timedelta(minutes=1)
        session["preclaim"]["expires_at"] = utc_iso(past)
        view = sf.session_view(conn, session, _now())
        assert "preclaim" not in view
    finally:
        conn.close()


# ------------------------------------------------------------------- M-06


def test_m06_try_acquire_limits_atomic(stack):
    conn = _conn(stack)
    try:
        checks = [("reset_addr", "sakura", access_mod.RESET_LIMITS_ADDR)]
        for _ in range(3):
            acquired, _may = access_mod.try_acquire_limits(
                conn, checks, _now(),
                cooldown_bucket="reset_addr", cooldown_subject="sakura",
            )
            assert acquired is True
        acquired, _may = access_mod.try_acquire_limits(
            conn, checks, _now(),
            cooldown_bucket="reset_addr", cooldown_subject="sakura",
        )
        assert acquired is False
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM rate_limit_events "
            "WHERE bucket='reset_addr' AND subject='sakura'"
        ).fetchone()["n"]
        assert n == 3  # 超限的那次不记账
    finally:
        conn.close()


def test_m06_nonexistent_address_also_rate_limited(stack):
    client = stack["client"]
    codes = [
        client.post(
            "/api/v1/sales/password-resets", json={"address": "ghost@nopei.com"}
        ).status_code
        for _ in range(4)
    ]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429  # 不存在账户与存在账户同受地址桶约束


# ------------------------------------------------------------------- M-07


def _order_dict(**over) -> dict:
    base = {
        "order_status": "PENDING_PAYMENT", "payment_status": "UNPAID",
        "fulfillment_status": "NOT_STARTED", "refund_status": "NONE",
        "order_type": "PURCHASE",
    }
    base.update(over)
    return base


def test_m07_display_state_matrix():
    assert sf._display_state(_order_dict(refund_status="PENDING")) == "refund_pending"
    assert sf._display_state(_order_dict(payment_status="REFUND_PENDING")) == "refund_pending"
    assert sf._display_state(_order_dict(refund_status="FAILED")) == "refund_failed"
    assert sf._display_state(_order_dict(payment_status="PARTIALLY_REFUNDED")) == "partially_refunded"
    assert sf._display_state(_order_dict(refund_status="REFUNDED")) == "refunded"
    assert sf._display_state(_order_dict(order_status="LATE_PAYMENT_REVIEW")) == "late_payment_review"
    assert sf._display_state(_order_dict(), True) == "confirming"
    assert sf._display_state(_order_dict(payment_status="UNKNOWN")) == "confirming"
    assert sf._display_state(
        _order_dict(order_type="RENEWAL", payment_status="PAID")
    ) == "renewal_pending"
    assert sf._display_state(_order_dict(payment_status="PAID")) == "provisioning"
    assert sf._display_state(_order_dict(fulfillment_status="COMPLETED")) == "active"
    assert sf._display_state(_order_dict()) == "unpaid"


# ------------------------------------------------------------------- M-08


def test_m08_terms_accepted_must_be_strict_bool(stack):
    client, identity_id = _verified_client(stack, "strict@example.com")
    resp = client.post(
        "/api/v1/sales/orders",
        json=_order_payload(
            "sakura", identity_id, "idem-strict", terms_accepted="false"
        ),
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "STATE"


def test_m08_session_cookie_secure_by_default(stack):
    from sales_api.app import create_app
    from sales_api.payments import PaymentConfig

    app = create_app(
        stack["db_path"],
        PaymentConfig(pid="2001", key="k", api_base="https://pay.invalid/"),
    )
    client = TestClient(app)
    resp = client.get("/api/v1/sales/featured")
    cookie = resp.headers.get("set-cookie", "")
    assert "Secure" in cookie and "HttpOnly" in cookie


def test_m08_session_expiry_enforced(stack):
    conn = _conn(stack)
    try:
        session_id = sf.new_session(conn, _now())
        old = utc_iso(_now() - timedelta(days=8))
        conn.execute(
            "UPDATE web_sessions SET updated_at=? WHERE id=?", (old, session_id)
        )
        conn.commit()
        assert sf.get_session(conn, session_id, _now()) is None
    finally:
        conn.close()


def test_m08_oversized_body_rejected(stack):
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/preclaims",
        content=b'{"name": "' + b"x" * 100_000 + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


def test_m08_reset_state_token_not_in_url(stack):
    # 令牌状态查询只许 POST body；GET（令牌进 URL/日志）已下线
    client = stack["client"]
    resp = client.get(
        "/api/v1/sales/password-resets/state", params={"token": "x"}
    )
    assert resp.status_code == 405
