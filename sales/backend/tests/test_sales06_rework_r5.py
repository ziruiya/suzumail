"""SALES-06 R5 closure checks for the R4 verdict's frozen residuals.

M-03-R1-R1-R1: the reconcile READY bypass is sealed (a target-state
readback parks the op in MANUAL with the observation recorded, it
never auto-converges); UNKNOWN and MANUAL share one resolution —
lifecycle.resolve_remote_op — gated by registered termination
records (migration 0024); APPLIED converges the business state.
M-09-R1-R1-R1: overlapping-restriction preservation BY SOURCE — the
R3 counterexample verbatim (lifecycle and administrator disable the
same permission, remote set unchanged) — plus state-fingerprint
divergence (freeze marker / credential identity) routing to MANUAL.
UI: renewal_info exposes deletion_blocked / deletion_execution_state
and the SUSPENDED restore-start timestamp.
(M-01 is a live-evidence item, covered by the R5 live run committed
under sales/evidence/sales06-r5/; the M-04 record gate is covered in
test_sales06_rework_r4.py.)
"""

import json
import shutil
from datetime import timedelta

import pytest

from sales_api import db, lifecycle, remote_ops, storefront
from sales_api.db import utc_iso

from test_provisioning import DOMAIN, PASSWORD
from test_sales06_lifecycle import ADDRESS, START, _advance, _renewal, active
from test_sales06_rework_r3 import _restriction_op


# ---------------------------------------------------------------- 0024

def test_0024_creates_termination_record_registry(tmp_path, monkeypatch):
    original = db.MIGRATIONS_DIR
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for path in original.glob("*.sql"):
        if path.name < "0024":
            shutil.copyfile(path, legacy / path.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", legacy)
    conn = db.connect(tmp_path / "upgrade.db")
    db.migrate(conn)
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='remote_op_termination_records'"
    ).fetchone() is None
    monkeypatch.setattr(db, "MIGRATIONS_DIR", original)
    assert db.migrate(conn) == ["0024_sales06_r5", "0025_sales07_telegram",
                                "0026_sales07_risk", "0027_sales07_tier",
                                "0028_sales07_abuse", "0029_sales07_remote_ops_kind", "0030_sales07_r2", "0031_sales07_r3",
                                "0032_sales07_r4", "0033_sales08_r2"]
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='remote_op_termination_records'"
    ).fetchone()
    conn.close()


# ---------------------------------------------------------------- M-03

def test_record_op_termination_registration_gates(conn, active):
    _, client, account = active
    op = _restriction_op(conn, client, account)
    base = dict(kind="TERMINATED", detail="worker confirmed exited",
                recorded_by="ops-lead", expected_executor=op["executor"],
                expected_epoch=op["execution_epoch"], now=START)
    # The op is still RUNNING (executor not yet unresolved): no record.
    with pytest.raises(ValueError):
        remote_ops.record_op_termination(conn, op["id"], **base)
    remote_ops.update(conn, op, "UNKNOWN", START)
    with pytest.raises(ValueError):
        remote_ops.record_op_termination(conn, op["id"], **{**base, "kind": "GONE"})
    with pytest.raises(ValueError):
        remote_ops.record_op_termination(conn, op["id"], **{**base, "detail": " "})
    with pytest.raises(ValueError):
        remote_ops.record_op_termination(
            conn, op["id"], **{**base, "expected_executor": "someone-else"})
    with pytest.raises(ValueError):
        remote_ops.record_op_termination(
            conn, op["id"], **{**base, "expected_epoch": op["execution_epoch"] + 1})
    record_id = remote_ops.record_op_termination(conn, op["id"], **base)
    record = remote_ops.find_op_termination_record(conn, record_id)
    assert record["op_id"] == op["id"] and record["consumed_at"] is None
    assert record["executor"] == op["executor"]


def test_reconcile_target_reached_parks_manual_never_ready(conn, active):
    _, client, account = active
    op = _restriction_op(conn, client, account, reached=True)
    expired = START + timedelta(seconds=remote_ops.LEASE_SECONDS + 1)
    # The plan's target state IS remotely reached — under the sealed
    # bypass this is only an observation: the op parks in MANUAL and
    # keeps blocking; it does not converge.
    assert lifecycle.reconcile_remote_ops(conn, client, op, expired) == "MANUAL"
    current = remote_ops.pending(conn, account["id"])
    assert current["state"] == "MANUAL"
    detail = json.loads(current["detail_json"])
    assert detail["plan"]["target_observed_at"]
    observed = conn.execute(
        "SELECT COUNT(*) c FROM audit_events WHERE event_type='REMOTE_OP_TARGET_OBSERVED'"
    ).fetchone()["c"]
    assert observed == 1
    # Reconciling again is idempotent (no duplicate observation).
    assert lifecycle.reconcile_remote_ops(conn, client, current, expired) == "MANUAL"
    observed = conn.execute(
        "SELECT COUNT(*) c FROM audit_events WHERE event_type='REMOTE_OP_TARGET_OBSERVED'"
    ).fetchone()["c"]
    assert observed == 1
    assert remote_ops.claim(
        conn, account["id"], "RENEWAL_APPLY", "order-1", "worker-b", expired, {},
    ) is None


def test_resolve_unknown_state_uses_the_same_gate(conn, active):
    # UNKNOWN (not only MANUAL) resolves through the unified gate.
    _, client, account = active
    op = _restriction_op(conn, client, account)
    remote_ops.update(conn, op, "UNKNOWN", START)
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="ISOLATED",
        detail="executor isolated from the account pending review",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=START,
    )
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result["ok"] and result["state"] == "FAILED"
    assert remote_ops.pending(conn, account["id"]) is None
    # A resolved op is no longer unresolved: the gate refuses it.
    assert lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=START,
    ) == {"ok": False, "blocked_reason": "OP_NOT_UNRESOLVED"}


def test_resolve_applied_lifecycle_advance_converges_business_state(conn, active):
    _, client, account = active
    sub = lifecycle._latest_subscription(conn, account["id"])
    assert sub["lifecycle_status"] == "ACTIVE"
    # A real GRACE advance whose remote write landed but whose worker
    # vanished before finishing: the op is left RUNNING, then UNKNOWN.
    op, outcome = lifecycle._claim_restriction_op(
        conn, client, account, sub, "LIFECYCLE_ADVANCE", f"{sub['id']}:GRACE",
        "worker-a", START, ADDRESS, "GRACE",
    )
    assert outcome == "READY"
    remote_ops.update(conn, op, "UNKNOWN", START)
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="worker-a confirmed exited after the write landed",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=START,
    )
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result["ok"] and result["state"] == "DONE"
    # Business convergence, not just an op closure: the subscription
    # advanced, the account status followed, the restriction ledger
    # recorded the lifecycle-owned restriction, and the tenant was
    # notified — exactly what _advance would have produced.
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "GRACE"
    assert conn.execute(
        "SELECT status FROM mail_accounts WHERE id=?", (account["id"],),
    ).fetchone()["status"] == "GRACE"
    record = lifecycle._restriction_record(conn, account["id"])
    assert record["owned"] == ["emailSend"]
    assert conn.execute(
        "SELECT 1 FROM notification_outbox WHERE kind='LIFECYCLE_NOTICE'"
    ).fetchone()


def test_resolve_not_applied_requeues_manual_review_job(conn, active):
    _, client, account = active
    now, _ = _advance(conn, active, 1)
    order_no = _renewal(conn, account, now, key="r5-not-applied")
    lifecycle.enqueue_renewal(conn, order_no, now)
    conn.execute(
        "UPDATE renewal_jobs SET job_status='MANUAL_REVIEW' WHERE order_id=?",
        (order_no,),
    )
    account_row = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account["id"],)).fetchone()
    detail = {"pid": account["stalwart_principal_id"], "address": ADDRESS,
              "target": "ACTIVE"}
    op = remote_ops.claim(conn, account["id"], "RENEWAL_APPLY", order_no,
                          "worker-a", now, detail)
    remote_ops.update(conn, op, "MANUAL", now)
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="worker-a confirmed exited; write never landed",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=now,
    )
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=now,
    )
    assert result["ok"] and result["state"] == "FAILED"
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchone()
    assert job["job_status"] == "PENDING"  # re-driven by the worker


# ---------------------------------------------------------------- M-09

def _suspended(conn, active):
    _advance(conn, active, 1)
    now, counts = _advance(conn, active, 10)
    assert counts["suspended"] == 1
    return now


def test_m09_same_permission_overlap_preserved_by_source(conn, active):
    # The R3 counterexample, verbatim: the lifecycle disables
    # emailSend (SUSPENDED); an administrator independently decides
    # emailSend stays disabled; the remote disabled set does NOT
    # change at all. The restore must still preserve emailSend —
    # because its source is now (also) the administrator's hold —
    # while lifting the lifecycle-only restrictions.
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now = _suspended(conn, active)
    before = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])
    assert before.get("emailSend") is True and before.get("emailReceive") is True
    record = lifecycle._restriction_record(conn, account["id"])
    assert "emailSend" in record["owned"] and record.get("state_fingerprint")

    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=now)
    # Registering the hold changed nothing remotely (the whole point
    # of the counterexample: no observable set change).
    after_hold = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])
    assert after_hold == before

    order_no = _renewal(conn, account, now, key="r5-m09-hold")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r5", now, DOMAIN) == 1
    disabled = emulator.raw_account(pid)["permissions"]["disabledPermissions"]
    assert disabled.get("emailSend") is True       # administrator's hold survives
    assert "emailReceive" not in disabled          # lifecycle-only restriction lifted
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"
    # Provenance survives the restore: the record now holds ONLY the
    # administrator's hold; the lifecycle owns nothing.
    record = lifecycle._restriction_record(conn, account["id"])
    assert record["admin_holds"] == ["emailSend"] and record["owned"] == []


def test_m09_released_hold_restores_normally(conn, active):
    # The discriminating case for a release: hold registered AND
    # released again before the restore — the permission is then
    # purely lifecycle-owned and the restore lifts it as usual.
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now = _suspended(conn, active)
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=now)
    assert lifecycle.release_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=now)
    order_no = _renewal(conn, account, now, key="r5-m09-released")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r5", now, DOMAIN) == 1
    disabled = emulator.raw_account(pid)["permissions"].get("disabledPermissions") or {}
    assert "emailSend" not in disabled and "emailReceive" not in disabled
    # No holds stand: the restriction record is gone entirely.
    assert conn.execute(
        "SELECT 1 FROM account_lifecycle_restrictions WHERE account_id=?",
        (account["id"],),
    ).fetchone() is None


def test_m09_credential_identity_change_routes_to_manual(conn, active):
    # An independent change to the credential identity (here: the
    # main credential's expiry — the freeze marker itself) leaves the
    # disabled set untouched, so the set comparison sees nothing; the
    # state fingerprint catches it and the restore goes to MANUAL
    # with every restriction preserved.
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now = _suspended(conn, active)
    raw = emulator.raw_account(pid)
    raw["credentials"]["0"]["expiresAt"] = utc_iso(START + timedelta(days=900))
    order_no = _renewal(conn, account, now, key="r5-m09-fingerprint")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r5", now, DOMAIN) == 0
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    disabled = emulator.raw_account(pid)["permissions"]["disabledPermissions"]
    assert disabled.get("emailSend") is True and disabled.get("emailReceive") is True
    assert emulator.raw_account(pid)["credentials"]["0"]["expiresAt"] == \
        utc_iso(START + timedelta(days=900))


# ---------------------------------------------------------------- UI

def _session(conn, account, now):
    return {
        "_id": storefront.new_session(conn, now),
        "renewal_account_id": account["id"],
        "renewal_grant_expires_at": utc_iso(now + timedelta(minutes=30)),
    }


def test_ui_renewal_info_deletion_blocked_states(conn, active):
    _, _, account = active
    session = _session(conn, account, START)
    info = storefront.renewal_info(conn, session, START)
    assert info["deletion_blocked"] is False
    assert info["deletion_execution_state"] is None
    assert info["restore_starts_jst"] is None  # ACTIVE: no restore start
    conn.execute(
        "INSERT INTO deletion_cases (id, account_id, normalized_address, "
        "stalwart_principal_id, status, created_at, execution_state) "
        "VALUES ('r5-case', ?, ?, ?, 'APPROVED', ?, 'EXECUTING')",
        (account["id"], account["normalized_address"],
         account["stalwart_principal_id"], utc_iso(START)),
    )
    for state in ("EXECUTING", "UNKNOWN", "MANUAL"):
        conn.execute(
            "UPDATE deletion_cases SET execution_state=? WHERE id='r5-case'",
            (state,),
        )
        info = storefront.renewal_info(conn, session, START)
        assert info["deletion_blocked"] is True
        assert info["deletion_execution_state"] == state
    conn.execute(
        "UPDATE deletion_cases SET execution_state='NONE' WHERE id='r5-case'")
    info = storefront.renewal_info(conn, session, START)
    assert info["deletion_blocked"] is False


def test_ui_renewal_info_suspended_restore_start(conn, active):
    _, _, account = active
    now = _suspended(conn, active)
    session = _session(conn, account, now)
    info = storefront.renewal_info(conn, session, now)
    assert info["lifecycle_status"] == "SUSPENDED"
    from zoneinfo import ZoneInfo
    expected = now.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M JST")
    assert info["restore_starts_jst"] == expected
