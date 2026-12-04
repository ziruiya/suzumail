"""SALES-06 R7 closure checks for the R6 verdict's single frozen
residual: M09_UNRESOLVED_OPERATION_EXCLUSION.

R6 closed the RUNNING race and the mandatory-registration runbook
was accepted, but the hold-mutation exclusion in
lifecycle._assert_no_restriction_write_in_flight covered only
RUNNING. An op with a committed plan sitting in UNKNOWN or MANUAL
has NOT proved its remote write terminated — a late write could
still lift a hold registered in that window, leaving the ledger
and the remote state in disagreement (the R6 verdict's
counterexample, steps 1-5). R7 widens the exclusion to
RUNNING/UNKNOWN/MANUAL for plan-carrying ops, until the op safely
converges; the R6 test that asserted registration-after-UNKNOWN
succeeds is reversed accordingly (test_sales06_rework_r6.py).
Nothing else changes: no holds_version change, no M-03 rewrite,
no Server change, no migration.
"""

import pytest

from sales_api import lifecycle, remote_ops

from test_sales06_lifecycle import ADDRESS, START, active
from test_sales06_rework_r6 import (
    _grace_op_left_unresolved,
    _termination_record,
)


def _assert_both_refused(conn, account_id):
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.add_admin_restriction_hold(
            conn, account_id, "emailReceive", actor="sec-admin", now=START)
    with pytest.raises(ValueError, match="RESTRICTION_WRITE_IN_FLIGHT"):
        lifecycle.release_admin_restriction_hold(
            conn, account_id, "emailSend", actor="sec-admin", now=START)


def _assert_both_work(conn, account_id):
    assert lifecycle.add_admin_restriction_hold(
        conn, account_id, "emailReceive", actor="sec-admin", now=START)
    assert lifecycle.release_admin_restriction_hold(
        conn, account_id, "emailSend", actor="sec-admin", now=START)


def _resolve_applied(conn, client, account_id, op):
    # Convergence through the real M-03 path: a bound termination
    # record plus a fresh-readback-verified APPLIED resolution.
    record_id = _termination_record(conn, op, START)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED",
                  "termination_record_id": record_id},
        now=START,
    )
    assert result["ok"]
    assert remote_ops.pending(conn, account_id) is None


def test_m09_unknown_excludes_hold_mutation_until_convergence(conn, active):
    # The R6 counterexample verbatim: a GRACE restore plan is
    # committed, the remote outcome is unresolved (UNKNOWN). While
    # it is unresolved, hold registration AND release are refused
    # and the ledger does not move; after an evidence-backed
    # resolution converges the op, both work again.
    _, client, account = active
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    op = _grace_op_left_unresolved(conn, client, account)
    assert op["state"] == "UNKNOWN"
    before = lifecycle._restriction_record(conn, account["id"])
    _assert_both_refused(conn, account["id"])
    after = lifecycle._restriction_record(conn, account["id"])
    assert after["admin_holds"] == before["admin_holds"] == ["emailSend"]
    assert after.get("holds_version") == before.get("holds_version")
    _resolve_applied(conn, client, account["id"], op)
    _assert_both_work(conn, account["id"])


def test_m09_manual_excludes_hold_mutation_until_convergence(conn, active):
    # Same exclusion while the unresolved op sits in MANUAL, and
    # the same recovery once it is resolved.
    _, client, account = active
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
    op = _grace_op_left_unresolved(conn, client, account)
    op = remote_ops.update(conn, op, "MANUAL", START)
    _assert_both_refused(conn, account["id"])
    _resolve_applied(conn, client, account["id"], op)
    _assert_both_work(conn, account["id"])


def test_m09_unresolved_op_without_plan_does_not_block(conn, active):
    # The exclusion targets a committed plan whose write may still
    # land. An unresolved op that never committed a plan has nothing
    # in flight: registration stays open, exactly as before R7.
    _, client, account = active
    detail = {"pid": account["stalwart_principal_id"],
              "address": ADDRESS, "target": "GRACE"}
    op = remote_ops.claim(conn, account["id"], "LIFECYCLE_ADVANCE",
                          "sub:GRACE", "worker-a", START, detail)
    remote_ops.update(conn, op, "UNKNOWN", START)
    assert lifecycle.add_admin_restriction_hold(
        conn, account["id"], "emailSend", actor="sec-admin", now=START)
