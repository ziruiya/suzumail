"""契约 §F / SALES-06：生命周期、付费续租、删户与地址再售。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from jmap_emulator import JmapEmulator, make_client
from sales_api import availability, claims, committed, inventory, lifecycle, orders, pricing, provisioning, storefront
from sales_api.db import parse_iso, utc_iso
from sales_api.stalwart_client import account_restrictions
from test_provisioning import DOMAIN, PASSWORD, QUOTA, make_paid_order

START = datetime(2027, 1, 31, 3, tzinfo=timezone.utc)
ADDRESS = f"buyer01@{DOMAIN}"


@pytest.fixture()
def active(conn):
    emulator = JmapEmulator()
    emulator.now = START
    emulator.known_passwords[ADDRESS] = PASSWORD
    client = make_client(emulator)
    fx = make_paid_order(conn, now=START)
    assert provisioning.run_job(conn, client, fx["job_id"], "sales06", START, DOMAIN) == "SUCCEEDED"
    account_id = orders.get_order(conn, fx["order_no"])["account_id"]
    account = dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone())
    # SALES-07 R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED：部署口径下
    # 权威删除账本在部署时显式初始化、删除确认只追加（追加不再
    # 顺带建账）。本夹具模拟完整部署，故在此完成初始化（默认
    # 路径＝销售库同目录 deletion-authority.db）；删除行为断言
    # 本身不变。
    from pathlib import Path

    from sales_api import backup as _backup_mod

    _db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    _backup_mod.initialize_authority(
        Path(_db_path).parent / "deletion-authority.db")
    return emulator, client, account


def _advance(conn, active, days):
    emulator, client, account = active
    initial = conn.execute(
        "SELECT expires_at FROM subscriptions WHERE order_id=?", (account["order_id"],)
    ).fetchone()
    now = parse_iso(initial["expires_at"]) + timedelta(days=days)
    emulator.now = now
    return now, lifecycle.run_lifecycle(conn, client, now, DOMAIN)


def _renewal(conn, account, now, quote=None, *, key="sales06-renewal"):
    order = orders.create_order(
        conn, customer_id=account["customer_id"], normalized_address=account["normalized_address"],
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=quote.quoted_amount_minor if quote else 990, currency="CNY",
        quota_bytes=QUOTA, idempotency_key=key, now=now, order_type="RENEWAL",
        quote_id=quote.quote_id if quote else None,
    )
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?", (account["id"], order))
    assert orders.mark_paid(conn, order, now)
    return order


def _apply(conn, active, paid, *, executed=None, quote=None):
    emulator, client, account = active
    order = _renewal(conn, account, paid, quote)
    job = lifecycle.enqueue_renewal(conn, order, paid)
    assert lifecycle.enqueue_renewal(conn, order, paid) == job
    emulator.now = executed or paid
    assert lifecycle.run_due_renewals(conn, client, "sales06", emulator.now, DOMAIN) == 1
    assert lifecycle.run_due_renewals(conn, client, "sales06", emulator.now, DOMAIN) == 0
    return lifecycle._latest_subscription(conn, account["id"])


def _case(conn, active):
    now, counts = _advance(conn, active, 31)
    assert counts["deletion_pending"] == 1
    case, = lifecycle.list_deletion_cases(conn, "PENDING")
    return now, case


def _events(conn, kind):
    return [
        (row["recipient"], json.loads(row["payload_json"]))
        for row in conn.execute(
            "SELECT * FROM notification_outbox WHERE kind=? ORDER BY rowid", (kind,)
        )
    ]


def test_lifecycle_notices_and_remote_restrictions(conn, active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    external_pid = emulator.add_account("admin")
    external_before = json.dumps(emulator.raw_account(external_pid), sort_keys=True)
    # SALES-07-B 挂接：此时账户账龄 29 天（到期前 1 天），冷启动
    # L1→L2 升档在本轮评估中真实发生一次，计数如实为 promoted=1。
    assert _advance(conn, active, -1)[1] == dict(
        grace=0, suspended=0, deletion_pending=0, failed=0,
        tier=dict(promoted=1, blocked=0, failed=0))
    now, counts = _advance(conn, active, 1)
    assert counts["grace"] == 1
    # SALES-08 R2 (D-1): the L1->L2 promotion in the advance above now
    # also lands the suzuTierL2 marker on the remote principal (tier
    # sync); the GRACE restriction itself is unchanged.
    assert emulator.raw_account(pid)["permissions"] == {
        "@type": "Merge", "disabledPermissions": {"emailSend": True},
        "enabledPermissions": {"suzuTierL2": True},
    }
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"
    assert _advance(conn, active, 1)[1]["grace"] == 0
    assert _events(conn, "LIFECYCLE_NOTICE")[0][0] == "buyer@example.com"
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "GRACE"

    now, counts = _advance(conn, active, 10)
    assert counts["suspended"] == 1
    assert account_restrictions(emulator.raw_account(pid), now) == {
        "login_expired": True, "any_secondary_expired": True,
        "send_blocked": True, "receive_blocked": True,
    }
    assert client.classify_user_login(ADDRESS, PASSWORD) == "AUTH_FAILED"
    assert conn.execute("SELECT status FROM mail_accounts WHERE id=?", (account["id"],)).fetchone()["status"] == "SUSPENDED"

    now, case = _case(conn, active)
    assert case["stalwart_principal_id"] == pid
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "DELETION_PENDING"
    notices = _events(conn, "LIFECYCLE_NOTICE")
    assert [payload["event"] for _, payload in notices] == [
        "GRACE_START", "SUSPENDED_START", "DELETION_NOTICE",
    ]
    assert all(email == "buyer@example.com" for email, _ in notices)
    assert json.dumps(emulator.raw_account(external_pid), sort_keys=True) == external_before


def test_grace_renewal_restores_and_preserves_month_end_anchor(conn, active):
    emulator, client, account = active
    now, _ = _advance(conn, active, 1)
    before = lifecycle.get_price_lock(conn, account["id"])
    sub = _apply(conn, active, now)
    assert parse_iso(sub["starts_at"]) == START.replace(month=2, day=28)
    assert parse_iso(sub["expires_at"]) == START.replace(month=3)
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"
    raw = emulator.raw_account(account["stalwart_principal_id"])
    assert "expiresAt" not in raw["credentials"]["0"]
    # SALES-08 R2 (D-1): renewal restore lifts the GRACE restrictions
    # but preserves the account's tier marker (ledger tier is L2 after
    # the advances above); the restored object is no longer a bare
    # Inherit.
    assert raw["permissions"] == {
        "@type": "Merge", "disabledPermissions": {},
        "enabledPermissions": {"suzuTierL2": True},
    }
    assert lifecycle.get_price_lock(conn, account["id"]) == before
    assert conn.execute("SELECT count(*) FROM entitlement_ledger WHERE entry_type='RENEWAL'").fetchone()[0] == 1
    assert len(_events(conn, "RENEWAL_APPLIED")) == 1


def test_frozen_renewal_restarts_term_and_locks_new_quote(conn, active):
    _, client, account = active
    paid, _ = _advance(conn, active, 10)
    executed = paid + timedelta(hours=2)
    quote = pricing.quote_locked(
        conn, "buyer01", "month", paid,
        locked_monthly_minor=2721, locked_base_monthly_minor=2721,
        locked_multiplier_bps=10000, lock_pricing_version="new-snapshot",
    )
    sub = _apply(conn, active, paid, executed=executed, quote=quote)
    assert parse_iso(sub["starts_at"]) == executed
    assert parse_iso(sub["expires_at"]) == executed.replace(month=4)
    lock = lifecycle.get_price_lock(conn, account["id"])
    assert lock["locked_monthly_minor"] == quote.monthly_minor
    assert lock["original_pricing_version"] == quote.pricing_version
    assert parse_iso(lock["price_lock_started_at"]) == executed
    assert lock["price_lock_status"] == "ACTIVE"
    assert conn.execute("SELECT 1 FROM audit_events WHERE event_type='PRICE_LOCK_BROKEN'").fetchone()
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"


def test_approved_deletion_releases_capacity_and_allows_resale(conn, active):
    emulator, client, account = active
    now, case = _case(conn, active)
    pid = account["stalwart_principal_id"]
    assert lifecycle.execute_deletion(conn, client, case["id"], now) == {
        "ok": False, "blocked_reason": "CASE_NOT_APPROVED",
    }
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["ok"]
    assert pid not in emulator.accounts
    tombstone = conn.execute("SELECT * FROM tombstones WHERE normalized_address='buyer01'").fetchone()
    assert (tombstone["former_principal_id"], tombstone["ownership_epoch"], tombstone["reuse_allowed"]) == (pid, 1, 1)
    claim = claims.get_claim(conn, "buyer01")
    assert (claim["claim_type"], claim["claim_status"]) == ("TOMBSTONE", "RELEASED")
    assert committed.committed_snapshot(conn, 0, now).sales_quota_bytes == 0
    source = inventory.StalwartInventorySource(client, DOMAIN)
    assert inventory.sync_inventory(conn, source, now).ok
    assert availability.check_availability(conn, "buyer01", now) == availability.AVAILABLE
    assert conn.execute("SELECT 1 FROM audit_events WHERE event_type='ACCOUNT_DELETED'").fetchone()

    conn.execute("UPDATE orders SET idempotency_key='first-owner' WHERE order_no=?", (account["order_id"],))
    password = "Another-Buyers-43!"
    fx = make_paid_order(conn, password=password, now=now)
    assert provisioning.run_job(conn, client, fx["job_id"], "sales06", now, DOMAIN) == "SUCCEEDED"
    new = conn.execute("SELECT * FROM mail_accounts WHERE order_id=?", (fx["order_no"],)).fetchone()
    new_pid = new["stalwart_principal_id"]
    assert new["ownership_epoch"] == account["ownership_epoch"] + 1
    assert new_pid != pid and pid not in emulator.accounts
    assert emulator.raw_account(new_pid)["credentials"]["0"]["secret"] == fx["phc"]
    emulator.known_passwords[ADDRESS] = password
    assert client.classify_user_login(ADDRESS, PASSWORD) == "AUTH_FAILED"
    assert client.classify_user_login(ADDRESS, password) == "SUCCESS"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_deletion_blocks_pending_refund(conn, active):
    emulator, client, account = active
    now, case = _case(conn, active)
    conn.execute("UPDATE orders SET refund_status='PENDING' WHERE order_no=?", (account["order_id"],))
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "UNRESOLVED_FUNDS"
    assert lifecycle.list_deletion_cases(conn, "BLOCKED")[0]["blocked_reason"] == "UNRESOLVED_FUNDS"
    assert account["stalwart_principal_id"] in emulator.accounts


def test_renewal_cancels_approved_deletion(conn, active):
    _, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    sub = _apply(conn, active, now)
    assert parse_iso(sub["starts_at"]) == now
    assert lifecycle.list_deletion_cases(conn, "CANCELLED")[0]["id"] == case["id"]
    assert conn.execute("SELECT status FROM mail_accounts WHERE id=?", (account["id"],)).fetchone()["status"] == "ACTIVE"
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "CASE_NOT_APPROVED"


def test_deleted_account_renewals_go_to_manual_review(conn, active):
    _, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["ok"]
    session = {
        "_id": storefront.new_session(conn, now), "renewal_account_id": account["id"],
        "renewal_grant_expires_at": utc_iso(now + timedelta(minutes=1)),
    }
    with pytest.raises(storefront.StorefrontError) as exc:
        storefront.create_renewal_order(conn, session, term_code="month", idempotency_key="deleted", now=now)
    assert exc.value.code == storefront.ERR_STATE
    order = _renewal(conn, account, now)
    job = lifecycle.enqueue_renewal(conn, order, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06", now, DOMAIN) == 0
    assert conn.execute("SELECT job_status FROM renewal_jobs WHERE job_id=?", (job,)).fetchone()["job_status"] == "MANUAL_REVIEW"
    assert orders.get_order(conn, order)["fulfillment_status"] == "MANUAL_REVIEW"


def test_deletion_cannot_overtake_paid_renewal(conn, active):
    _, client, account = active
    now, case = _case(conn, active)
    order = _renewal(conn, account, now)
    lifecycle.enqueue_renewal(conn, order, now)
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "RENEWAL_IN_FLIGHT"


def test_unknown_renewal_retries_without_extending_twice(conn, active):
    emulator, client, account = active
    now, _ = _advance(conn, active, 1)
    order = _renewal(conn, account, now)
    job = lifecycle.enqueue_renewal(conn, order, now)
    emulator.down = True
    assert lifecycle.run_due_renewals(conn, client, "sales06", now, DOMAIN) == 0
    waiting = conn.execute("SELECT * FROM renewal_jobs WHERE job_id=?", (job,)).fetchone()
    assert waiting["job_status"] == "UNKNOWN"
    assert parse_iso(waiting["next_retry_at"]) == now + timedelta(seconds=30)
    assert lifecycle._latest_subscription(conn, account["id"])["order_id"] == account["order_id"]
    emulator.down = False
    assert lifecycle.run_due_renewals(conn, client, "sales06", now, DOMAIN) == 0
    assert lifecycle.run_due_renewals(conn, client, "sales06", now + timedelta(seconds=30), DOMAIN) == 0
    retry = now + timedelta(seconds=300)
    assert lifecycle.run_due_renewals(conn, client, "sales06", retry, DOMAIN) == 1
    assert lifecycle.run_due_renewals(conn, client, "sales06", retry, DOMAIN) == 0
    assert lifecycle._latest_subscription(conn, account["id"])["order_id"] == order
