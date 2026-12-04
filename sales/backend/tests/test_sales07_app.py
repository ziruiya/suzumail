"""SALES-07-A app 层：默认阈值下风控 429 语义（§H）。

- 响应体只有 {"error": "rate_limited"}，不含内部原因码；
- 带 Retry-After 头；
- 同 IP 第 4 笔购买（限购 3/24h）在真实店面链上被拒，前 3 笔成功；
- 可用性查询突发被拒；
- X-Forwarded-For 在未配置可信代理时不被采信（伪造头换 IP 无效）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import capacity, inventory
from sales_api.app import create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all

from jmap_emulator import JmapEmulator, make_client

PID = "2001"
KEY = "test-key-sales07"
PASSWORD = "Str0ng!Passw0rd"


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


@pytest.fixture()
def stack(tmp_path):
    """与 SALES-04 共用夹具同构，但**不**放宽风控阈值（默认值生效）。"""
    db_path = tmp_path / "sales.db"
    seed_all(db_path, _now())
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        inventory.sync_inventory(conn, _EmptySource(), _now())
    finally:
        conn.close()
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    stalwart = make_client(emulator)
    config = PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/")
    app = create_app(
        db_path, config, mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        cookie_secure=False,
    )
    return {"client": TestClient(app), "app": app, "db_path": db_path}


def _verify_recovery(client: TestClient, email: str) -> str:
    resp = client.post("/api/v1/sales/recovery-verifications", json={"email": email})
    assert resp.status_code == 200, resp.text
    return resp.json()["identity_id"]


def _confirm_recovery(stack, client: TestClient) -> None:
    conn = connect(stack["db_path"])
    try:
        row = conn.execute(
            "SELECT payload_json FROM notification_outbox WHERE "
            "kind='RECOVERY_VERIFY' AND status='PENDING' ORDER BY "
            "created_at DESC LIMIT 1").fetchone()
        token = json.loads(row["payload_json"])["token"]
    finally:
        conn.close()
    resp = client.post("/api/v1/sales/recovery-verifications/confirm",
                       json={"token": token})
    assert resp.status_code == 200, resp.text


def _buy(stack, name: str, email: str) -> "object":
    # 每名买家独立会话（同会话另有 §H 会话锁名 ≤1 的独立规则）；四名
    # 买家只共享同一来源 IP，隔离出限购维度本身。
    client = TestClient(stack["app"])
    identity_id = _verify_recovery(client, email)
    session = client.get("/api/v1/sales/session").json()
    if not session.get("recovery_verified"):
        _confirm_recovery(stack, client)
    return client.post(
        "/api/v1/sales/orders",
        json={
            "name": name, "term_code": "month", "password": PASSWORD,
            "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
            "idempotency_key": f"idem-{name}", "terms_accepted": True,
        },
    )


def test_purchase_cap_returns_429_without_leaking_reason(stack):
    # 不同恢复邮箱、不同名字，只共享同一来源 IP（限购 3/24h）
    for i, name in enumerate(["riskbuy1", "riskbuy2", "riskbuy3"]):
        resp = _buy(stack, name, f"buyer{i}@example.com")
        assert resp.status_code == 200, resp.text
    resp = _buy(stack, "riskbuy4", "buyer4@example.com")
    assert resp.status_code == 429, resp.text
    assert resp.json() == {"error": "rate_limited"}
    assert "Retry-After" in resp.headers
    assert int(resp.headers["Retry-After"]) > 0
    assert "PURCHASE" not in resp.text and "risk" not in resp.text.lower()


def test_availability_burst_returns_429(stack):
    client = stack["client"]
    codes = []
    for _ in range(12):
        resp = client.get("/api/v1/sales/availability", params={"name": "zzz"})
        codes.append(resp.status_code)
    assert 429 in codes
    denied = client.get("/api/v1/sales/availability", params={"name": "zzz"})
    assert denied.status_code == 429
    assert denied.json() == {"error": "rate_limited"}


def test_forged_forwarded_for_header_is_ignored(stack):
    client = stack["client"]
    for _ in range(11):
        client.get("/api/v1/sales/availability", params={"name": "zzz"})
    # 未配置可信代理：伪造 XFF 换「新 IP」不能绕过突发限流
    resp = client.get(
        "/api/v1/sales/availability", params={"name": "zzz"},
        headers={"X-Forwarded-For": "198.51.100.77"})
    assert resp.status_code == 429
