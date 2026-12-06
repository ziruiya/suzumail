"""购买流程修正批（2026-12-06 主人改令：恢复邮箱验证后移；R5 返工）。

覆盖：只登记不验证可建单付款 → 开通后身份仍 UNVERIFIED 且验证
令牌在开通完成时签发（令牌只发恢复邮箱；邮箱内标记信只有非凭据
标记句柄 marker_id）→ 横幅按 marker_id 查状态/重发、句柄不能确认
→ 找回统一受理（不存在/未验证/已验证同码同形，未验证内部不发
重置令牌）→ gate=test 名单只认已验证身份（M-03）→ 令牌有效期
72 小时与校验规则。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import (
    capacity,
    inventory,
    provisioning,
    storefront as sf,
    verification,
)
from sales_api.app import create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import make_paid_order

PID = "2001"
KEY = "test-key-r4"
PASSWORD = "correct horse 42"
BANNER_ORIGIN = "https://login.nopei.com"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v-test"


class _FakeDisk:
    def total_bytes(self) -> int:
        return 200_000_000_000

    def used_bytes(self) -> int:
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
        cookie_secure=False,
    )
    client = TestClient(app)
    return {
        "client": client, "app": app, "db_path": db_path,
        "emulator": emulator, "stalwart": stalwart,
    }


def _conn(stack):
    return connect(stack["db_path"])


def _outbox_rows(stack, kind):
    conn = _conn(stack)
    try:
        return conn.execute(
            "SELECT * FROM notification_outbox WHERE kind=? "
            "ORDER BY created_at",
            (kind,),
        ).fetchall()
    finally:
        conn.close()


def _register_and_buy(stack, name="sakura", email="buyer@example.com"):
    client = stack["client"]
    resp = client.post("/api/v1/sales/recovery-identities", json={"email": email})
    assert resp.status_code == 200, resp.text
    identity_id = resp.json()["identity_id"]
    resp = client.post(
        "/api/v1/sales/orders",
        json={
            "name": name, "term_code": "month", "password": PASSWORD,
            "password_confirm": PASSWORD, "recovery_identity_id": identity_id,
            "idempotency_key": f"idem-r4-{name}", "terms_accepted": True,
        },
    )
    assert resp.status_code == 200, resp.text
    return identity_id, resp.json()["order_no"]


def _pay_and_provision(stack, order_no):
    client = stack["client"]
    resp = client.post(
        f"/api/v1/sales/orders/{order_no}/payment-attempts",
        json={"payment_type": "alipay"},
    )
    assert resp.status_code == 200, resp.text
    pay_target = resp.json()["pay_target"]
    resp = client.post(pay_target + "/pay", follow_redirects=False)
    assert resp.status_code == 303, resp.text
    conn = _conn(stack)
    try:
        results = provisioning.run_due_jobs(
            conn, stack["stalwart"], "worker-r4", _now(), domain="nopei.com"
        )
        assert results and all(s == "SUCCEEDED" for _j, s in results), results
    finally:
        conn.close()


def _activate(stack, name="sakura", email="buyer@example.com"):
    identity_id, order_no = _register_and_buy(stack, name, email)
    _pay_and_provision(stack, order_no)
    view = stack["client"].get(f"/api/v1/sales/orders/{order_no}").json()
    assert view["state"] == "active", view
    return identity_id, order_no


# --------------------------------------------------------------- 全链


def test_full_chain_unverified_until_banner_confirm(stack):
    identity_id, _order_no = _activate(stack)
    # 开通后身份仍未验证；验证令牌在开通完成时签发（双份同令牌）
    conn = _conn(stack)
    try:
        identity = verification.get_identity(conn, identity_id)
        assert not verification.is_verified(identity)
    finally:
        conn.close()
    verify_rows = _outbox_rows(stack, "RECOVERY_VERIFY")
    inbox_rows = _outbox_rows(stack, "RECOVERY_VERIFY_INBOX")
    assert len(verify_rows) == 1 and len(inbox_rows) == 1
    assert verify_rows[0]["recipient"] == "buyer@example.com"
    assert inbox_rows[0]["recipient"] == "sakura@nopei.com"
    assert verify_rows[0]["token_id"] == inbox_rows[0]["token_id"]
    token = json.loads(verify_rows[0]["payload_json"])["token"]
    # R5/M-01：标记信 payload 只有句柄，无令牌
    inbox_payload = json.loads(inbox_rows[0]["payload_json"])
    assert inbox_payload["marker_id"] == inbox_rows[0]["token_id"]
    assert "token" not in inbox_payload

    client = stack["client"]
    marker_id = inbox_rows[0]["token_id"]
    # 横幅状态（按句柄）：pending
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": marker_id, "account_email": "sakura@nopei.com"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"state": "pending", "email": "buyer@example.com"}

    # 未确认禁找回：公开响应统一受理（R5/M-02），内部不发重置令牌
    resp = client.post(
        "/api/v1/sales/password-resets", json={"address": "sakura@nopei.com"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"accepted": True}
    assert _outbox_rows(stack, "PASSWORD_RESET") == []

    # 句柄不能确认身份：拿 marker_id 当令牌调确认端点必须失败
    # （无效令牌统一 409 STATE，不区分原因）
    resp = client.post(
        "/api/v1/sales/recovery-verifications/confirm",
        json={"token": marker_id},
        headers={"Origin": BANNER_ORIGIN},
    )
    assert resp.status_code == 409, resp.text
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": marker_id, "account_email": "sakura@nopei.com"}
    )
    assert resp.json()["state"] == "pending"

    # 确认只认恢复邮箱邮件里的令牌（落点页路径，跨源带 CORS 头）
    resp = client.post(
        "/api/v1/sales/recovery-verifications/confirm",
        json={"token": token},
        headers={"Origin": BANNER_ORIGIN},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("access-control-allow-origin") == BANNER_ORIGIN

    # 状态转 confirmed；找回恢复可用（把未确认那次请求记的限流
    # 事件拨过 60 秒重发冷却，模拟用户稍后再来找回）
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": marker_id, "account_email": "sakura@nopei.com"}
    )
    assert resp.json()["state"] == "confirmed"
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE rate_limit_events SET created_at=? "
            "WHERE bucket LIKE 'reset_%'",
            ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),),
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.post(
        "/api/v1/sales/password-resets", json={"address": "sakura@nopei.com"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"accepted": True}
    assert len(_outbox_rows(stack, "PASSWORD_RESET")) == 1


def test_banner_cors_preflight_and_foreign_origin(stack):
    client = stack["client"]
    resp = client.options(
        "/api/v1/sales/recovery-banner/status",
        headers={
            "Origin": BANNER_ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 204, resp.text
    assert resp.headers.get("access-control-allow-origin") == BANNER_ORIGIN
    resp = client.post(
        "/api/v1/sales/recovery-banner/status",
        json={"marker_id": "nonexistent"},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"state": "invalid"}
    assert "access-control-allow-origin" not in resp.headers


def test_banner_resend_after_expiry(stack):
    _identity_id, _order_no = _activate(stack)
    inbox_rows = _outbox_rows(stack, "RECOVERY_VERIFY_INBOX")
    old_marker = inbox_rows[0]["token_id"]
    # 旧令牌须在重发前取出：重签会把旧令牌待发邮件的 payload 抹除
    old_token = json.loads(
        _outbox_rows(stack, "RECOVERY_VERIFY")[0]["payload_json"]
    )["token"]
    # 把令牌拨到过期且过冷却（模拟用户隔天才点横幅）
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE verification_tokens SET created_at=?, expires_at=?",
            (
                (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": old_marker, "account_email": "sakura@nopei.com"}
    )
    assert resp.json()["state"] == "expired"
    resp = client.post(
        "/api/v1/sales/recovery-banner/resend", json={"marker_id": old_marker, "account_email": "sakura@nopei.com"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "pending"
    new_rows = _outbox_rows(stack, "RECOVERY_VERIFY")
    assert len(new_rows) == 2
    new_token = json.loads(new_rows[-1]["payload_json"])["token"]
    assert new_token != old_token
    new_inbox = _outbox_rows(stack, "RECOVERY_VERIFY_INBOX")
    assert len(new_inbox) == 2
    new_marker = new_inbox[-1]["token_id"]
    assert new_marker != old_marker
    assert "token" not in json.loads(new_inbox[-1]["payload_json"])
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": new_marker, "account_email": "sakura@nopei.com"}
    )
    assert resp.json()["state"] == "pending"
    # 旧句柄已作废 → invalid
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": old_marker, "account_email": "sakura@nopei.com"}
    )
    assert resp.json()["state"] == "invalid"
    # 无效句柄重发 → 409 STATE
    resp = client.post(
        "/api/v1/sales/recovery-banner/resend", json={"marker_id": "garbage", "account_email": "sakura@nopei.com"}
    )
    assert resp.status_code == 409


def test_register_validation(stack):
    client = stack["client"]
    resp = client.post(
        "/api/v1/sales/recovery-identities", json={"email": "sakura@nopei.com"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "RECOVERY_UNVERIFIED"
    resp = client.post(
        "/api/v1/sales/recovery-identities", json={"email": "not-an-email"}
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/v1/sales/recovery-identities", json={"email": "Buyer@Example.com"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["verified"] is False
    session = client.get("/api/v1/sales/session").json()
    assert session["recovery_email"] == "buyer@example.com"
    assert session["recovery_verified"] is False


# --------------------------------------------------------------- 单元


def test_validate_recovery_email_rules():
    assert sf.validate_recovery_email(" Buyer@Example.com ") == "buyer@example.com"
    for bad in ("", "not-an-email", "a@b", "x@nopei.com", "sakura@nopei.com"):
        with pytest.raises(sf.StorefrontError):
            sf.validate_recovery_email(bad)
    with pytest.raises(sf.StorefrontError):
        sf.validate_recovery_email("buyer@example.com", "buyer@example.com")


def test_token_ttl_and_inbox_copy(conn):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "buyer@example.com", NOW
    )
    token = verification.start_verification(
        conn, identity["id"], NOW, also_deliver_to="newbox@nopei.com"
    )
    row = conn.execute("SELECT * FROM verification_tokens").fetchone()
    delta = (
        datetime.fromisoformat(row["expires_at"])
        - datetime.fromisoformat(row["created_at"])
    ).total_seconds()
    assert delta == 259200  # 72 小时（验证后移口径）
    kinds = {
        r["kind"]
        for r in conn.execute(
            "SELECT kind FROM notification_outbox"
        ).fetchall()
    }
    assert kinds == {"RECOVERY_VERIFY", "RECOVERY_VERIFY_INBOX"}
    # 标记信 payload：只有句柄（＝令牌行 id），无令牌（R5/M-01）
    inbox_row = conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='RECOVERY_VERIFY_INBOX'"
    ).fetchone()
    inbox_payload = json.loads(inbox_row["payload_json"])
    assert inbox_payload["marker_id"] == row["id"]
    assert "token" not in inbox_payload
    marker_id = row["id"]
    assert verification.marker_status(conn, marker_id, NOW)["state"] == "pending"
    assert verification.marker_status(conn, "nope", NOW) == {"state": "invalid"}
    assert verification.identity_for_marker(conn, marker_id)["id"] == identity["id"]
    # 句柄不能确认：拿句柄当令牌确认无效（统一返回 None）、
    # 身份仍未验证
    assert verification.confirm_verification(conn, marker_id, NOW) is None
    assert not verification.is_verified(verification.get_identity(conn, identity["id"]))
    # 令牌确认 → 句柄状态随之 confirmed
    assert verification.confirm_verification(conn, token, NOW) == identity["id"]
    assert verification.marker_status(conn, marker_id, NOW)["state"] == "confirmed"


def test_password_reset_outcomes_for_unverified_account(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn, verify_recovery=False)
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, "p0.local"
    )
    assert status == "SUCCEEDED"
    # 未确认：公开口径统一受理（R5/M-02），内部不发重置令牌；
    # 续租保持统一受理
    outcome = sf.request_password_reset(conn, "buyer01", "1.2.3.4", NOW)
    assert outcome == "accepted"
    assert conn.execute(
        "SELECT COUNT(*) c FROM notification_outbox WHERE kind='PASSWORD_RESET'"
    ).fetchone()["c"] == 0
    assert sf.request_renewal_access(conn, "buyer01", "1.2.3.4", NOW) == "accepted"
    # 不存在的地址：统一受理（不披露）
    assert sf.request_password_reset(conn, "ghost99", "1.2.3.4", NOW) == "accepted"
    # 确认后：找回可用并真发令牌
    row = conn.execute(
        "SELECT payload_json FROM notification_outbox "
        "WHERE kind='RECOVERY_VERIFY'"
    ).fetchone()
    token = json.loads(row["payload_json"])["token"]
    assert verification.confirm_verification(conn, token, NOW) == fx["identity_id"]
    later = NOW + timedelta(minutes=5)
    assert sf.request_password_reset(conn, "buyer01", "1.2.3.4", later) == "accepted"
    assert conn.execute(
        "SELECT COUNT(*) c FROM notification_outbox WHERE kind='PASSWORD_RESET'"
    ).fetchone()["c"] == 1


def test_gate_test_mode_requires_verified_allowlisted_identity(stack):
    # R5/M-03：gate=test 时名单比对只认**已验证**身份邮箱——购前
    # 验证取消后，未验证身份即使填了名单内邮箱也不得过门。
    gated_app = create_app(
        stack["db_path"],
        PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/"),
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stack["stalwart"].set_password_hash,
        cookie_secure=False,
        commerce_gate="test",
        test_subject_emails=["buyer@example.com"],
    )
    client = TestClient(gated_app)

    def register(email):
        resp = client.post(
            "/api/v1/sales/recovery-identities", json={"email": email}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["identity_id"]

    def mark_verified(identity_id):
        conn = _conn(stack)
        try:
            conn.execute(
                "UPDATE recovery_identities SET verified_at=? WHERE id=?",
                (_now().isoformat(), identity_id),
            )
            conn.commit()
        finally:
            conn.close()

    def try_order(name, identity_id):
        return client.post(
            "/api/v1/sales/orders",
            json={
                "name": name, "term_code": "month", "password": PASSWORD,
                "password_confirm": PASSWORD,
                "recovery_identity_id": identity_id,
                "idempotency_key": f"idem-gate-{name}",
                "terms_accepted": True,
            },
        )

    # 名单内邮箱但未验证 → 503
    identity_id = register("buyer@example.com")
    resp = try_order("gateone", identity_id)
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == sf.ERR_SALES_CLOSED

    # 已验证＋名单内 → 放行
    mark_verified(identity_id)
    resp = try_order("gatetwo", identity_id)
    assert resp.status_code == 200, resp.text

    # 已验证但名单外 → 503
    other_id = register("other@example.com")
    mark_verified(other_id)
    resp = try_order("gatethree", other_id)
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == sf.ERR_SALES_CLOSED


def test_gate_test_mode_preverify_entry_for_allowlisted_subject(stack):
    # R6/M-03：gate=test 时名单主体登记即签发验证令牌，可经邮件
    # 链接（确认端点）真实完成验证后建单，全程不碰 DB 直改；
    # 名单外不签发；open 模式登记永不签发（消费者口径不变）。
    gated_app = create_app(
        stack["db_path"],
        PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/"),
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stack["stalwart"].set_password_hash,
        cookie_secure=False,
        commerce_gate="test",
        test_subject_emails=["buyer@example.com"],
    )
    client = TestClient(gated_app)

    def try_order(name, identity_id):
        return client.post(
            "/api/v1/sales/orders",
            json={
                "name": name, "term_code": "month", "password": PASSWORD,
                "password_confirm": PASSWORD,
                "recovery_identity_id": identity_id,
                "idempotency_key": f"idem-pre-{name}",
                "terms_accepted": True,
            },
        )

    # 名单内登记 → 签发验证令牌（预验证入口）
    resp = client.post(
        "/api/v1/sales/recovery-identities",
        json={"email": "buyer@example.com"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["verified"] is False
    assert resp.json()["verification_issued"] is True
    identity_id = resp.json()["identity_id"]
    rows = _outbox_rows(stack, "RECOVERY_VERIFY")
    assert len(rows) == 1 and rows[0]["recipient"] == "buyer@example.com"
    token = json.loads(rows[0]["payload_json"])["token"]

    # 未验证仍被 gate 拦下
    resp = try_order("prefirst", identity_id)
    assert resp.status_code == 503, resp.text

    # 经邮件链接完成验证（确认端点＝落点页背后的动作）
    resp = client.post(
        "/api/v1/sales/recovery-verifications/confirm", json={"token": token}
    )
    assert resp.status_code == 200, resp.text

    # 验证后建单放行——死锁解除
    resp = try_order("presecond", identity_id)
    assert resp.status_code == 200, resp.text

    # 名单外登记 → 不签发
    resp = client.post(
        "/api/v1/sales/recovery-identities",
        json={"email": "other@example.com"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["verification_issued"] is False
    assert len(_outbox_rows(stack, "RECOVERY_VERIFY")) == 1

    # open 模式登记 → 永不签发（普通消费者购买前验证不恢复）
    resp = stack["client"].post(
        "/api/v1/sales/recovery-identities",
        json={"email": "openbuyer@example.com"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["verification_issued"] is False
    assert len(_outbox_rows(stack, "RECOVERY_VERIFY")) == 1
