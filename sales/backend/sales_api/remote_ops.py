"""Durable, per-account serialization of Stalwart lifecycle writes."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

from .db import immediate, utc_iso

LEASE_SECONDS = 300
# SALES-06 R3 / M-03-R1: MANUAL joins the mutual-exclusion set. An
# unresolved MANUAL op means a remote outcome is still undetermined, so
# it must keep blocking conflicting remote operations on the account
# until an operator resolves it; it may not silently release the lock.
PENDING = "('INTENT', 'RUNNING', 'UNKNOWN', 'MANUAL')"


class LostExecution(Exception):
    """A stale executor no longer owns this operation."""


def audit(conn, actor, event_type, subject_ref, detail, now):
    conn.execute(
        "INSERT INTO audit_events (id, actor, event_type, subject_ref, detail_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, actor, event_type, subject_ref, json.dumps(detail), utc_iso(now)),
    )


def pending(conn, account_id):
    return conn.execute(
        f"SELECT * FROM account_remote_ops WHERE account_id=? AND state IN {PENDING}",
        (account_id,),
    ).fetchone()


def claim(conn, account_id, kind, ref, executor, now, detail):
    ts = utc_iso(now)
    lease = utc_iso(now + timedelta(seconds=LEASE_SECONDS))
    with immediate(conn):
        current = pending(conn, account_id)
        if current:
            if (current["op_kind"], current["op_ref"]) == (kind, ref) and (
                current["state"] == "INTENT" and current["lease_expires_at"] <= ts
            ):
                return conn.execute(
                    "UPDATE account_remote_ops SET state='RUNNING', executor=?, "
                    "execution_epoch=execution_epoch+1, lease_expires_at=?, updated_at=? "
                    "WHERE id=? RETURNING *",
                    (executor, lease, ts, current["id"]),
                ).fetchone()
            audit(conn, executor, "REMOTE_OP_SKIPPED", account_id,
                  {"kind": kind, "ref": ref, "pending_id": current["id"]}, now)
            return None
        return conn.execute(
            "INSERT INTO account_remote_ops VALUES "
            "(?, ?, ?, ?, ?, (SELECT COALESCE(MAX(execution_epoch), 0)+1 "
            "FROM account_remote_ops WHERE account_id=?), 'RUNNING', ?, ?, ?, ?) RETURNING *",
            (uuid.uuid4().hex, account_id, kind, ref, executor, account_id,
             lease, json.dumps(detail), ts, ts),
        ).fetchone()


def update(conn, op, state, now, detail=None):
    changed = conn.execute(
        "UPDATE account_remote_ops SET state=?, updated_at=?, detail_json=COALESCE(?, detail_json) "
        "WHERE id=? AND state=? AND executor=? AND execution_epoch=?",
        (state, utc_iso(now), json.dumps(detail) if detail is not None else None,
         op["id"], op["state"], op["executor"], op["execution_epoch"]),
    )
    if changed.rowcount != 1:
        raise LostExecution()
    return conn.execute("SELECT * FROM account_remote_ops WHERE id=?", (op["id"],)).fetchone()


def owns(conn, op, now):
    return conn.execute(
        "SELECT 1 FROM account_remote_ops WHERE id=? AND execution_epoch=? "
        "AND executor=? AND state='RUNNING' AND lease_expires_at>?",
        (op["id"], op["execution_epoch"], op["executor"], utc_iso(now)),
    ).fetchone() is not None


def deletion_in_execution(conn, account_id):
    # R3 / M-04-R1 + M-08-R1: a MANUAL deletion case is still an
    # unresolved irreversible operation, so it keeps blocking renewal
    # binding and payment application exactly like EXECUTING/UNKNOWN.
    return conn.execute(
        "SELECT 1 FROM deletion_cases WHERE account_id=? "
        "AND execution_state IN ('EXECUTING', 'UNKNOWN', 'MANUAL')",
        (account_id,),
    ).fetchone() is not None


def get_op(conn, op_id):
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?", (op_id,),
    ).fetchone()


def _evidence_text(evidence, name):
    value = evidence.get(name) if isinstance(evidence, dict) else None
    return value.strip() if isinstance(value, str) else ""


def resolve_manual(conn, op_id, *, operator, executor, execution_epoch,
                   evidence, now):
    """Resolve a MANUAL remote op — the controlled way out of MANUAL.

    R4 / M-03-R1 hard gate. A MANUAL op means a remote write's outcome
    is undetermined; it must keep blocking the account until an
    operator resolves it with termination evidence BOUND to the
    executor and the execution generation (execution_epoch) that
    produced the MANUAL state:

    - operator: non-empty human/operator identity;
    - executor / execution_epoch: must equal the op's recorded values
      (a resolution written against a different generation is void);
    - evidence: {"terminal_state": "APPLIED" | "NOT_APPLIED",
      "source": <where the readback came from>, "observed_at": <iso>,
      "readback": <what the remote readback showed>}.

    APPLIED converges the op to DONE; NOT_APPLIED to FAILED, which
    releases the mutual exclusion so a fresh op may be claimed under a
    new generation. Every rejection changes nothing, keeps the op in
    MANUAL, and is audited.
    """
    with immediate(conn):
        def reject(reason):
            audit(conn, operator if operator and operator.strip() else "system",
                  "REMOTE_OP_MANUAL_RESOLUTION_REJECTED", op_id,
                  {"reason": reason}, now)
            return {"ok": False, "blocked_reason": reason}

        op = get_op(conn, op_id)
        if op is None:
            return reject("OP_NOT_FOUND")
        if op["state"] != "MANUAL":
            return reject("OP_NOT_MANUAL")
        if not operator or not operator.strip():
            return reject("OPERATOR_MISSING")
        if executor != op["executor"]:
            return reject("EXECUTOR_MISMATCH")
        if int(execution_epoch) != int(op["execution_epoch"]):
            return reject("EPOCH_MISMATCH")
        if not isinstance(evidence, dict):
            return reject("EVIDENCE_MISSING")
        terminal = evidence.get("terminal_state")
        if terminal not in ("APPLIED", "NOT_APPLIED"):
            return reject("EVIDENCE_TERMINAL_STATE_INVALID")
        if not _evidence_text(evidence, "source") \
                or not _evidence_text(evidence, "observed_at") \
                or not _evidence_text(evidence, "readback"):
            return reject("EVIDENCE_INCOMPLETE")
        new_state = "DONE" if terminal == "APPLIED" else "FAILED"
        detail = json.loads(op["detail_json"])
        detail["manual_resolution"] = {
            "operator": operator,
            "executor": executor,
            "execution_epoch": int(execution_epoch),
            "terminal_state": terminal,
            "evidence": evidence,
            "resolved_at": utc_iso(now),
        }
        changed = conn.execute(
            "UPDATE account_remote_ops SET state=?, detail_json=?, updated_at=? "
            "WHERE id=? AND state='MANUAL' AND executor=? AND execution_epoch=?",
            (new_state, json.dumps(detail), utc_iso(now),
             op_id, op["executor"], op["execution_epoch"]),
        )
        if changed.rowcount != 1:
            raise LostExecution()
        audit(conn, operator, "REMOTE_OP_MANUAL_RESOLVED", op_id, {
            "executor": executor,
            "execution_epoch": int(execution_epoch),
            "terminal_state": terminal,
            "source": evidence["source"],
        }, now)
        return {"ok": True, "state": new_state, "op": dict(get_op(conn, op_id))}


def renewal_binding_error(conn, order):
    account = conn.execute(
        "SELECT id FROM mail_accounts WHERE normalized_address=? AND status<>'DELETED'",
        (order["normalized_address"],),
    ).fetchone()
    # Account IDs identify a single ownership epoch even after resale.
    if account is None or account["id"] != order["account_id"]:
        return "ACCOUNT_BINDING_MISMATCH"
    if deletion_in_execution(conn, account["id"]):
        return "DELETION_IN_EXECUTION"
    return None
