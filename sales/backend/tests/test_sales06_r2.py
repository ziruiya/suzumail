"""SALES-06 R2 closure checks using the SQLite and JMAP fixtures."""

import shutil
import sqlite3
from datetime import timedelta

import pytest

from sales_api import db, lifecycle, orders, payments, pricing, provisioning, recovery, remote_ops, storefront
from sales_api.mock_gateway import MockGateway
from sales_api.stalwart_client import StalwartMethodError, StalwartUnavailable, account_restrictions

from test_provisioning import DOMAIN, PASSWORD, QUOTA, make_paid_order
from test_sales06_lifecycle import ADDRESS, START, _advance, _apply, _case, _renewal, active


@pytest.mark.parametrize("permission_type", ["Merge", "Replace"])
def test_all_credentials_and_independent_permissions(conn, active, permission_type):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    raw = emulator.accounts[pid]
    independent = {
        "@type": permission_type, "enabledPermissions": {"authenticate": True},
        "disabledPermissions": {"jmapSieveScriptDestroy": True, "calendarAlarmsSend": True},
    }
    raw["permissions"] = independent.copy()
    raw["credentials"].update({
        "1": {"@type": "AppPassword", "secret": "test-app"},
        "2": {"@type": "AppPassword", "secret": "second-app"},
        "3": {"@type": "ApiKey", "secret": "test-key"},
    })
    now, _ = _advance(conn, active, 1)
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"
    assert all("expiresAt" not in cred for cred in raw["credentials"].values())
    assert not account_restrictions(raw, now)["any_secondary_expired"]
    now, _ = _advance(conn, active, 10)
    assert client.classify_user_login(ADDRESS, PASSWORD) == "AUTH_FAILED"
    # SALES-06 R3 / M-01+M-09: the freeze expires ONLY the main password
    # credential (the account-level freeze marker); secondary credentials
    # keep their own independent expiry state, never rewritten.
    passwords = [c for c in raw["credentials"].values() if c["@type"] == "Password"]
    secondaries = [c for c in raw["credentials"].values() if c["@type"] != "Password"]
    assert len(passwords) == 1 and db.parse_iso(passwords[0]["expiresAt"]) <= now
    assert all("expiresAt" not in cred for cred in secondaries)
    assert lifecycle.SUSPENDED_PERMISSIONS <= raw["permissions"]["disabledPermissions"].keys()
    assert account_restrictions(raw, now)["login_expired"]
    assert not account_restrictions(raw, now)["any_secondary_expired"]
    _apply(conn, active, now)
    assert all("expiresAt" not in cred for cred in raw["credentials"].values())
    # SALES-08 R2 (D-1): the account was promoted to L2 during the
    # advances, so the restored permissions additionally carry the
    # suzuTierL2 tier marker; the independent permissions themselves
    # are preserved verbatim.
    assert raw["permissions"] == {
        **independent,
        "enabledPermissions": {
            **independent["enabledPermissions"], "suzuTierL2": True},
    }
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"


def test_credential_count_is_checked_before_patch(active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    credentials = emulator.accounts[pid]["credentials"]
    credentials["1"] = {"@type": "Password", "secret": "duplicate"}
    with pytest.raises(StalwartMethodError):
        client.set_credentials_expiry(pid, START)
    assert all("expiresAt" not in cred for cred in credentials.values())


def test_0021_migrates_existing_owner_and_restores_principal_uniqueness(tmp_path, monkeypatch):
    original = db.MIGRATIONS_DIR
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for path in original.glob("*.sql"):
        if path.name < "0021":
            shutil.copyfile(path, legacy / path.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", legacy)
    conn = db.connect(tmp_path / "upgrade.db")
    db.migrate(conn)
    ts = db.utc_iso(START)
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
        "order_id, quota_bytes, status, created_at, updated_at, credential_generation, "
        "password_reset_state, password_reset_executor) "
        "VALUES ('owner', 'buyer', 'principal', 'customer', 'purchase', 20, 'DELETED', ?, ?, "
        "7, 'IDLE', 'executor')", (ts, ts),
    )
    conn.execute(
        "INSERT INTO tombstones (normalized_address, former_account_id, former_principal_id, "
        "ownership_epoch, deleted_at, reason_code, purged_at, purge_verified_at) "
        "VALUES ('buyer', 'owner', 'principal', 1, ?, 'EXPIRED_UNRENEWED', ?, ?)", (ts, ts, ts),
    )
    before = dict(conn.execute("SELECT * FROM mail_accounts").fetchone())
    monkeypatch.setattr(db, "MIGRATIONS_DIR", original)
    # R3: 0022 (deletion execution_state widening) applies in the same pass.
    # R5: 0024 (remote-op termination evidence registry) joins it.
    # SALES-07: 0025-0029 (telegram/risk/tier/abuse/remote-ops kind) join.
    # SALES-07 R3: 0031 (tombstone purge cols nullable / QUOTA_GRANT kind) joins.
    # SALES-07 R4: 0032 (preexisting restriction provenance ledger) joins.
    assert db.migrate(conn) == ["0021_sales06_r2", "0022_sales06_r3", "0023_sales06_r4",
                                "0024_sales06_r5", "0025_sales07_telegram",
                                "0026_sales07_risk", "0027_sales07_tier",
                                "0028_sales07_abuse", "0029_sales07_remote_ops_kind",
                                "0030_sales07_r2", "0031_sales07_r3",
                                "0032_sales07_r4", "0033_sales08_r2"]
    # 既有列逐字不变（0027 新增冷启动列不在 before 键集内，按键投影
    # 比较）；0027 的 tier_entered_at 回填＝created_at 单独断言。
    after = dict(conn.execute("SELECT * FROM mail_accounts").fetchone())
    assert {k: after[k] for k in before} == before
    assert after["tier_entered_at"] == after["created_at"]
    assert after["risk_status"] == "OK" and after["account_kind"] == "COMMERCIAL"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert lifecycle.list_deletion_manifest(conn)[0]["former_principal_id"] == "principal"
    insert = (
        "INSERT INTO mail_accounts (id, normalized_address, stalwart_principal_id, customer_id, "
        "order_id, quota_bytes, status, created_at, updated_at) "
        "VALUES ('new-owner', 'buyer', ?, 'customer', 'purchase', 20, 'ACTIVE', ?, ?)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("principal", ts, ts))
    conn.execute(insert, ("new-principal", ts, ts))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_remote_claim_expiry_and_epoch(conn, active):
    _, client, account = active
    aid = account["id"]
    kind, ref = "LIFECYCLE_ADVANCE", "probe"
    first = remote_ops.claim(conn, aid, kind, ref, "first", START, {})
    before_expiry = START + timedelta(seconds=299)
    assert remote_ops.claim(conn, aid, kind, ref, "second", before_expiry, {}) is None
    assert lifecycle.reconcile_remote_ops(conn, client, first, before_expiry) == "WAIT"
    expired = START + timedelta(seconds=300)
    assert lifecycle.reconcile_remote_ops(conn, client, first, expired) == "RETRY"
    second = remote_ops.claim(conn, aid, kind, ref, "second", expired, {})
    assert second["execution_epoch"] == first["execution_epoch"] + 1
    assert not remote_ops.owns(conn, first, expired)
    with pytest.raises(remote_ops.LostExecution):
        remote_ops.update(conn, first, "DONE", expired)


def test_renewal_timeout_after_remote_apply_reconciles_without_second_write(conn, active, monkeypatch):
    # SALES-06 R5 / M-03-R1-R1-R1: rewritten — the R2 ending (a
    # target-state readback auto-converging the op through reconcile's
    # READY return) is the bypass the R4 verdict ordered sealed: the
    # readback proves the remote state matches the plan, not that the
    # old executor has terminated. The op now parks in MANUAL with the
    # observation recorded, the job waits in MANUAL_REVIEW, and only
    # an operator resolution consuming a registered termination record
    # converges the business state — still without a second write.
    _, client, account = active
    now, _ = _advance(conn, active, 1)
    order = _renewal(conn, account, now)
    lifecycle.enqueue_renewal(conn, order, now)
    write = client.set_account_permissions
    calls = []

    def apply_and_timeout(pid, permissions):
        calls.append(pid)
        write(pid, permissions)
        raise StalwartUnavailable("response lost")

    monkeypatch.setattr(client, "set_account_permissions", apply_and_timeout)
    assert lifecycle.run_due_renewals(conn, client, "initial", now, DOMAIN) == 0
    op = remote_ops.pending(conn, account["id"])
    assert op["state"] == "UNKNOWN"
    assert lifecycle.run_due_renewals(conn, client, "second", now + timedelta(seconds=30), DOMAIN) == 0
    assert calls == [account["stalwart_principal_id"]]
    op = remote_ops.pending(conn, account["id"])
    assert op["state"] == "MANUAL"
    job = conn.execute("SELECT * FROM renewal_jobs WHERE order_id=?", (order,)).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    resolved_at = now + timedelta(seconds=60)
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="worker 'initial' confirmed exited; write observed applied",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=resolved_at,
    )
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED", "termination_record_id": record_id},
        now=resolved_at, domain=DOMAIN,
    )
    assert result["ok"] and result["state"] == "DONE"
    assert calls == [account["stalwart_principal_id"]]  # still no second write
    assert remote_ops.pending(conn, account["id"]) is None
    assert lifecycle._latest_subscription(conn, account["id"])["order_id"] == order
    job = conn.execute("SELECT * FROM renewal_jobs WHERE order_id=?", (order,)).fetchone()
    assert job["job_status"] == "SUCCEEDED"


def test_deletion_crash_after_remote_purge_is_settled_once(conn, active, monkeypatch):
    _, client, account = active
    now, case = _case(conn, active)
    assert not lifecycle.approve_deletion(conn, case["id"], "  ", now)
    assert lifecycle.approve_deletion(conn, case["id"], "operator", now)
    delete = client.delete_account

    def crash_after_purge(pid):
        assert not conn.in_transaction
        assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "CASE_IN_EXECUTION"
        delete(pid)
        raise RuntimeError("worker interrupted")

    monkeypatch.setattr(client, "delete_account", crash_after_purge)
    with pytest.raises(RuntimeError, match="worker interrupted"):
        lifecycle.execute_deletion(conn, client, case["id"], now)
    assert lifecycle.settle_deletion(conn, client, case["id"], now)["ok"]
    assert lifecycle.settle_deletion(conn, client, case["id"], now)["ok"]
    manifest, = lifecycle.list_deletion_manifest(conn)
    assert manifest["operator"] == "operator"
    assert manifest["former_principal_id"] == account["stalwart_principal_id"]
    assert lifecycle.list_deletion_cases(conn)[0]["execution_state"] == "CONFIRMED"


def test_unchanged_deletion_waits_for_lease_then_can_retry(conn, active, monkeypatch):
    # SALES-06 R3 / M-04-R1: rewritten — the R2 ending (lease expiry
    # reopens the case for re-execution) is exactly what the R2 verdict
    # rejected. A still-existing principal after lease expiry does NOT
    # prove the old delete request terminated, so the case stays in
    # protected UNKNOWN: no re-execution, no renewal binding. The only
    # automatic exit is a principal-gone readback confirming deletion.
    _, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "operator", now)
    delete = client.delete_account

    def unavailable(pid):
        raise StalwartUnavailable("request did not apply")

    monkeypatch.setattr(client, "delete_account", unavailable)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["blocked_reason"] == "StalwartUnavailable"
    assert lifecycle.settle_deletion(conn, client, case["id"], now)["blocked_reason"] == "CASE_IN_EXECUTION"
    later = now + timedelta(seconds=300)
    assert lifecycle.settle_deletion(conn, client, case["id"], later)["blocked_reason"] == "PURGE_NOT_APPLIED"
    settled = lifecycle.list_deletion_cases(conn)[0]
    assert settled["execution_state"] == "UNKNOWN"
    assert lifecycle.execute_deletion(conn, client, case["id"], later)["blocked_reason"] == "CASE_IN_EXECUTION"
    assert remote_ops.deletion_in_execution(conn, account["id"])
    monkeypatch.setattr(client, "delete_account", delete)
    client.delete_account(account["stalwart_principal_id"])
    assert lifecycle.settle_deletion(conn, client, case["id"], later)["ok"]
    assert lifecycle.list_deletion_cases(conn)[0]["execution_state"] == "CONFIRMED"
    assert client.get_account(account["stalwart_principal_id"]) is None


def test_current_discount_and_minimum_term(conn):
    pricing.seed_pricing(conn, "old")
    conn.execute("UPDATE term_discounts SET discount_bps=123 WHERE pricing_version='old'")
    name = "abc"
    conn.execute(
        "UPDATE pricing_tier_policies SET minimum_term_months=3 "
        "WHERE pricing_version=? AND tier_code='len3'", (pricing.CURRENT_PRICING_VERSION,),
    )
    minimum = pricing.compute_monthly(conn, name).minimum_term_months
    assert minimum > 1 and pricing.locked_minimum_term(conn, name) == minimum
    kwargs = dict(locked_monthly_minor=1000, locked_base_monthly_minor=1000,
                  locked_multiplier_bps=10000, lock_pricing_version="old")
    with pytest.raises(pricing.BelowMinimumTerm):
        pricing.quote_locked(conn, name, "month", START, **kwargs)
    current = pricing.quote(conn, name, "three_year", START)
    locked = pricing.quote_locked(conn, name, "three_year", START, **kwargs)
    assert locked.term_discount_bps == current.term_discount_bps != 123


def test_snapshot_unique_evidence_pending_and_expiry_relock(conn, active):
    _, _, account = active
    aid = account["id"]
    assert lifecycle.get_price_lock(conn, aid)["price_lock_status"] == "PENDING_VERIFICATION"
    quote = pricing.quote(conn, account["normalized_address"], "month", START)
    conn.execute("UPDATE orders SET amount_minor=?, term_code=? WHERE order_no=?",
                 (quote.quoted_amount_minor, quote.term_code, account["order_id"]))
    purchase = orders.get_order(conn, account["order_id"])
    lock = lifecycle.start_price_lock(conn, aid, purchase, START, START)
    assert lock["locked_monthly_minor"] == quote.monthly_minor
    pricing.quote(conn, account["normalized_address"], "month", START)
    assert lifecycle._lock_snapshot_for_order(conn, purchase) is None

    paid = lifecycle._add_months(START, lifecycle.LOCK_MONTHS)
    conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=?",
                 (db.utc_iso(paid + timedelta(days=1)), aid))
    conn.execute("UPDATE pricing_tiers SET base_monthly_minor=base_monthly_minor*2")
    current = pricing.quote(conn, account["normalized_address"], "month", paid)
    assert not lifecycle.lock_applies(conn, aid, lifecycle._latest_subscription(conn, aid), paid)
    _apply(conn, active, paid, quote=current)
    lock = lifecycle.get_price_lock(conn, aid)
    assert lock["locked_monthly_minor"] == current.monthly_minor != quote.monthly_minor
    assert db.parse_iso(lock["price_lock_expires_at"]) == lifecycle._add_months(paid, 36)
    assert [row["event"] for row in conn.execute(
        "SELECT event FROM price_lock_history WHERE account_id=? ORDER BY rowid", (aid,),
    )] == ["PENDING_VERIFICATION", "STARTED", "EXPIRED", "RELOCKED"]


def _unpaid_renewal(conn, account, now):
    number = orders.create_order(
        conn, customer_id=account["customer_id"], normalized_address=account["normalized_address"],
        plan_code="mail20", plan_version=1, duration_months=1, amount_minor=990, currency="CNY",
        quota_bytes=QUOTA, idempotency_key="old-tenant-renewal", now=now, order_type="RENEWAL",
        payment_deadline=now + timedelta(minutes=5), checkout_session_id="old-session",
    )
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?", (account["id"], number))
    return number


def test_payment_gate_and_late_paid_do_not_cross_resale(conn, active, monkeypatch):
    _, client, account = active
    now, case = _case(conn, active)
    original = account["id"]
    old_recovery_case = recovery.open_case(
        conn, account_id=original, contact_email="old@example.com", evidence_types=["invoice"],
        operator_id="operator", now=now,
    )
    order_no = _unpaid_renewal(conn, account, now)
    session = {"_id": "old-session"}
    config = payments.PaymentConfig(pid="2001", key="test-key", api_base="https://pay.invalid/")
    gateway = MockGateway(config)
    payer = payments.CilipayClient(config, transport=gateway.transport)
    attempt = storefront.start_payment_attempt(conn, session, order_no, "alipay", "127.0.0.1", payer, now)
    params = gateway.build_success_notify(attempt["out_trade_no"])
    assert params is not None
    # A previously resolved attempt can receive a delayed success event.
    conn.execute("UPDATE payment_attempts SET attempt_status='FAILED' WHERE id=?", (attempt["attempt_id"],))

    assert lifecycle.approve_deletion(conn, case["id"], "operator", now)
    delete = client.delete_account

    def check_payment_gate(pid):
        with pytest.raises(storefront.StorefrontError) as blocked:
            storefront.start_payment_attempt(conn, session, order_no, "alipay", "127.0.0.1", payer, now)
        assert blocked.value.code == storefront.ERR_STATE
        delete(pid)

    monkeypatch.setattr(client, "delete_account", check_payment_gate)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["ok"]
    conn.execute("UPDATE orders SET idempotency_key='former-purchase' WHERE order_no=?", (account["order_id"],))
    resale = make_paid_order(conn, now=now)
    assert provisioning.run_job(conn, client, resale["job_id"], "resale", now, DOMAIN) == "SUCCEEDED"
    new = conn.execute("SELECT * FROM mail_accounts WHERE order_id=?", (resale["order_no"],)).fetchone()
    assert new["id"] != original and new["stalwart_principal_id"] != account["stalwart_principal_id"]
    assert new["ownership_epoch"] == account["ownership_epoch"] + 1
    assert new["recovery_identity_id"] != account["recovery_identity_id"]
    assert recovery.get_case(conn, old_recovery_case)["account_id"] == original
    assert orders.get_order(conn, order_no)["account_id"] == original
    with pytest.raises(storefront.StorefrontError) as blocked:
        storefront.start_payment_attempt(conn, session, order_no, "alipay", "127.0.0.1", payer, now)
    assert blocked.value.code == storefront.ERR_NOT_FOUND
    assert payments.handle_notify(conn, config, params, now + timedelta(minutes=6))[0] == "success"
    old_order = orders.get_order(conn, order_no)
    assert old_order["payment_status"] == "PAID"
    assert old_order["order_status"] == "LATE_PAYMENT_REVIEW"
    assert old_order["fulfillment_status"] == "MANUAL_REVIEW"
    assert not conn.execute("SELECT 1 FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchone()
    assert lifecycle._latest_subscription(conn, new["id"])["order_id"] == resale["order_no"]


def test_partial_freeze_goes_manual_without_replaying(conn, active, monkeypatch):
    emulator, client, account = active
    _advance(conn, active, 1)
    calls = []

    def unavailable(pid, permissions):
        calls.append(pid)
        raise StalwartUnavailable("permissions write failed after credential expiry")

    monkeypatch.setattr(client, "set_account_permissions", unavailable)
    now, counts = _advance(conn, active, 10)
    assert counts["failed"] == 1
    assert lifecycle.run_lifecycle(conn, client, now + timedelta(seconds=299), DOMAIN)["suspended"] == 0
    assert lifecycle.run_lifecycle(conn, client, now + timedelta(seconds=300), DOMAIN)["suspended"] == 0
    assert calls == [account["stalwart_principal_id"]]
    assert account_restrictions(emulator.raw_account(calls[0]), now)["login_expired"]
    assert conn.execute("SELECT 1 FROM account_remote_ops WHERE state='MANUAL'").fetchone()
    assert conn.execute("SELECT 1 FROM audit_events WHERE event_type='REMOTE_OP_MANUAL'").fetchone()
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "GRACE"
