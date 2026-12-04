"""SALES-06 R4 closure checks for the R3 residuals' remaining conditions.

M-03-R1: MANUAL in the database unique index + the evidence-bound,
executor/generation-bound MANUAL release gate.
M-04-R1: controlled evidence release for unresolved deletion cases.
M-06-R1: non-locked tenant renewal separated from the public
inventory-visibility policy (pricing + storefront paths).
M-08-R1: order payment deadline inherits the quote's validity; the
fulfillment deal boundary is bound to the original quote.
M-09-R1: GRACE restore never writes credential expiries (independent
main-credential expiry and overlapping restrictions survive).
(M-01 / M-05-R1 are live-evidence items, covered by the R4 live runs
whose raw artifacts are committed under sales/evidence/sales06-r4/.)
"""

import shutil
import sqlite3
from datetime import timedelta

import pytest

from sales_api import db, lifecycle, orders, pricing, remote_ops, storefront
from sales_api.db import parse_iso, utc_iso

from test_provisioning import DOMAIN, PASSWORD, QUOTA
from test_sales06_lifecycle import ADDRESS, START, _advance, _apply, _case, _renewal, active
from test_sales06_rework_r3 import _active_lock, _restriction_op


# ---------------------------------------------------------------- M-03

def test_0023_unique_index_covers_manual(tmp_path, monkeypatch):
    original = db.MIGRATIONS_DIR
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for path in original.glob("*.sql"):
        if path.name < "0023":
            shutil.copyfile(path, legacy / path.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", legacy)
    conn = db.connect(tmp_path / "upgrade.db")
    db.migrate(conn)
    sql_before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='idx_account_remote_ops_pending'"
    ).fetchone()["sql"]
    assert "MANUAL" not in sql_before
    monkeypatch.setattr(db, "MIGRATIONS_DIR", original)
    assert db.migrate(conn) == ["0023_sales06_r4", "0024_sales06_r5",
                                "0025_sales07_telegram", "0026_sales07_risk",
                                "0027_sales07_tier", "0028_sales07_abuse",
                                "0029_sales07_remote_ops_kind", "0030_sales07_r2",
                                "0031_sales07_r3", "0032_sales07_r4", "0033_sales08_r2"]
    sql_after = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='idx_account_remote_ops_pending'"
    ).fetchone()["sql"]
    assert "MANUAL" in sql_after
    conn.close()


def test_m03_manual_blocks_at_database_level(conn, active):
    _, client, account = active
    op = _restriction_op(conn, client, account)
    remote_ops.update(conn, op, "MANUAL", START)
    # The Python-side claim() already refuses; the database itself
    # must also refuse a second pending row for the account.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO account_remote_ops VALUES "
            "('rogue', ?, 'RENEWAL_APPLY', 'order-x', 'worker-b', 9, 'INTENT', "
            "'2099-01-01T00:00:00+00:00', '{}', ?, ?)",
            (account["id"], utc_iso(START), utc_iso(START)),
        )
    assert remote_ops.pending(conn, account["id"])["state"] == "MANUAL"


def _manual_op(conn, client, account):
    op = _restriction_op(conn, client, account)
    remote_ops.update(conn, op, "MANUAL", START)
    return remote_ops.get_op(conn, op["id"])


_EVIDENCE = {
    "terminal_state": "NOT_APPLIED",
    "source": "x:Account/get readback via recovery admin",
    "observed_at": "2027-01-31T03:05:00+00:00",
    "readback": "permissions unchanged vs plan.permissions_before",
}


def _termination_record(conn, op, now=START):
    return remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="executor process confirmed exited; outcome verified by operator",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=now,
    )


def test_m03_resolve_manual_hard_gate(conn, active):
    # R5 / M-03-R1-R1-R1: rewritten — the R4 gate accepted self-filled
    # readback text as termination evidence, which the R4 verdict
    # rejected. Resolution now runs through lifecycle.resolve_remote_op
    # (UNKNOWN/MANUAL unified) and the only admissible evidence is a
    # registered termination record, consumed on use.
    _, client, account = active
    op = _manual_op(conn, client, account)
    base = dict(operator="ops-lead", executor=op["executor"],
                execution_epoch=op["execution_epoch"], now=START)
    # Self-filled evidence (the R4 shape) names no registered record.
    assert lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "evidence": dict(_EVIDENCE)}) \
        == {"ok": False, "blocked_reason": "TERMINATION_RECORD_NOT_FOUND"}
    record_id = _termination_record(conn, op)
    good = {"terminal_state": "NOT_APPLIED", "termination_record_id": record_id}
    # Wrong executor / wrong generation / bad terminal state / blank
    # operator: the op must stay MANUAL and keep blocking, every time.
    assert lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "executor": "someone-else", "evidence": good}) \
        == {"ok": False, "blocked_reason": "EXECUTOR_MISMATCH"}
    assert lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "execution_epoch": op["execution_epoch"] + 1, "evidence": good}) \
        == {"ok": False, "blocked_reason": "EPOCH_MISMATCH"}
    assert lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "evidence": {**good, "terminal_state": "MAYBE"}}) \
        == {"ok": False, "blocked_reason": "EVIDENCE_TERMINAL_STATE_INVALID"}
    assert lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "operator": " ", "evidence": good}) \
        == {"ok": False, "blocked_reason": "OPERATOR_MISSING"}
    assert remote_ops.get_op(conn, op["id"])["state"] == "MANUAL"
    assert remote_ops.claim(conn, account["id"], "RENEWAL_APPLY", "o1", "w", START, {}) is None
    rejected = conn.execute(
        "SELECT COUNT(*) c FROM audit_events "
        "WHERE event_type='REMOTE_OP_RESOLUTION_REJECTED'"
    ).fetchone()["c"]
    assert rejected == 5
    # The failed attempts did not consume the record: the correctly
    # bound resolution still succeeds — NOT_APPLIED converges to
    # FAILED and releases the mutual exclusion for a fresh generation.
    result = lifecycle.resolve_remote_op(conn, client, op["id"], **{**base, "evidence": good})
    assert result["ok"] and result["state"] == "FAILED"
    assert remote_ops.pending(conn, account["id"]) is None
    assert remote_ops.claim(conn, account["id"], "RENEWAL_APPLY", "o1", "w", START, {}) is not None
    resolved = conn.execute(
        "SELECT detail_json FROM audit_events WHERE event_type='REMOTE_OP_RESOLVED'"
    ).fetchone()
    assert resolved is not None
    # The consumed record can never release a second operation.
    op2 = remote_ops.pending(conn, account["id"])
    remote_ops.update(conn, op2, "MANUAL", START)
    assert lifecycle.resolve_remote_op(
        conn, client, op2["id"], operator="ops-lead", executor=op2["executor"],
        execution_epoch=op2["execution_epoch"], evidence=good, now=START,
    ) == {"ok": False, "blocked_reason": "TERMINATION_RECORD_MISMATCH"}


def test_m03_applied_without_business_context_is_refused(conn, active):
    # R5: an APPLIED resolution must converge the business state, not
    # merely close the op record (the R4 behaviour the verdict
    # rejected). The synthetic op's ref names no real subscription,
    # so the resolution is refused BEFORE the record is consumed —
    # the proof survives for a corrected attempt.
    _, client, account = active
    op = _manual_op(conn, client, account)
    record_id = _termination_record(conn, op)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED", "termination_record_id": record_id},
        now=START,
    )
    assert result == {"ok": False, "blocked_reason": "STATE_CHANGED"}
    assert remote_ops.get_op(conn, op["id"])["state"] == "MANUAL"
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is None


# ---------------------------------------------------------------- M-04

def _manual_case(conn, active):
    """Drive a deletion case into MANUAL via a principal mismatch."""
    emulator, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "ops-lead", now)
    pid = account["stalwart_principal_id"]
    emulator.raw_account(pid)["emailAddress"] = "tampered@nopei.com"
    result = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert result["blocked_reason"] == "PRINCIPAL_MISMATCH"
    case = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case["id"],)).fetchone()
    assert case["execution_state"] == "MANUAL"
    return now, case


def test_m04_release_gate_and_reexecution(conn, active):
    # R5 / M-04-R1-R1-R1: the PRESENT release now reuses the M-03
    # termination-evidence hard gate — a registered record bound to
    # the delete operation, consumed on release. A self-filled
    # "delete_terminated" flag is not evidence, and the generic op
    # resolver refuses DELETION_EXECUTE ops outright (no bypass
    # around the case-bound entry).
    emulator, client, account = active
    now, case = _manual_case(conn, active)
    pid = account["stalwart_principal_id"]
    op = remote_ops.pending(conn, account["id"])
    assert op["op_kind"] == "DELETION_EXECUTE"
    base = dict(operator="ops-lead", executor=case["executor"],
                execution_epoch=case["execution_epoch"], now=now)
    # Wrong generation: nothing lifts.
    assert lifecycle.resolve_deletion_case(
        conn, client, case["id"],
        **{**base, "execution_epoch": case["execution_epoch"] + 1,
           "evidence": {"principal_state": "PRESENT", "termination_record_id": "x"}},
    ) == {"ok": False, "blocked_reason": "EPOCH_MISMATCH"}
    assert remote_ops.deletion_in_execution(conn, account["id"])
    # Without a registered termination record the PRESENT path stays shut.
    assert lifecycle.resolve_deletion_case(
        conn, client, case["id"],
        **{**base, "evidence": {"principal_state": "PRESENT", "delete_terminated": True,
                                "source": "readback", "observed_at": utc_iso(now)}},
    ) == {"ok": False, "blocked_reason": "TERMINATION_EVIDENCE_MISSING"}
    assert remote_ops.deletion_in_execution(conn, account["id"])
    # The generic resolver cannot touch a deletion op at all.
    assert lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED", "termination_record_id": "x"},
        now=now,
    ) == {"ok": False, "blocked_reason": "DELETION_OP_REQUIRES_CASE_RESOLUTION"}
    # Register the termination proof against the delete operation.
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="delete executor confirmed exited; no purge in flight",
        recorded_by="ops-lead", expected_executor=case["executor"],
        expected_epoch=case["execution_epoch"], now=now,
    )
    evidence = {"principal_state": "PRESENT", "termination_record_id": record_id}
    # Evidence disagrees with the live readback (address still
    # tampered): refused, protection intact, record NOT consumed.
    assert lifecycle.resolve_deletion_case(conn, client, case["id"], **{**base, "evidence": evidence}) \
        == {"ok": False, "blocked_reason": "EVIDENCE_MISMATCH"}
    assert remote_ops.deletion_in_execution(conn, account["id"])
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is None
    # Repair the principal identity; the bound release now succeeds
    # and consumes the record.
    emulator.raw_account(pid)["emailAddress"] = ADDRESS
    result = lifecycle.resolve_deletion_case(conn, client, case["id"], **{**base, "evidence": evidence})
    assert result == {"ok": True, "resolution": "RELEASED"}
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is not None
    settled = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case["id"],)).fetchone()
    assert settled["status"] == "APPROVED"
    assert settled["execution_state"] == "NONE"
    assert not remote_ops.deletion_in_execution(conn, account["id"])
    # And the case can be executed again under a new generation.
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["ok"]
    assert pid not in emulator.accounts


def test_m04_absent_evidence_confirms_deletion(conn, active):
    emulator, client, account = active
    now, case = _case(conn, active)
    assert lifecycle.approve_deletion(conn, case["id"], "ops-lead", now)
    pid = account["stalwart_principal_id"]
    # The delete write's outcome is lost (server unavailable at
    # readback): the case lands in UNKNOWN and keeps its protection.
    emulator.down = True
    result = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert result["blocked_reason"] == "StalwartUnavailable"
    case = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case["id"],)).fetchone()
    assert case["execution_state"] == "UNKNOWN"
    emulator.down = False
    evidence = {
        "principal_state": "ABSENT",
        "source": "x:Account/get readback via recovery admin",
        "observed_at": utc_iso(now),
    }
    base = dict(operator="ops-lead", executor=case["executor"],
                execution_epoch=case["execution_epoch"], evidence=evidence, now=now)
    # Principal still there: ABSENT evidence is contradicted live.
    assert lifecycle.resolve_deletion_case(conn, client, case["id"], **base) \
        == {"ok": False, "blocked_reason": "EVIDENCE_MISMATCH"}
    # The delete did in fact land late; now the evidence agrees.
    del emulator.accounts[pid]
    result = lifecycle.resolve_deletion_case(conn, client, case["id"], **base)
    assert result["ok"] and result["resolution"] == "CONFIRMED_DELETED"
    settled = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case["id"],)).fetchone()
    assert settled["status"] == "EXECUTED"
    assert settled["execution_state"] == "CONFIRMED"
    assert conn.execute(
        "SELECT 1 FROM tombstones WHERE former_principal_id=?", (pid,),
    ).fetchone()


# ---------------------------------------------------------------- M-06

def _reserved_name(conn, name="abc"):
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, pricing_version, updated_at) "
        "VALUES (?, 'RESERVED', NULL, 3, ?, ?)",
        (name, pricing.CURRENT_PRICING_VERSION, utc_iso(START)),
    )


def test_m06_nonlocked_tenant_renewal_ignores_public_policy(conn):
    _reserved_name(conn)
    # Public paths still refuse (policy unchanged for sales).
    with pytest.raises(pricing.NotQuotable):
        pricing.quote(conn, "abc", "three_year", START)
    with pytest.raises(pricing.NotQuotable):
        pricing.compute_monthly(conn, "abc")
    # Tenant renewal paths price the sitting tenant normally...
    quote = pricing.quote(conn, "abc", "three_year", START, tenant_renewal=True)
    assert quote.term_months == 36 and quote.monthly_minor > 0
    monthly = pricing.compute_monthly(conn, "abc", tenant_renewal=True)
    assert monthly.monthly_minor == quote.monthly_minor
    # ...while the per-address minimum term (a term condition, not a
    # visibility policy) still binds the tenant.
    with pytest.raises(pricing.BelowMinimumTerm):
        pricing.quote(conn, "abc", "month", START, tenant_renewal=True)


def test_m06_storefront_renewal_works_for_reserved_address(conn, active):
    _, _, account = active
    _reserved_name(conn, account["normalized_address"])
    # Force the NON-locked renewal path (the fixture's provisioning
    # lock must not mask the public-policy separation under test).
    conn.execute("DELETE FROM price_locks WHERE account_id=?", (account["id"],))
    session = {
        "_id": storefront.new_session(conn, START),
        "renewal_account_id": account["id"],
        "renewal_grant_expires_at": utc_iso(START + timedelta(minutes=30)),
    }
    info = storefront.renewal_info(conn, session, START)
    assert info["price_lock_status"] == "none"
    assert info["monthly_minor"] > 0
    view = storefront.create_renewal_order(
        conn, session, term_code="quarter", idempotency_key="r4-m06", now=START,
    )
    order = orders.get_order(conn, view["order_no"])
    assert order["order_type"] == "RENEWAL"
    kind = conn.execute(
        "SELECT feature_kind FROM pricing_quotes WHERE quote_id=?", (order["quote_id"],),
    ).fetchone()["feature_kind"]
    assert kind != "locked"


# ---------------------------------------------------------------- M-08

def test_m08_renewal_order_deadline_inherits_capped_quote_validity(conn, active):
    _, _, account = active
    lock = _active_lock(conn, account)
    assert lock["price_lock_status"] == "ACTIVE"
    # Lock expires in five minutes: the locked quote's validity is
    # capped there, and the order's payment deadline must inherit
    # the cap instead of the full 900s checkout window.
    conn.execute(
        "UPDATE price_locks SET price_lock_expires_at=? WHERE account_id=?",
        (utc_iso(START + timedelta(minutes=5)), account["id"]),
    )
    session = {
        "_id": storefront.new_session(conn, START),
        "renewal_account_id": account["id"],
        "renewal_grant_expires_at": utc_iso(START + timedelta(minutes=30)),
    }
    view = storefront.create_renewal_order(
        conn, session, term_code="month", idempotency_key="r4-m08", now=START,
    )
    order = orders.get_order(conn, view["order_no"])
    quote = conn.execute(
        "SELECT * FROM pricing_quotes WHERE quote_id=?", (order["quote_id"],),
    ).fetchone()
    assert parse_iso(quote["quote_expires_at"]) == START + timedelta(minutes=5)
    assert parse_iso(order["payment_deadline"]) == START + timedelta(minutes=5)


def test_m08_payment_after_quote_expiry_goes_manual(conn, active):
    _, client, account = active
    quote = pricing.quote(conn, account["normalized_address"], "month", START)
    paid_at = START + timedelta(minutes=20)  # quote TTL is 15 minutes
    order_no = _renewal(conn, account, paid_at, quote, key="r4-m08-crossed")
    lifecycle.enqueue_renewal(conn, order_no, paid_at)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r4", paid_at, DOMAIN) == 0
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,),
    ).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    assert job["last_error_code"] == "QUOTE_VALIDITY_CROSSED"
    assert orders.get_order(conn, order_no)["payment_status"] == "PAID"
    assert conn.execute(
        "SELECT COUNT(*) c FROM subscriptions WHERE order_id=?", (order_no,),
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type='RENEWAL_QUOTE_BOUNDARY_MANUAL'"
    ).fetchone()


def test_m08_payment_within_quote_validity_applies(conn, active):
    _, client, account = active
    quote = pricing.quote(conn, account["normalized_address"], "month", START)
    paid_at = START + timedelta(minutes=10)
    order_no = _renewal(conn, account, paid_at, quote, key="r4-m08-intime")
    lifecycle.enqueue_renewal(conn, order_no, paid_at)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r4", paid_at, DOMAIN) == 1
    assert lifecycle._latest_subscription(conn, account["id"])["order_id"] == order_no


# ---------------------------------------------------------------- M-09

def _spy_expiry_writes(client):
    calls = []
    original = client.set_credentials_expiry_map

    def spy(pid, mapping):
        calls.append((pid, dict(mapping)))
        return original(pid, mapping)

    client.set_credentials_expiry_map = spy
    return calls


def test_m09_grace_restore_never_touches_credential_expiry(conn, active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    raw = emulator.raw_account(pid)
    # An independent expiry decision on the MAIN credential, made
    # outside the lifecycle: it must survive a GRACE restore verbatim.
    raw["credentials"]["0"]["expiresAt"] = utc_iso(START + timedelta(days=400))
    calls = _spy_expiry_writes(client)
    now, counts = _advance(conn, active, 1)
    assert counts["grace"] == 1
    assert calls == []  # GRACE applies permissions only
    sub = _apply(conn, active, now)
    assert sub["lifecycle_status"] == "ACTIVE"
    # The renewal restore issued no credential-expiry write at all,
    # and the independent expiry is exactly where it was.
    assert calls == []
    after = emulator.raw_account(pid)
    assert parse_iso(after["credentials"]["0"]["expiresAt"]) == START + timedelta(days=400)
    perms = after.get("permissions") or {}
    assert not (perms.get("disabledPermissions") or {})
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"


def test_m09_overlapping_restriction_during_grace_blocks_restore(conn, active):
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now, counts = _advance(conn, active, 1)
    assert counts["grace"] == 1
    # A security admin independently disables another permission
    # during GRACE; the lifecycle restore must not lift it (nor its
    # own emailSend block) — divergence routes the renewal to MANUAL.
    raw = emulator.raw_account(pid)
    raw["permissions"]["disabledPermissions"]["customAdminBlock"] = True
    order_no = _renewal(conn, account, now, key="r4-m09-overlap")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r4", now, DOMAIN) == 0
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,),
    ).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    disabled = emulator.raw_account(pid)["permissions"]["disabledPermissions"]
    assert disabled.get("customAdminBlock") is True
    assert disabled.get("emailSend") is True
