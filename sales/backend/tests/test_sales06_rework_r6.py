"""SALES-06 R6 closure checks for the R5 verdict's two frozen residuals.

M-03-R1-R1-R1-R1: dual verification at resolution time. The
termination record proves the old executor ended; it does NOT prove
the remote write landed. lifecycle.resolve_remote_op now takes the
client and cross-checks the claimed terminal_state against a FRESH
principal readback before consuming the record — the R5
counterexample (executor terminated, write never landed, operator
claims APPLIED) is rejected, the record survives, and a truthful
NOT_APPLIED resolution with the same record still succeeds. APPLIED
binds the verified readback into the resolution record.
M-09-R1-R1-R1-R1: (A) hold registration is the mandatory entry —
in-flight registrations are refused (RESTRICTION_WRITE_IN_FLIGHT)
and the controlled ops procedure is documented in
sales/docs/admin-restriction-holds-runbook.md; (B) the plan/restore
race is closed by a ledger holds_version: a plan computed from a
stale version is never written, in either direction (register or
release after planning).
"""

import json

import pytest

from sales_api import lifecycle, remote_ops
from sales_api.stalwart_client import StalwartUnavailable

from test_provisioning import DOMAIN, PASSWORD
from test_sales06_lifecycle import ADDRESS, START, _advance, _renewal, active
from test_sales06_rework_r3 import _restriction_op


def _suspended(conn, active):
    _advance(conn, active, 1)
    now, counts = _advance(conn, active, 10)
    assert counts["suspended"] == 1
    return now


def _termination_record(conn, op, now):
    return remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="executor confirmed exited; outcome attested by operator",
        recorded_by="ops-lead", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=now,
    )


def _grace_op_left_unresolved(conn, client, account):
    """A real GRACE advance whose write LANDS but whose worker
    vanishes before finishing: op left RUNNING, then UNKNOWN."""
    sub = lifecycle._latest_subscription(conn, account["id"])
    assert sub["lifecycle_status"] == "ACTIVE"
    op, outcome = lifecycle._claim_restriction_op(
        conn, client, account, sub, "LIFECYCLE_ADVANCE", f"{sub['id']}:GRACE",
        "worker-a", START, ADDRESS, "GRACE",
    )
    assert outcome == "READY"
    remote_ops.update(conn, op, "UNKNOWN", START)
    return remote_ops.get_op(conn, op["id"])


# ---------------------------------------------------------------- M-03

def test_m03_counterexample_applied_claim_rejected_record_survives(conn, active):
    # The R5 counterexample, verbatim: the old executor HAS
    # terminated (a valid, bound termination record exists), but the
    # remote write never landed — the remote state still equals the
    # plan's before-state. An APPLIED claim must be rejected on the
    # fresh readback, WITHOUT consuming the record and WITHOUT
    # converging any business state; the truthful NOT_APPLIED
    # resolution with the same record then succeeds.
    emulator, client, account = active
    op = _grace_op_left_unresolved(conn, client, account)
    plan = json.loads(op["detail_json"])["plan"]
    # Simulate "the write never landed": remote back at before-state.
    pid = account["stalwart_principal_id"]
    emulator.raw_account(pid)["permissions"] = plan["permissions_before"]
    record_id = _termination_record(conn, op, START)
    base = dict(operator="ops-lead", executor=op["executor"],
                execution_epoch=op["execution_epoch"], now=START)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"],
        **{**base, "evidence": {"terminal_state": "APPLIED",
                                "termination_record_id": record_id}},
    )
    assert result == {"ok": False, "blocked_reason": "REMOTE_RESULT_MISMATCH"}
    assert remote_ops.get_op(conn, op["id"])["state"] == "UNKNOWN"
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is None
    # No business convergence happened on the strength of the claim.
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "ACTIVE"
    # The same record now carries the truthful resolution.
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"],
        **{**base, "evidence": {"terminal_state": "NOT_APPLIED",
                                "termination_record_id": record_id}},
    )
    assert result["ok"] and result["state"] == "FAILED"
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is not None
    assert remote_ops.pending(conn, account["id"]) is None


def test_m03_applied_binds_verified_remote_evidence(conn, active):
    # The write DID land: APPLIED verifies against the fresh
    # readback, converges the business state, and the resolution
    # record binds the verified target-state evidence.
    _, client, account = active
    op = _grace_op_left_unresolved(conn, client, account)
    record_id = _termination_record(conn, op, START)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result["ok"] and result["state"] == "DONE"
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "GRACE"
    detail = json.loads(remote_ops.get_op(conn, op["id"])["detail_json"])
    verification = detail["manual_resolution"]["remote_verification"]
    assert verification["terminal_state"] == "APPLIED"
    assert verification["verified_at"]
    assert verification["permissions"]["disabled"] == ["emailSend"]
    assert "credentials" in verification


def test_m03_not_applied_rejected_when_write_actually_landed(conn, active):
    # The mirror claim is held to the same readback: the write
    # landed, so NOT_APPLIED is not provable — the op stays
    # unresolved and the record unconsumed.
    _, client, account = active
    op = _grace_op_left_unresolved(conn, client, account)
    record_id = _termination_record(conn, op, START)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result == {"ok": False, "blocked_reason": "REMOTE_RESULT_MISMATCH"}
    assert remote_ops.get_op(conn, op["id"])["state"] == "UNKNOWN"
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is None
    assert lifecycle._latest_subscription(conn, account["id"])["lifecycle_status"] == "ACTIVE"


def test_m03_readback_unavailable_rejected_record_survives(conn, active, monkeypatch):
    _, client, account = active
    op = _restriction_op(conn, client, account)
    remote_ops.update(conn, op, "MANUAL", START)
    record_id = _termination_record(conn, remote_ops.get_op(conn, op["id"]), START)

    def unavailable(pid):
        raise StalwartUnavailable("readback down")

    monkeypatch.setattr(client, "get_account", unavailable)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result == {"ok": False, "blocked_reason": "READBACK_UNAVAILABLE"}
    assert remote_ops.get_op(conn, op["id"])["state"] == "MANUAL"
    assert remote_ops.find_op_termination_record(conn, record_id)["consumed_at"] is None


# ---------------------------------------------------------------- M-09

def test_m09_registration_refused_while_write_in_flight(conn, active):
    # Mutual exclusion: while an op is RUNNING with its plan already
    # committed (a remote write is in flight), hold registration AND
    # release are refused; once the op settles, both work again.
    _, client, account = active
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    op = _restriction_op(conn, client, account)
    assert op["state"] == "RUNNING"
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.add_admin_restriction_hold(
            conn, account["id"], "emailReceive", actor="sec-admin", now=START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.release_admin_restriction_hold(
            conn, account["id"], "emailSend", actor="sec-admin", now=START)
    # R7 / M-09-R1-R1-R1-R1-R1: the exclusion no longer ends with
    # RUNNING. An UNKNOWN or MANUAL op with a committed plan has not
    # proved its remote write terminated, so registration AND release
    # stay refused until the op safely converges.
    op = remote_ops.update(conn, op, "UNKNOWN", START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.add_admin_restriction_hold(
            conn, account["id"], "emailReceive", actor="sec-admin", now=START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.release_admin_restriction_hold(
            conn, account["id"], "emailSend", actor="sec-admin", now=START)
    op = remote_ops.update(conn, op, "MANUAL", START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.add_admin_restriction_hold(
            conn, account["id"], "emailReceive", actor="sec-admin", now=START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.release_admin_restriction_hold(
            conn, account["id"], "emailSend", actor="sec-admin", now=START)
    # Convergence (the finisher's terminal transition) reopens both.
    remote_ops.update(conn, op, "DONE", START)
    assert lifecycle.release_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailReceive", actor="sec-admin", now=START)


def test_m09_holds_version_bookkeeping(conn, active):
    _, client, account = active
    assert lifecycle._restriction_record(conn, account["id"]).get("holds_version") is None
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    assert lifecycle._restriction_record(conn, account["id"])["holds_version"] == 1
    # A duplicate registration changes nothing and bumps nothing.
    assert not lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    assert lifecycle._restriction_record(conn, account["id"])["holds_version"] == 1
    assert lifecycle.release_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    assert lifecycle._restriction_record(conn, account["id"])["holds_version"] == 2
    # A plan computed now carries the current version.
    remote = client.get_account(account["stalwart_principal_id"])
    plan = lifecycle._restriction_plan(conn, account, "ACTIVE", remote)
    assert plan["holds_version"] == 2


def test_m09_hold_registered_after_plan_aborts_restore_write(conn, active, monkeypatch):
    # The R5 race timing, reproduced deterministically: the restore
    # plan is computed; AFTER planning but BEFORE the remote write,
    # an administrator registers a hold on a lifecycle-owned
    # permission. The stale plan must never be written — the op
    # parks in MANUAL, the remote state is untouched, the hold
    # stands. Resolving the op NOT_APPLIED (dual-verified) requeues
    # the renewal, and the re-drive plans WITH the hold: the held
    # permission survives the restore, the rest is lifted.
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now = _suspended(conn, active)
    before = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])
    assert before.get("emailSend") is True and before.get("emailReceive") is True

    armed = {"on": True}
    original_plan = lifecycle._restriction_plan

    def plan_then_register(conn_, account_, target, remote):
        plan = original_plan(conn_, account_, target, remote)
        if armed["on"] and target == "ACTIVE":
            armed["on"] = False
            lifecycle.add_admin_restriction_hold(
                conn, account["id"], "emailReceive", actor="sec-admin", now=now)
        return plan

    monkeypatch.setattr(lifecycle, "_restriction_plan", plan_then_register)
    order_no = _renewal(conn, account, now, key="r6-m09-race")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r6", now, DOMAIN) == 0
    # Nothing was written remotely; the hold stands in the ledger.
    after = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])
    assert after == before
    record = lifecycle._restriction_record(conn, account["id"])
    assert record["admin_holds"] == ["emailReceive"]
    op = remote_ops.pending(conn, account["id"])
    assert op["state"] == "MANUAL"
    audit = conn.execute(
        "SELECT detail_json FROM audit_events WHERE event_type='REMOTE_OP_MANUAL' "
        "AND subject_ref=?", (op["id"],),
    ).fetchone()
    assert json.loads(audit["detail_json"])["reason"] == \
        "ADMIN_HOLD_CHANGED_DURING_EXECUTION"
    job = conn.execute(
        "SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"

    # Resolve the parked op truthfully (remote never changed), which
    # requeues the job; the re-drive plans with the hold included.
    record_id = _termination_record(conn, op, now)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead", executor=op["executor"],
        execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "NOT_APPLIED",
                  "termination_record_id": record_id},
        now=now,
    )
    assert result["ok"] and result["state"] == "FAILED"
    assert lifecycle.run_due_renewals(conn, client, "sales06-r6", now, DOMAIN) == 1
    disabled = emulator.raw_account(pid)["permissions"]["disabledPermissions"]
    assert disabled.get("emailReceive") is True   # the late hold survives
    assert "emailSend" not in disabled            # lifecycle-owned lifted
    assert client.classify_user_login(ADDRESS, PASSWORD) == "SUCCESS"
    record = lifecycle._restriction_record(conn, account["id"])
    assert record["admin_holds"] == ["emailReceive"] and record["owned"] == []


def test_m09_hold_released_after_plan_aborts_restore_write(conn, active, monkeypatch):
    # The symmetric direction: a hold standing at plan time is
    # RELEASED after planning but before the write. The plan (which
    # preserves the held permission) is equally stale — version
    # moved — and must not be written either.
    emulator, client, account = active
    pid = account["stalwart_principal_id"]
    now = _suspended(conn, active)
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=now)
    before = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])

    armed = {"on": True}
    original_plan = lifecycle._restriction_plan

    def plan_then_release(conn_, account_, target, remote):
        plan = original_plan(conn_, account_, target, remote)
        if armed["on"] and target == "ACTIVE":
            armed["on"] = False
            lifecycle.release_admin_restriction_hold(
                conn, account["id"], "emailSend", actor="sec-admin", now=now)
        return plan

    monkeypatch.setattr(lifecycle, "_restriction_plan", plan_then_release)
    order_no = _renewal(conn, account, now, key="r6-m09-release-race")
    lifecycle.enqueue_renewal(conn, order_no, now)
    assert lifecycle.run_due_renewals(conn, client, "sales06-r6", now, DOMAIN) == 0
    after = dict(emulator.raw_account(pid)["permissions"]["disabledPermissions"])
    assert after == before
    op = remote_ops.pending(conn, account["id"])
    assert op["state"] == "MANUAL"
    audit = conn.execute(
        "SELECT detail_json FROM audit_events WHERE event_type='REMOTE_OP_MANUAL' "
        "AND subject_ref=?", (op["id"],),
    ).fetchone()
    assert json.loads(audit["detail_json"])["reason"] == \
        "ADMIN_HOLD_CHANGED_DURING_EXECUTION"
