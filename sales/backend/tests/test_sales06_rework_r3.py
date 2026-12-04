"""SALES-06 R3 closure checks for the seven R2 residuals.

M-01/M-09 account-level freeze, M-03/M-04 UNKNOWN convergence and
deletion protection, M-06 tenant renewal vs public inventory policy,
M-08 quote/payment boundary rules. (M-05 is live-evidence only.)
"""

import shutil
from datetime import timedelta

import pytest

from sales_api import db, lifecycle, orders, pricing, remote_ops
from sales_api.db import parse_iso, utc_iso
from sales_api.stalwart_client import StalwartUnavailable, account_restrictions

from test_provisioning import DOMAIN, PASSWORD, QUOTA
from test_sales06_lifecycle import ADDRESS, START, _advance, _apply, _case, _renewal, active


# ---------------------------------------------------------------- M-03

def _restriction_op(conn, client, account, *, reached=False):
    """Claim a restriction op whose plan is never reached remotely."""
    pid = account["stalwart_principal_id"]
    remote = client.get_account(pid)
    permissions = remote.get("permissions") or {"@type": "Inherit"}
    plan = {
        "permissions_before": permissions,
        "permissions_after": {
            "@type": "Merge", "disabledPermissions": {"emailSend": True},
        } if not reached else permissions,
        "expiry_before": None,
    }
    detail = {"pid": pid, "address": ADDRESS, "target": "GRACE", "plan": plan}
    return remote_ops.claim(
        conn, account["id"], "LIFECYCLE_ADVANCE", "sub:GRACE", "worker-a", START, detail,
    )


def test_m03_unchanged_readback_stays_unknown_never_intent(conn, active):
    _, client, account = active
    op = _restriction_op(conn, client, account)
    assert op["state"] == "RUNNING"
    expired = START + timedelta(seconds=remote_ops.LEASE_SECONDS)
    # Lease expired, remote unchanged, target not reached: the op must
    # NOT go back to INTENT (the old write may still land late); it
    # stays UNKNOWN and keeps blocking conflicting remote operations.
    assert lifecycle.reconcile_remote_ops(conn, client, op, expired) == "WAIT"
    current = remote_ops.pending(conn, account["id"])
    assert current["state"] == "UNKNOWN"
    assert remote_ops.claim(
        conn, account["id"], "RENEWAL_APPLY", "order-1", "worker-b", expired, {},
    ) is None
    # Reconciling again much later still never reopens it.
    later = expired + timedelta(hours=1)
    assert lifecycle.reconcile_remote_ops(conn, client, current, later) == "WAIT"
    assert remote_ops.pending(conn, account["id"])["state"] == "UNKNOWN"


def test_m03_manual_op_blocks_conflicting_claims(conn, active):
    _, client, account = active
    op = _restriction_op(conn, client, account)
    remote_ops.update(conn, op, "MANUAL", START)
    # MANUAL is inside the mutual-exclusion set (M-03-R1): a different
    # operation on the same account cannot be claimed while it stands.
    assert remote_ops.claim(
        conn, account["id"], "RENEWAL_APPLY", "order-1", "worker-b", START, {},
    ) is None
    assert remote_ops.pending(conn, account["id"])["state"] == "MANUAL"


def test_0022_widens_deletion_execution_state_check(tmp_path, monkeypatch):
    original = db.MIGRATIONS_DIR
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for path in original.glob("*.sql"):
        if path.name < "0022":
            shutil.copyfile(path, legacy / path.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", legacy)
    conn = db.connect(tmp_path / "upgrade.db")
    db.migrate(conn)
    ts = utc_iso(START)
    conn.execute("INSERT INTO customers VALUES ('customer', ?, ?)", (ts, ts))
    conn.execute(
        "INSERT INTO orders (order_no, order_type, customer_id, normalized_address, plan_code, "
        "plan_version, duration_months, amount_minor, currency, quota_bytes, order_status, "
        "payment_status, fulfillment_status, refund_status, idempotency_key, created_at, updated_at) "
        "VALUES ('purchase', 'PURCHASE', 'customer', 'buyer', 'mail20', 1, 1, 990, 'CNY', 20, "
        "'COMPLETED', 'PAID', 'COMPLETED', 'NONE', 'purchase', ?, ?)", (ts, ts),
    )
    conn.execute(
        "INSERT INTO mail_accounts (id, normalized_address, stalwart_principal_id, customer_id, "
        "order_id, quota_bytes, status, created_at, updated_at) "
        "VALUES ('owner', 'buyer', 'principal', 'customer', 'purchase', 20, 'ACTIVE', ?, ?)",
        (ts, ts),
    )
    conn.execute(
        "INSERT INTO deletion_cases (id, account_id, normalized_address, "
        "stalwart_principal_id, status, created_at, execution_state) "
        "VALUES ('case1', 'owner', 'buyer', 'principal', 'APPROVED', ?, 'UNKNOWN')",
        (ts,),
    )
    monkeypatch.setattr(db, "MIGRATIONS_DIR", original)
    assert db.migrate(conn) == ["0022_sales06_r3", "0023_sales06_r4", "0024_sales06_r5",
                                "0025_sales07_telegram", "0026_sales07_risk",
                                "0027_sales07_tier", "0028_sales07_abuse",
                                "0029_sales07_remote_ops_kind", "0030_sales07_r2",
                                "0031_sales07_r3", "0032_sales07_r4", "0033_sales08_r2"]
    row = conn.execute("SELECT * FROM deletion_cases WHERE id='case1'").fetchone()
    assert row["execution_state"] == "UNKNOWN"
    conn.execute("UPDATE deletion_cases SET execution_state='MANUAL' WHERE id='case1'")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


# ---------------------------------------------------------------- M-04

def test_m04_manual_deletion_keeps_protection(conn, active):
    emulator, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "operator", now)
    pid = account["stalwart_principal_id"]
    emulator.raw_account(pid)["emailAddress"] = "tampered@nopei.com"
    result = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert result["blocked_reason"] == "PRINCIPAL_MISMATCH"
    settled = lifecycle.list_deletion_cases(conn)[0]
    # R2 set execution_state='NONE' here, silently lifting protection.
    assert settled["execution_state"] == "MANUAL"
    assert remote_ops.deletion_in_execution(conn, account["id"])
    order_no = _renewal(conn, account, now)
    order = orders.get_order(conn, order_no)
    assert remote_ops.renewal_binding_error(conn, order) == "DELETION_IN_EXECUTION"
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "CASE_IN_EXECUTION"


# ---------------------------------------------------------------- M-06

def test_m06_reserved_policy_blocks_public_sale_not_tenant_renewal(conn):
    name = "abc"
    conn.execute(
        "UPDATE pricing_tier_policies SET minimum_term_months=1 "
        "WHERE pricing_version=? AND tier_code='len3'",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, pricing_version, updated_at) "
        "VALUES (?, 'RESERVED', NULL, 3, ?, ?)",
        (name, pricing.CURRENT_PRICING_VERSION, utc_iso(START)),
    )
    with pytest.raises(pricing.NotQuotable):
        pricing.quote(conn, name, "three_year", START)
    with pytest.raises(pricing.NotQuotable):
        pricing.compute_monthly(conn, name)
    # The sitting tenant's renewal path must not consult the public
    # sales-visibility policy; the per-address minimum term still holds.
    assert pricing.locked_minimum_term(conn, name) == 3
    locked = pricing.quote_locked(
        conn, name, "three_year", START,
        locked_monthly_minor=1000, locked_base_monthly_minor=1000,
        locked_multiplier_bps=10000,
        lock_pricing_version=pricing.CURRENT_PRICING_VERSION,
    )
    assert locked.term_months == 36


# ---------------------------------------------------------------- M-08

def test_m08_locked_quote_validity_capped_at_boundary(conn):
    cap = START + timedelta(minutes=5)
    locked = pricing.quote_locked(
        conn, "abc", "three_year", START,
        locked_monthly_minor=1000, locked_base_monthly_minor=1000,
        locked_multiplier_bps=10000,
        lock_pricing_version=pricing.CURRENT_PRICING_VERSION,
        valid_until=cap,
    )
    assert parse_iso(locked.quote_expires_at) == cap
    uncapped = pricing.quote_locked(
        conn, "abc", "three_year", START,
        locked_monthly_minor=1000, locked_base_monthly_minor=1000,
        locked_multiplier_bps=10000,
        lock_pricing_version=pricing.CURRENT_PRICING_VERSION,
    )
    assert parse_iso(uncapped.quote_expires_at) == START + timedelta(
        minutes=pricing.QUOTE_TTL_MINUTES)


def _active_lock(conn, account):
    quote = pricing.quote(conn, account["normalized_address"], "month", START)
    conn.execute(
        "UPDATE orders SET amount_minor=?, term_code=? WHERE order_no=?",
        (quote.quoted_amount_minor, quote.term_code, account["order_id"]),
    )
    purchase = orders.get_order(conn, account["order_id"])
    return lifecycle.start_price_lock(conn, account["id"], purchase, START, START)


def test_m08_locked_payment_across_boundary_goes_manual(conn, active):
    emulator, client, account = active
    lock = _active_lock(conn, account)
    assert lock["price_lock_status"] == "ACTIVE"
    locked_quote = pricing.quote_locked(
        conn, account["normalized_address"], "month", START,
        locked_monthly_minor=lock["locked_monthly_minor"],
        locked_base_monthly_minor=lock["locked_base_monthly_minor"],
        locked_multiplier_bps=lock["locked_feature_multiplier_bps"],
        lock_pricing_version=lock["original_pricing_version"],
    )
    paid_at = parse_iso(lock["price_lock_expires_at"]) + timedelta(days=1)
    emulator.now = paid_at
    order_no = _renewal(conn, account, paid_at, locked_quote)
    lifecycle.enqueue_renewal(conn, order_no, paid_at)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r3", paid_at, DOMAIN) == 0
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,),
    ).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    # PAID fact preserved; no new subscription; no silent RELOCKED event.
    assert orders.get_order(conn, order_no)["payment_status"] == "PAID"
    assert conn.execute(
        "SELECT COUNT(*) c FROM subscriptions WHERE order_id=?", (order_no,),
    ).fetchone()["c"] == 0
    events = [row["event"] for row in conn.execute(
        "SELECT event FROM price_lock_history WHERE account_id=?", (account["id"],),
    )]
    assert "RELOCKED" not in events
    assert lifecycle.get_price_lock(conn, account["id"])["price_lock_expires_at"] \
        == lock["price_lock_expires_at"]


# ------------------------------------------------------- M-01 / M-09

def _credentials_by_type(raw):
    by_type = {}
    for key, cred in raw["credentials"].items():
        by_type.setdefault(cred["@type"], []).append((key, cred))
    return by_type


def test_m09_independent_credential_expiry_survives_freeze_and_restore(conn, active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    raw = emulator.raw_account(pid)
    by_type = _credentials_by_type(raw)
    password_key, password = by_type["Password"][0]
    # Independent expiry decisions made before any lifecycle freeze:
    # the main credential has its own future expiry (after the freeze
    # window), an app password is already expired, an API key has its
    # own later expiry.
    password["expiresAt"] = utc_iso(START + timedelta(days=90))
    raw["credentials"]["app1"] = {
        "@type": "AppPassword", "secret": "app",
        "expiresAt": utc_iso(START - timedelta(days=1)),
    }
    raw["credentials"]["key1"] = {
        "@type": "ApiKey", "secret": "key",
        "expiresAt": utc_iso(START + timedelta(days=120)),
    }
    now, counts = _advance(conn, active, 10)
    assert counts["suspended"] == 1
    frozen = _credentials_by_type(emulator.raw_account(pid))
    # Freeze touched ONLY the main credential. (Instants are compared
    # parsed: writers use both 'Z' and '+00:00' spellings.)
    assert parse_iso(frozen["Password"][0][1]["expiresAt"]) <= now
    assert parse_iso(frozen["AppPassword"][0][1]["expiresAt"]) == START - timedelta(days=1)
    assert parse_iso(frozen["ApiKey"][0][1]["expiresAt"]) == START + timedelta(days=120)
    assert client.classify_user_login(ADDRESS, PASSWORD) == "AUTH_FAILED"
    _apply(conn, active, now)
    restored = _credentials_by_type(emulator.raw_account(pid))
    # Restore put the main credential back to ITS OWN pre-freeze expiry
    # (not a blanket clear), and never rewrote the secondary expiries.
    assert parse_iso(restored["Password"][0][1]["expiresAt"]) == START + timedelta(days=90)
    assert parse_iso(restored["AppPassword"][0][1]["expiresAt"]) == START - timedelta(days=1)
    assert parse_iso(restored["ApiKey"][0][1]["expiresAt"]) == START + timedelta(days=120)
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"


def test_m09_independent_restriction_added_during_freeze_blocks_restore(conn, active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now, counts = _advance(conn, active, 10)
    assert counts["suspended"] == 1
    raw = emulator.raw_account(pid)
    # A security admin independently disables an extra permission while
    # the account is frozen; lifecycle restore must not lift anything.
    raw["permissions"]["disabledPermissions"]["customAdminBlock"] = True
    order_no = _renewal(conn, account, now)
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r3", now, DOMAIN) == 0
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,),
    ).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    after = emulator.raw_account(pid)
    disabled = after["permissions"]["disabledPermissions"]
    assert disabled.get("customAdminBlock") is True
    assert lifecycle.SUSPENDED_PERMISSIONS <= disabled.keys()
    assert account_restrictions(after, now)["login_expired"]
