"""SALES-04：店面 API 全链（TestClient）。

覆盖：查名四态、靓号卡、预锁、恢复邮箱验证、建单（含回滚与
幂等）、模拟网关支付→通知→开通→结果视图、找回密码、续租授权。
Stalwart 侧用 tests.jmap_emulator（域名 p0.local 与开通执行对齐）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import capacity, inventory, pricing, provisioning, reserved
from sales_api.app import create_app
from sales_api.db import connect, migrate
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all

from jmap_emulator import JmapEmulator, make_client

PID = "2001"
KEY = "test-key-sales04"
PASSWORD = "correct-horse-42"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v-test"


class _FakeDisk:
    """测试环境磁盘探针：200GB 总量/10GB 已用（生产由 OsDiskProbe 实测）。"""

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
    db_path = tmp_path / "sales.db"
    seed_all(db_path, _now())
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        inventory.sync_inventory(conn, _EmptySource(), _now())
        # SALES-07-A 风控阈值在共用夹具里经正式 config 机制放宽：
        # 本夹具模拟多名买家共用一个 TestClient IP，§H 默认限购值
        # （IP 3 笔/24h 等）会误伤 SALES-04 行为用例。默认值与 429
        # 语义由 tests/test_sales07_risk.py 与 test_sales07_app.py 守。
        from sales_api import risk as _risk

        for _key in _risk.LIMIT_DEFAULTS:
            capacity.set_config(conn, _key, "1000000")
    finally:
        conn.close()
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
        cookie_secure=False,  # 测试经 http TestClient，隔离环境明确例外（M-08）
    )
    client = TestClient(app)
    return {
        "client": client, "app": app, "db_path": db_path,
        "emulator": emulator, "stalwart": stalwart,
    }


def _conn(stack):
    return connect(stack["db_path"])


def _verify_recovery(client: TestClient, email="buyer@example.com") -> str:
    resp = client.post("/api/v1/sales/recovery-verifications", json={"email": email})
    assert resp.status_code == 200, resp.text
    identity_id = resp.json()["identity_id"]
    return identity_id


def _outbox_token(stack, kind: str) -> str:
    conn = _conn(stack)
    try:
        row = conn.execute(
            "SELECT payload_json FROM notification_outbox WHERE kind=? "
            "AND status='PENDING' ORDER BY created_at DESC LIMIT 1",
            (kind,),
        ).fetchone()
        assert row is not None, f"无待发 {kind} 邮件"
        return json.loads(row["payload_json"])["token"]
    finally:
        conn.close()


def _purchase(stack, name="sakura", term="month") -> dict:
    client = stack["client"]
    identity_id = _verify_recovery(client)
    session = client.get("/api/v1/sales/session").json()
    if not session.get("recovery_verified"):
        token = _outbox_token(stack, "RECOVERY_VERIFY")
        resp = client.post(
            "/api/v1/sales/recovery-verifications/confirm", json={"token": token}
        )
        assert resp.status_code == 200, resp.text
    resp = client.post(
        "/api/v1/sales/orders",
        json={
            "name": name, "term_code": term, "password": PASSWORD,
            "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
            "idempotency_key": f"idem-{name}-{term}", "terms_accepted": True,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _pay_and_provision(stack, order_no: str) -> None:
    client = stack["client"]
    resp = client.post(
        f"/api/v1/sales/orders/{order_no}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert resp.status_code == 200, resp.text
    pay_target = resp.json()["pay_target"]
    assert pay_target and pay_target.startswith("/mock-cashier/")
    resp = client.post(pay_target + "/pay", follow_redirects=False)
    assert resp.status_code == 303, resp.text
    conn = _conn(stack)
    try:
        results = provisioning.run_due_jobs(
            conn, stack["stalwart"], "worker-test", _now(), domain="nopei.com"
        )
        assert results and all(s == "SUCCEEDED" for _j, s in results), results
    finally:
        conn.close()


# --------------------------------------------------------------------- 查名


def test_availability_states(stack):
    client = stack["client"]
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "available"
    assert r.json()["monthly_minor"] == 990
    r = client.get("/api/v1/sales/availability", params={"name": "admin"})
    assert r.json()["status"] == "occupied"  # 保留名统一口径，不解释原因
    r = client.get("/api/v1/sales/availability", params={"name": "Bad Name!"})
    assert r.json()["status"] == "invalid"


def test_availability_own_preclaim_still_available(stack):
    """被本会话自己的预锁占用时对本人报 available（购买页回显）；他人报 occupied。"""
    client = stack["client"]
    r = client.post("/api/v1/sales/preclaims", json={"name": "sakura"})
    assert r.status_code == 200, r.text
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "available"
    assert r.json()["monthly_minor"] == 990
    other = TestClient(stack["app"])
    r = other.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "occupied"


def test_featured_endpoint_empty_then_card(stack):
    client = stack["client"]
    assert client.get("/api/v1/sales/featured").json()["cards"] == []
    from sales_api import featured

    conn = _conn(stack)
    try:
        featured.designate(
            conn, "520", category="吉利组合", priority=10, actor="op", now=_now()
        )
    finally:
        conn.close()
    cards = client.get("/api/v1/sales/featured").json()["cards"]
    assert len(cards) == 1 and cards[0]["address"] == "520@nopei.com"
    assert cards[0]["monthly_minor"] == 8700


# --------------------------------------------------------------------- 建单


def test_purchase_full_chain_to_active(stack):
    order = _purchase(stack)
    assert order["state"] == "unpaid"
    assert order["amount_minor"] == 990
    order_no = order["order_no"]
    _pay_and_provision(stack, order_no)
    view = stack["client"].get(f"/api/v1/sales/orders/{order_no}").json()
    assert view["state"] == "active", view
    assert view["service_expires_at"]
    # 开通后地址转占用
    r = stack["client"].get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "occupied"


def test_purchase_allows_unverified_recovery(stack):
    """2026-12-06 主人改令（取代旧「未验证拒单」口径）：恢复邮箱
    只登记、不验证即可建单；登记动作不签发任何验证令牌（验证
    后移到开通完成时签发）。"""
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/recovery-identities",
        json={"email": "buyer@example.com"},
    )
    assert resp.status_code == 200, resp.text
    identity_id = resp.json()["identity_id"]
    assert resp.json()["verified"] is False
    conn = _conn(stack)
    try:
        issued = conn.execute(
            "SELECT COUNT(*) c FROM notification_outbox "
            "WHERE kind='RECOVERY_VERIFY'"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert issued == 0
    resp = client.post(
        "/api/v1/sales/orders",
        json={
            "name": "sakura", "term_code": "month", "password": PASSWORD,
            "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
            "idempotency_key": "idem-unverified", "terms_accepted": True,
        },
    )
    assert resp.status_code == 200, resp.text


def test_purchase_password_rules(stack):
    client = stack["client"]
    identity_id = _verify_recovery(client)
    token = _outbox_token(stack, "RECOVERY_VERIFY")
    client.post("/api/v1/sales/recovery-verifications/confirm", json={"token": token})
    resp = client.post(
        "/api/v1/sales/orders",
        json={
            "name": "sakura", "term_code": "month", "password": PASSWORD,
            "password_confirm": "different-pass-42", "recovery_identity_id": identity_id,
            "idempotency_key": "idem-mismatch", "terms_accepted": True,
        },
    )
    assert resp.status_code == 400 and resp.json()["error"] == "PASSWORD_MISMATCH"
    resp = client.post(
        "/api/v1/sales/orders",
        json={
            "name": "sakura", "term_code": "month", "password": "short",
            "password_confirm": "short", "recovery_identity_id": identity_id,
            "idempotency_key": "idem-weak", "terms_accepted": True,
        },
    )
    assert resp.status_code == 400 and resp.json()["error"] == "PASSWORD_POLICY"


def test_purchase_idempotent(stack):
    first = _purchase(stack)
    second = _purchase(stack)  # 同 idempotency_key（name+term 派生）
    assert first["order_no"] == second["order_no"]


def test_preclaim_blocks_other_session(stack):
    client = stack["client"]
    resp = client.post("/api/v1/sales/preclaims", json={"name": "520"})
    assert resp.status_code == 200, resp.text
    other = TestClient(stack["app"])
    r = other.get("/api/v1/sales/availability", params={"name": "520"})
    assert r.json()["status"] == "occupied"
    # 本会话释放后恢复
    client.delete("/api/v1/sales/preclaims")
    r = other.get("/api/v1/sales/availability", params={"name": "520"})
    assert r.json()["status"] == "available"


# ----------------------------------------------------------------- 找回密码


def test_password_reset_flow(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/password-resets", json={"address": "ume@nopei.com"}
    )
    assert resp.status_code == 200 and resp.json()["accepted"] is True
    # 不存在的账户同样统一受理、不披露
    resp = client.post(
        "/api/v1/sales/password-resets", json={"address": "ghost@nopei.com"}
    )
    assert resp.status_code == 200 and resp.json()["accepted"] is True
    token = _outbox_token(stack, "PASSWORD_RESET")
    state = client.post(
        "/api/v1/sales/password-resets/state", json={"token": token}
    ).json()
    assert state["state"] == "valid" and state["address"] == "ume@nopei.com"
    new_password = "brand-new-pass-77"
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={
            "token": token, "password": new_password,
            "password_confirm": new_password,
        },
    )
    assert resp.status_code == 200, resp.text
    # 令牌一次性
    state = client.post(
        "/api/v1/sales/password-resets/state", json={"token": token}
    ).json()
    assert state["state"] == "used"
    # 仿真器侧凭据已换成新哈希（Argon2id）且可验
    from sales_api import credentials

    account = next(iter(stack["emulator"].accounts.values()))
    secret = account["credentials"]["0"]["secret"]
    assert credentials.algorithm_of(secret) == "argon2id"
    assert secret != credentials.hash_password(PASSWORD)


# --------------------------------------------------------------------- 续租


def test_renewal_access_and_order(stack):
    order = _purchase(stack, name="momo")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/renewal-access", json={"address": "momo@nopei.com"}
    )
    assert resp.status_code == 200 and resp.json()["accepted"] is True
    token = _outbox_token(stack, "RENEWAL_ACCESS")
    resp = client.post("/api/v1/sales/renewal-access/bind", json={"token": token})
    assert resp.status_code == 200, resp.text
    info = resp.json()
    assert info["address"] == "momo@nopei.com"
    assert info["service_expires_at"]
    assert info["monthly_minor"] == 3800  # momo＝ABAB 重复型 ×2.0（1900×2）
    resp = client.post(
        "/api/v1/sales/renewal-orders",
        json={"term_code": "quarter", "idempotency_key": "idem-renew-momo"},
    )
    assert resp.status_code == 200, resp.text
    renewal = resp.json()
    assert renewal["order_type"] == "RENEWAL"
    assert renewal["amount_minor"] == 10830  # 3800×3×0.95
