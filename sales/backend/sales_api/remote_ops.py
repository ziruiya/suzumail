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


def record_op_termination(conn, op_id, *, kind, detail, recorded_by,
                          expected_executor, expected_epoch, now):
    """Register a termination/isolation record for an unresolved op.

    R5 / M-03-R1-R1-R1: the SALES-05 evidence discipline
    (executor_termination_records) transplanted to remote ops. A
    record is the ONLY admissible evidence for resolving an
    UNKNOWN/MANUAL op (lifecycle.resolve_remote_op) or for releasing
    a deletion case whose principal is still PRESENT
    (lifecycle.resolve_deletion_case): it binds ONE concrete
    operation, its executor and its execution generation, and a
    resolution consumes it in the same transaction, so one proof can
    never release two operations.

    Registration re-checks, inside the transaction, that the op is
    still unresolved and still belongs to the executor + generation
    the operator verified as terminated/isolated — a record written
    against a stale generation is refused at the door. Raises
    ValueError on any mismatch: no verified termination, no record.
    """
    if kind not in ("TERMINATED", "ISOLATED"):
        raise ValueError("kind must be TERMINATED or ISOLATED")
    if not detail or not detail.strip():
        raise ValueError("detail is required")
    if not recorded_by or not recorded_by.strip():
        raise ValueError("recorded_by is required")
    if not expected_executor:
        raise ValueError("expected_executor is required")
    record_id = uuid.uuid4().hex
    with immediate(conn):
        op = get_op(conn, op_id)
        if op is None:
            raise ValueError("op not found")
        if op["state"] not in ("UNKNOWN", "MANUAL"):
            raise ValueError("op is not unresolved")
        if op["executor"] != expected_executor:
            raise ValueError(
                "current executor does not match the verified executor")
        if int(op["execution_epoch"]) != int(expected_epoch):
            raise ValueError(
                "current execution epoch does not match the verified generation")
        conn.execute(
            "INSERT INTO remote_op_termination_records (id, account_id, "
            "op_id, executor, execution_epoch, kind, detail, recorded_by, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record_id, op["account_id"], op_id, expected_executor,
             int(expected_epoch), kind, detail.strip(),
             recorded_by.strip(), utc_iso(now)),
        )
    return record_id


def find_op_termination_record(conn, record_id):
    if not isinstance(record_id, str) or not record_id.strip():
        return None
    return conn.execute(
        "SELECT * FROM remote_op_termination_records WHERE id=?",
        (record_id.strip(),),
    ).fetchone()


def termination_record_matches(record, op):
    """A record releases ONLY its own op, executor and generation, once."""
    return (
        record is not None
        and record["op_id"] == op["id"]
        and record["account_id"] == op["account_id"]
        and record["executor"] == op["executor"]
        and int(record["execution_epoch"]) == int(op["execution_epoch"])
        and record["consumed_at"] is None
    )


def consume_op_termination_record(conn, record_id, now):
    changed = conn.execute(
        "UPDATE remote_op_termination_records SET consumed_at=? "
        "WHERE id=? AND consumed_at IS NULL",
        (utc_iso(now), record_id),
    )
    if changed.rowcount != 1:
        raise LostExecution()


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
