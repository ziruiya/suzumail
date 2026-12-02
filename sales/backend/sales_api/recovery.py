"""无（可用）恢复邮箱时的人工核验找回案件（SALES-05，契约 §G）。

正常找回以已验证恢复邮箱为锚；账户没有可用恢复邮箱时不开任何
后门，改走运营人工核验登记：开案（联系邮箱 + 证据类型）→ 核验
（结论必须 VERIFIED 才可批准）→ 执行（把运营核验过的联系邮箱
登记为账户的恢复身份并签发普通 PASSWORD_RESET 令牌，走既有
confirm 确认链）→ 确认成功后回填会话撤销结果并关案。全程审计。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime

from . import account_access as access_mod
from .db import immediate, utc_iso


def _audit(conn, actor: str, event_type: str, subject_ref: str,
           detail: dict, now: datetime) -> None:
    conn.execute(
        "INSERT INTO audit_events (id, actor, event_type, subject_ref, "
        "detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            actor,
            event_type,
            subject_ref,
            json.dumps(detail),
            utc_iso(now),
        ),
    )


def _normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if not value or "@" not in value or value.startswith("@") \
            or value.endswith("@") or " " in value:
        raise ValueError("contact_email is not a usable email address")
    return value


def open_case(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    contact_email: str,
    evidence_types: list[str],
    operator_id: str,
    now: datetime,
) -> str:
    """开案登记。证据类型清单与操作者必填，联系邮箱做基本规范化。"""
    if not operator_id or not operator_id.strip():
        raise ValueError("operator_id is required")
    cleaned = [str(t).strip() for t in (evidence_types or []) if str(t).strip()]
    if not cleaned:
        raise ValueError("evidence_types must name at least one evidence type")
    email = _normalize_email(contact_email)
    account = conn.execute(
        "SELECT id, ownership_epoch FROM mail_accounts WHERE id=?",
        (account_id,),
    ).fetchone()
    if account is None:
        raise ValueError("account not found")
    case_id = uuid.uuid4().hex
    with immediate(conn):
        conn.execute(
            "INSERT INTO recovery_cases (case_id, account_id, "
            "ownership_epoch, contact_email, evidence_types, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?)",
            (
                case_id,
                account_id,
                int(account["ownership_epoch"]),
                email,
                json.dumps(cleaned),
                utc_iso(now),
                utc_iso(now),
            ),
        )
        _audit(
            conn, operator_id, "RECOVERY_CASE_OPENED", case_id,
            {"account_id": account_id, "contact_email": email,
             "evidence_types": cleaned},
            now,
        )
    return case_id


def approve_case(
    conn: sqlite3.Connection,
    case_id: str,
    *,
    verification_result: str,
    operator_id: str,
    now: datetime,
) -> bool:
    """核验结论落盘：VERIFIED → APPROVED（可执行）；REJECTED →
    REJECTED（终局）。未核验/其他结论不得推进案件。"""
    if verification_result not in ("VERIFIED", "REJECTED"):
        return False
    if not operator_id or not operator_id.strip():
        return False
    with immediate(conn):
        case = conn.execute(
            "SELECT status FROM recovery_cases WHERE case_id=?", (case_id,)
        ).fetchone()
        if case is None or case["status"] != "OPEN":
            return False
        new_status = "APPROVED" if verification_result == "VERIFIED" else "REJECTED"
        conn.execute(
            "UPDATE recovery_cases SET verification_result=?, "
            "operator_id=?, approved_at=?, status=?, updated_at=? "
            "WHERE case_id=?",
            (
                verification_result,
                operator_id,
                utc_iso(now) if verification_result == "VERIFIED" else None,
                new_status,
                utc_iso(now),
                case_id,
            ),
        )
        _audit(
            conn, operator_id, "RECOVERY_CASE_VERIFIED", case_id,
            {"verification_result": verification_result},
            now,
        )
    return True


def execute_case(
    conn: sqlite3.Connection,
    case_id: str,
    *,
    operator_id: str,
    address: str,
    now: datetime,
) -> str:
    """执行已批准案件：把核验过的联系邮箱登记为账户恢复身份
    （运营核验替代邮箱验证，落盘可查），签发普通 PASSWORD_RESET
    令牌（走既有确认链，无特殊后门）。返回令牌行 id（原文只进
    Outbox 邮件）。"""
    if not operator_id or not operator_id.strip():
        raise ValueError("operator_id is required")
    case = conn.execute(
        "SELECT * FROM recovery_cases WHERE case_id=?", (case_id,)
    ).fetchone()
    if case is None:
        raise ValueError("case not found")
    if case["status"] != "APPROVED" or case["verification_result"] != "VERIFIED":
        raise ValueError("case is not approved")
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (case["account_id"],)
    ).fetchone()
    if account is None:
        raise ValueError("account not found")
    if int(account["ownership_epoch"]) != int(case["ownership_epoch"]):
        raise ValueError("ownership epoch changed since the case was opened")
    email = case["contact_email"]
    with immediate(conn):
        identity = conn.execute(
            "SELECT id, verified_at FROM recovery_identities "
            "WHERE customer_id=? AND email=?",
            (account["customer_id"], email),
        ).fetchone()
        if identity is None:
            identity_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO recovery_identities (id, customer_id, email, "
                "verified_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (identity_id, account["customer_id"], email, utc_iso(now),
                 utc_iso(now), utc_iso(now)),
            )
        else:
            identity_id = identity["id"]
            if identity["verified_at"] is None:
                conn.execute(
                    "UPDATE recovery_identities SET verified_at=? WHERE id=?",
                    (utc_iso(now), identity_id),
                )
        if account["recovery_identity_id"] != identity_id:
            conn.execute(
                "UPDATE mail_accounts SET recovery_identity_id=?, "
                "updated_at=? WHERE id=?",
                (identity_id, utc_iso(now), account["id"]),
            )
    access_mod.issue_token(
        conn,
        account_id=account["id"],
        recovery_identity_id=identity_id,
        ownership_epoch=int(account["ownership_epoch"]),
        purpose=access_mod.PURPOSE_PASSWORD_RESET,
        recipient_email=email,
        address=address,
        now=now,
    )
    token_row = conn.execute(
        "SELECT id FROM account_access_tokens WHERE account_id=? "
        "AND purpose=? ORDER BY created_at DESC LIMIT 1",
        (account["id"], access_mod.PURPOSE_PASSWORD_RESET),
    ).fetchone()
    with immediate(conn):
        conn.execute(
            "UPDATE recovery_cases SET status='EXECUTED', executed_at=?, "
            "token_id=?, updated_at=? WHERE case_id=?",
            (utc_iso(now), token_row["id"] if token_row else None,
             utc_iso(now), case_id),
        )
        _audit(
            conn, operator_id, "RECOVERY_CASE_EXECUTED", case_id,
            {"account_id": account["id"], "contact_email": email,
             "recovery_identity_id": identity_id},
            now,
        )
    return token_row["id"] if token_row else ""


def complete_case_for_account(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    revocation_result: dict,
    now: datetime,
) -> bool:
    """确认改密成功后回填：找到该账户最近一个 EXECUTED 案件，写入
    会话撤销结果并关案（COMPLETED）。无在途案件返回 False。"""
    with immediate(conn):
        case = conn.execute(
            "SELECT case_id FROM recovery_cases WHERE account_id=? "
            "AND status='EXECUTED' ORDER BY created_at DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        if case is None:
            return False
        conn.execute(
            "UPDATE recovery_cases SET session_revocation_result=?, "
            "status='COMPLETED', updated_at=? WHERE case_id=?",
            (json.dumps(revocation_result), utc_iso(now), case["case_id"]),
        )
        _audit(
            conn, "system", "RECOVERY_CASE_COMPLETED", case["case_id"],
            {"account_id": account_id,
             "session_revocation_result": revocation_result},
            now,
        )
    return True


def get_case(conn: sqlite3.Connection, case_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recovery_cases WHERE case_id=?", (case_id,)
    ).fetchone()
    return dict(row) if row is not None else None
