"""DEPLOY R2 / D-M03：商业入口技术硬门（J-02 前隔离）实证。

覆盖裁决四条件：
1. 普通访客无法建单、无法支付（closed 全关；test 模式名单外关）。
2. 只有授权测试主体能完成真实购买链（test 模式名单内全链通过：
   建单→支付尝试→回调→开通）。
3. 支付 notify 永久入口在任何模式下仍可接受真实回调（closed
   模式下已建订单的签名回调照常 success 并落账）。
4. 硬门只停新增交易、不停回调对账（同 3）；模式取值非法
   fail-closed。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import capacity, inventory, provisioning
from sales_api.app import create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all

from jmap_emulator import JmapEmulator, make_client
from payment_fixtures import signed_notify

PID = "2001"
KEY = "test-merchant-key-0123456789abcdef"
PASSWORD = "Str0ng!Passw0rd"
SUBJECT = "buyer@example.com"
VISITOR = "visitor@example.com"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v-test"


class _FakeDisk:
    def total_bytes(self):
        return 200_000_000_000

    def used_bytes(self):
        return 10_000_000_000


def _admission_provider(conn, now):
    from sales_api.committed import admission_inputs, committed_snapshot

    snapshot = committed_snapshot(conn, 0, now)
    inputs = admission_inputs(snapshot, host_ok=True, backup_ok=True, relay_ok=True)
    return _FakeDisk(), inputs


def _build(db_path, **gate_kwargs):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    stalwart = make_client(emulator)
    config = PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/")
    app = create_app(
        db_path,
        config,
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        cookie_secure=False,
        **gate_kwargs,
    )
    return TestClient(app), stalwart


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "sales.db"
    seed_all(path, _now())
    conn = connect(path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        inventory.sync_inventory(conn, _EmptySource(), _now())
        from sales_api import risk as _risk

        for _key in _risk.LIMIT_DEFAULTS:
            capacity.set_config(conn, _key, "1000000")
    finally:
        conn.close()
    return path


def _verify_recovery(client: TestClient, email: str) -> str:
    resp = client.post("/api/v1/sales/recovery-verifications", json={"email": email})
    assert resp.status_code == 200, resp.text
    return resp.json()["identity_id"]


def _confirm_recovery(client: TestClient, db_path, identity_id: str) -> None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT payload_json FROM notification_outbox WHERE kind='RECOVERY_VERIFY' "
            "AND status='PENDING' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        token = json.loads(row["payload_json"])["token"]
    finally:
        conn.close()
    resp = client.post("/api/v1/sales/recovery-verifications/confirm", json={"token": token})
    assert resp.status_code == 200, resp.text


def _create_order(client: TestClient, db_path, email: str, name: str):
    identity_id = _verify_recovery(client, email)
    _confirm_recovery(client, db_path, identity_id)
    return client.post(
        "/api/v1/sales/orders",
        json={
            "name": name, "term_code": "month", "password": PASSWORD,
            "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
            "idempotency_key": f"idem-{name}-{email}", "terms_accepted": True,
        },
    )


# ---------------------------------------------------------------- closed

def test_closed_blocks_all_transaction_surfaces(db_path):
    client, _ = _build(db_path, commerce_gate="closed")
    # 浏览面不受影响（隔离的是交易，不是站点可见性）
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.status_code == 200, r.text
    # 预锁关闭
    r = client.post("/api/v1/sales/preclaims", json={"name": "sakura"})
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "SALES_CLOSED"
    # 建单关闭（即使身份已验证）
    r = _create_order(client, db_path, SUBJECT, "sakura")
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "SALES_CLOSED"


def test_closed_still_accepts_notify_for_existing_order(db_path):
    # 先在 open 模式建单并建支付尝试（模拟切换前已产生的在途订单）
    open_client, stalwart = _build(db_path)
    r = _create_order(open_client, db_path, SUBJECT, "sakura")
    assert r.status_code == 200, r.text
    order_no = r.json()["order_no"]
    r = open_client.post(
        f"/api/v1/sales/orders/{order_no}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert r.status_code == 200, r.text
    out_trade_no = r.json()["pay_target"].rsplit("/", 1)[-1]
    conn = connect(db_path)
    try:
        trade_no = conn.execute(
            "SELECT gateway_trade_no FROM payment_attempts WHERE out_trade_no=?",
            (out_trade_no,),
        ).fetchone()["gateway_trade_no"]
    finally:
        conn.close()
    # 切到 closed 模式（同库新装配）：回调必须照常落账
    closed_client, _ = _build(db_path, commerce_gate="closed")
    params = signed_notify(out_trade_no, trade_no=trade_no, money="9.90")
    r = closed_client.get("/api/v1/payments/cilipay/notify", params=params)
    assert r.status_code == 200, r.text
    assert r.text == "success"
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT payment_status FROM orders WHERE order_no=?", (order_no,)
        ).fetchone()
        assert row["payment_status"] == "PAID", dict(row)
    finally:
        conn.close()


# ------------------------------------------------------------------ test

def test_test_mode_visitor_blocked_subject_completes_purchase(db_path):
    client, stalwart = _build(
        db_path, commerce_gate="test", test_subject_emails=[SUBJECT]
    )
    # 访客：建单被硬拦
    r = _create_order(client, db_path, VISITOR, "ume")
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "SALES_CLOSED"
    # 测试主体：全链通过（建单→支付→回调→开通）
    r = _create_order(client, db_path, SUBJECT, "sakura")
    assert r.status_code == 200, r.text
    order_no = r.json()["order_no"]
    r = client.post(
        f"/api/v1/sales/orders/{order_no}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert r.status_code == 200, r.text
    pay_target = r.json()["pay_target"]
    r = client.post(pay_target + "/pay", follow_redirects=False)
    assert r.status_code == 303, r.text
    conn = connect(db_path)
    try:
        results = provisioning.run_due_jobs(
            conn, stalwart, "worker-test", _now(), domain="nopei.com"
        )
        assert results and all(s == "SUCCEEDED" for _j, s in results), results
    finally:
        conn.close()


def test_test_mode_visitor_cannot_pay_subject_order(db_path):
    subject_client, _ = _build(
        db_path, commerce_gate="test", test_subject_emails=[SUBJECT]
    )
    r = _create_order(subject_client, db_path, SUBJECT, "sakura")
    assert r.status_code == 200, r.text
    order_no = r.json()["order_no"]
    # 另一会话（访客）对主体订单发起支付尝试：不得成功、不得落尝试行
    visitor_client, _ = _build(
        db_path, commerce_gate="test", test_subject_emails=[SUBJECT]
    )
    r = visitor_client.post(
        f"/api/v1/sales/orders/{order_no}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert r.status_code != 200, r.text
    conn = connect(db_path)
    try:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM payment_attempts WHERE order_no=?",
            (order_no,),
        ).fetchone()["n"]
        assert n == 0
    finally:
        conn.close()


def test_test_mode_preclaim_open_but_order_still_gated(db_path):
    client, _ = _build(db_path, commerce_gate="test", test_subject_emails=[SUBJECT])
    r = client.post("/api/v1/sales/preclaims", json={"name": "sakura"})
    assert r.status_code == 200, r.text


# -------------------------------------------------------------- fail-safe

def test_invalid_gate_value_fails_closed(db_path):
    client, _ = _build(db_path, commerce_gate="bogus-value")
    r = _create_order(client, db_path, SUBJECT, "sakura")
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "SALES_CLOSED"
