"""开户 Saga（契约 §E/§J SALES-02）：全链、幂等、接管、不覆盖、重试。"""

from __future__ import annotations

from datetime import datetime, timedelta

from sales_api import (
    capacity,
    claims,
    credentials,
    orders,
    provisioning,
    verification,
)

from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client

QUOTA = 20_000_000_000
PASSWORD = "Buyer-Chosen-42!"
DOMAIN = "p0.local"


class FakeDisk:
    def total_bytes(self) -> int:
        return 2_000_000_000_000

    def used_bytes(self) -> int:
        return 100_000_000_000


def make_inputs(now: datetime = NOW) -> capacity.AdmissionInputs:
    return capacity.AdmissionInputs(
        committed_quota_bytes=0,
        host_ok=True,
        backup_ok=True,
        relay_ok=True,
        observed_at=now,
    )


def make_paid_order(
    conn,
    address: str = "buyer01",
    password: str = PASSWORD,
    algorithm: str = "pbkdf2-sha256",
    verify_recovery: bool = True,
    now: datetime = NOW,
) -> dict:
    """组装一单可开通状态：已验证恢复邮箱＋已付容量预留＋已付锁名＋
    凭据预置＋订单已付款＋开户任务已入队（付款确认事件链的落点）。"""
    fresh_empty_sync(conn, now)
    customer = verification.create_customer(conn, now)
    identity = verification.get_or_create_identity(
        conn, customer, "buyer@example.com", now
    )
    if verify_recovery:
        token = verification.start_verification(conn, identity["id"], now)
        assert verification.confirm_verification(conn, token, now) == identity["id"]
    result, rid = capacity.admit_and_reserve(
        conn, address, QUOTA, FakeDisk(), make_inputs(now), now
    )
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn,
        customer_id=customer,
        normalized_address=address,
        plan_code="mail20",
        plan_version=1,
        duration_months=1,
        amount_minor=990,
        currency="CNY",
        quota_bytes=QUOTA,
        idempotency_key=f"prov-{address}",
        recovery_identity_id=identity["id"],
        capacity_reservation_id=rid,
        now=now,
    )
    claim_res = claims.create_claim(conn, address, now, order_id=order_no)
    assert claim_res.ok, claim_res.reason
    assert capacity.mark_paid_capacity(conn, rid, now)
    claim = claims.get_claim(conn, address)
    assert claims.mark_paid_provisioning(
        conn, address, order_no, claim["version"], now
    )
    phc = credentials.hash_password(password, algorithm)
    credentials.store_preset(conn, order_no, phc, now)
    assert orders.mark_paid(conn, order_no, now)
    job_id = provisioning.enqueue_provisioning(conn, order_no, now)
    return {
        "order_no": order_no,
        "job_id": job_id,
        "reservation_id": rid,
        "identity_id": identity["id"],
        "phc": phc,
    }


def test_happy_path_full_chain(conn):
    emu = JmapEmulator()
    client = make_client(emu)
    fx = make_paid_order(conn)
    status = provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN)
    assert status == "SUCCEEDED"
    # Stalwart 侧：恰好一个账户、标记归属、配额精确、哈希原样导入
    assert len(emu.accounts) == 1
    account = next(iter(emu.accounts.values()))
    assert account["emailAddress"] == "buyer01@p0.local"
    assert account["description"] == provisioning.order_marker(fx["order_no"])
    assert account["quotas"] == {"maxDiskQuota": QUOTA}
    assert emu.raw_account(account["id"])["credentials"]["0"]["secret"] == fx["phc"]
    # 销售侧落账：账户/订阅/账本各一、权益只记一次
    mail = conn.execute("SELECT * FROM mail_accounts").fetchone()
    assert mail["stalwart_principal_id"] == account["id"]
    assert mail["quota_bytes"] == QUOTA
    assert mail["capacity_generation"] is not None
    assert conn.execute("SELECT COUNT(*) c FROM subscriptions").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"] == 1
    reservation = conn.execute(
        "SELECT * FROM capacity_reservations WHERE id=?", (fx["reservation_id"],)
    ).fetchone()
    assert reservation["status"] == "HANDED_OVER"
    assert reservation["handover_generation"] == mail["capacity_generation"]
    # 锁转 ACCOUNT、预置销毁、订单完成、欢迎 Outbox（不含密码）
    claim = claims.get_claim(conn, "buyer01")
    assert claim["claim_type"] == "ACCOUNT"
    preset = credentials.get_preset(conn, fx["order_no"])
    assert preset["state"] == "DESTROYED" and preset["phc_hash"] is None
    order = orders.get_order(conn, fx["order_no"])
    assert order["fulfillment_status"] == "COMPLETED"
    assert order["account_id"] == mail["id"]
    outbox = conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='PROVISIONED_WELCOME'"
    ).fetchone()
    assert outbox is not None and PASSWORD not in outbox["payload_json"]


def test_no_plaintext_or_hash_leak_in_records(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    provisioning.run_job(conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN)
    for table in ("provisioning_steps", "audit_events", "notification_outbox"):
        for row in conn.execute(f"SELECT * FROM {table}").fetchall():
            blob = "|".join(str(v) for v in dict(row).values())
            assert PASSWORD not in blob
            assert fx["phc"] not in blob


def test_duplicate_event_and_rerun_idempotent(conn):
    emu = JmapEmulator()
    client = make_client(emu)
    fx = make_paid_order(conn)
    # 重复投递付款确认事件：同一 job
    again = provisioning.enqueue_provisioning(conn, fx["order_no"], NOW)
    assert again == fx["job_id"]
    assert provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN) == "SUCCEEDED"
    # 终态重跑直接返回，不重复建户/记账
    assert provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN) == "SUCCEEDED"
    assert emu.create_calls == 1
    assert len(emu.accounts) == 1
    assert conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"] == 1


def test_foreign_account_never_overwritten(conn):
    emu = JmapEmulator()
    foreign_id = emu.add_account(
        "buyer01", secret="Foreign-Pass-999", description="someone else"
    )
    fx = make_paid_order(conn)
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    )
    assert status == "MANUAL_REVIEW"
    job = provisioning.get_job(conn, fx["job_id"])
    assert job["last_error_code"] == "ADDRESS_OWNED_BY_OTHER"
    assert emu.create_calls == 0
    foreign = emu.raw_account(foreign_id)
    assert foreign["credentials"]["0"]["secret"] == "Foreign-Pass-999"
    assert foreign["description"] == "someone else"
    assert conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"] == 0


def test_transport_failure_then_retry_succeeds(conn):
    emu = JmapEmulator()
    emu.fail_create_transport_once = True  # 建户请求没生效（传输失败）
    client = make_client(emu)
    fx = make_paid_order(conn)
    first = provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN)
    assert first in ("RETRY_WAIT", "UNKNOWN")
    assert len(emu.accounts) == 0
    later = NOW + timedelta(seconds=31)
    assert provisioning.run_job(conn, client, fx["job_id"], "w1", later, DOMAIN) == "SUCCEEDED"
    assert len(emu.accounts) == 1


def test_lost_create_response_adopted_not_rebuilt(conn):
    emu = JmapEmulator()
    emu.fail_create_response_once = True  # 已建成但响应丢失
    client = make_client(emu)
    fx = make_paid_order(conn)
    first = provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN)
    assert first == "UNKNOWN"
    assert len(emu.accounts) == 1  # 服务端其实已建
    job = provisioning.get_job(conn, fx["job_id"])
    assert job["stalwart_principal_id"] is None  # 我方未落 id，须靠标记接管
    later = NOW + timedelta(seconds=31)
    assert provisioning.run_job(conn, client, fx["job_id"], "w1", later, DOMAIN) == "SUCCEEDED"
    assert emu.create_calls == 1  # 没有重建第二个账户
    assert len(emu.accounts) == 1


def test_unverified_recovery_provisions_and_issues_verification(conn):
    """2026-12-06 主人改令（取代旧「未验证拦开通」口径）：恢复邮箱
    未验证照常开通；开通完成时签发验证令牌——令牌只发恢复邮箱，
    新邮箱内标记信只有非凭据标记句柄（同一令牌行，R5/M-01 凭据
    分离），身份保持 UNVERIFIED 直至确认。"""
    emu = JmapEmulator()
    fx = make_paid_order(conn, verify_recovery=False)
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    )
    assert status == "SUCCEEDED"
    assert len(emu.accounts) == 1
    identity = verification.get_identity(conn, fx["identity_id"])
    assert not verification.is_verified(identity)
    rows = conn.execute(
        "SELECT kind, recipient, payload_json, token_id FROM "
        "notification_outbox WHERE kind IN "
        "('RECOVERY_VERIFY', 'RECOVERY_VERIFY_INBOX')"
    ).fetchall()
    by_kind = {r["kind"]: r for r in rows}
    assert set(by_kind) == {"RECOVERY_VERIFY", "RECOVERY_VERIFY_INBOX"}
    assert by_kind["RECOVERY_VERIFY"]["recipient"] == "buyer@example.com"
    assert by_kind["RECOVERY_VERIFY_INBOX"]["recipient"] == "buyer01@p0.local"
    assert (
        by_kind["RECOVERY_VERIFY"]["token_id"]
        == by_kind["RECOVERY_VERIFY_INBOX"]["token_id"]
    )
    import json as _json

    token = _json.loads(by_kind["RECOVERY_VERIFY"]["payload_json"])["token"]
    # 标记信 payload 只有句柄、无令牌；句柄不能确认身份
    inbox_payload = _json.loads(by_kind["RECOVERY_VERIFY_INBOX"]["payload_json"])
    assert inbox_payload["marker_id"] == by_kind["RECOVERY_VERIFY"]["token_id"]
    assert "token" not in inbox_payload
    # 确认只认恢复邮箱邮件里的令牌，确认后身份转已验证
    assert verification.confirm_verification(conn, token, NOW) == fx["identity_id"]
    assert verification.is_verified(
        verification.get_identity(conn, fx["identity_id"])
    )


def test_quota_mismatch_corrected_and_read_back(conn):
    emu = JmapEmulator()
    emu.create_quota_override = 5  # 建户时配额被写成 5
    fx = make_paid_order(conn)
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    )
    assert status == "SUCCEEDED"
    account = next(iter(emu.accounts.values()))
    assert account["quotas"] == {"maxDiskQuota": QUOTA}


def test_retry_exhaustion_fails_with_alert(conn):
    emu = JmapEmulator()
    emu.down = True
    client = make_client(emu)
    fx = make_paid_order(conn)
    now = NOW
    status = ""
    for _ in range(provisioning.MAX_ATTEMPTS):
        status = provisioning.run_job(conn, client, fx["job_id"], "w1", now, DOMAIN)
        now = now + timedelta(seconds=1801)  # 越过最大退避
    assert status == "FAILED"
    order = orders.get_order(conn, fx["order_no"])
    assert order["fulfillment_status"] == "PROVISION_FAILED"
    alert = conn.execute(
        "SELECT * FROM audit_events WHERE event_type='PROVISIONING_ALERT'"
    ).fetchone()
    assert alert is not None


def test_lease_blocks_second_worker(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    job = provisioning.get_job(conn, fx["job_id"])
    conn.execute(
        "UPDATE provisioning_jobs SET job_status='RUNNING', lease_owner='other', "
        "lease_expires_at=? WHERE job_id=?",
        ((NOW + timedelta(seconds=300)).isoformat(), fx["job_id"]),
    )
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    )
    assert status == "RUNNING"
    assert len(emu.accounts) == 0
    assert job is not None
