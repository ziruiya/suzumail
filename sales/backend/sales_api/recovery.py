"""无（可用）恢复邮箱时的人工核验找回案件（SALES-05，契约 §G；
R2 按 GPT 裁决 M-02/M-03/M-04 返工）。

正常找回以已验证恢复邮箱为锚；账户没有可用恢复邮箱时不开任何
后门，改走运营人工核验登记：

- 开案：联系邮箱（不得为本域 @nopei.com，与既有恢复邮箱限制
  一致）+ 证据类型必填。
- 核验：运营核验的是「账户所有者身份」——批准必须关联可追溯的
  核验证据引用（evidence_ref），只有 VERIFIED 结论可推进。
- 执行（单一写事务原子提交，M-02）：事务内重新核验案件状态/
  所有权代次/账户；联系邮箱只登记为**未验证**恢复身份并绑定
  （邮箱控制权是另一个安全事实，不得由人工核验直接替代，
  M-03）；签发普通 PASSWORD_RESET 令牌走既有确认链；令牌 id
  由本次签发原文的摘要确定，不以「账户最新令牌」推断。
- 控制权证明：令牌只投递到联系邮箱，持有人完成确认即证明
  邮箱控制权——确认成功时该身份才被标记已验证（M-03 接受的
  路线）。案件回填精确绑定 token_id（M-04）：撤销未完成时
  案件停 AWAITING_REVOCATION，撤销真正完成才 COMPLETED。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime

from . import account_access as access_mod
from .db import immediate, utc_iso

LOCAL_DOMAIN = "nopei.com"  # 恢复邮箱不得为本域地址（§G 既有限制）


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
    if value.endswith(f"@{LOCAL_DOMAIN}"):
        raise ValueError("contact_email must be an external address")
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
    """开案登记。证据类型清单与操作者必填，联系邮箱做基本规范化
    并排除本域地址。"""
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
    evidence_ref: str,
    operator_id: str,
    now: datetime,
) -> bool:
    """核验结论落盘（M-03）：批准必须关联可追溯的核验证据引用
    （evidence_ref 非空），不能只凭 VERIFIED 枚举。VERIFIED →
    APPROVED（可执行）；REJECTED → REJECTED（终局）。"""
    if verification_result not in ("VERIFIED", "REJECTED"):
        return False
    if not operator_id or not operator_id.strip():
        return False
    if not evidence_ref or not evidence_ref.strip():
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
            "verification_evidence_ref=?, operator_id=?, approved_at=?, "
            "status=?, updated_at=? WHERE case_id=?",
            (
                verification_result,
                evidence_ref.strip(),
                operator_id,
                utc_iso(now) if verification_result == "VERIFIED" else None,
                new_status,
                utc_iso(now),
                case_id,
            ),
        )
        _audit(
            conn, operator_id, "RECOVERY_CASE_VERIFIED", case_id,
            {"verification_result": verification_result,
             "evidence_ref": evidence_ref.strip()},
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
    """执行已批准案件（M-02 原子版）：单一写事务内重新核验案件
    状态/所有权代次/账户，登记未验证恢复身份并绑定、签发普通
    PASSWORD_RESET 令牌、回填案件执行状态与审计——原子提交，
    并发执行最多一次有效。联系邮箱在确认完成前保持未验证
    （M-03：控制权由令牌确认本身证明）。返回本次签发的令牌行
    id（由签发原文摘要确定）。"""
    if not operator_id or not operator_id.strip():
        raise ValueError("operator_id is required")
    with immediate(conn):
        case = conn.execute(
            "SELECT * FROM recovery_cases WHERE case_id=?", (case_id,)
        ).fetchone()
        if case is None:
            raise ValueError("case not found")
        if case["status"] != "APPROVED" \
                or case["verification_result"] != "VERIFIED":
            raise ValueError("case is not approved")
        if not (case["verification_evidence_ref"] or "").strip():
            # M-03-R1 历史批准硬门：早期批准的案件可能没有核验
            # 证据引用——不得仅凭历史 APPROVED 状态执行，须先
            # 补录可追溯证据
            raise ValueError(
                "verification evidence reference is required"
            )
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?", (case["account_id"],)
        ).fetchone()
        if account is None:
            raise ValueError("account not found")
        if int(account["ownership_epoch"]) != int(case["ownership_epoch"]):
            raise ValueError(
                "ownership epoch changed since the case was opened"
            )
        email = case["contact_email"]
        identity = conn.execute(
            "SELECT id FROM recovery_identities "
            "WHERE customer_id=? AND email=?",
            (account["customer_id"], email),
        ).fetchone()
        if identity is None:
            identity_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO recovery_identities (id, customer_id, email, "
                "verified_at, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, ?, ?)",
                (identity_id, account["customer_id"], email,
                 utc_iso(now), utc_iso(now)),
            )
        else:
            identity_id = identity["id"]
        # M-03-R1：候选身份只登记在案件上——账户正式恢复身份
        # 在邮件控制权确认前保持不变（输错/过期/未完成确认时
        # 原恢复渠道不丢失）；切换由 confirm 在同一事务完成
        plaintext = access_mod.issue_token(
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
            "SELECT id FROM account_access_tokens WHERE token_hash=?",
            (access_mod._token_hash(plaintext),),
        ).fetchone()
        token_id = token_row["id"] if token_row else ""
        conn.execute(
            "UPDATE recovery_cases SET status='EXECUTED', executed_at=?, "
            "token_id=?, candidate_identity_id=?, updated_at=? "
            "WHERE case_id=?",
            (utc_iso(now), token_id, identity_id, utc_iso(now), case_id),
        )
        _audit(
            conn, operator_id, "RECOVERY_CASE_EXECUTED", case_id,
            {"account_id": account["id"], "contact_email": email,
             "recovery_identity_id": identity_id, "token_id": token_id},
            now,
        )
    return token_id


def complete_case_for_token(
    conn: sqlite3.Connection,
    *,
    token_id: str,
    account_id: str,
    revocation_done: bool,
    revocation_result: dict,
    now: datetime,
) -> bool:
    """确认改密后的案件回填（M-04 精确绑定）：只处理 token_id
    与本次确认令牌精确匹配的案件——普通找回令牌不得误关人工
    案件。撤销已完成 → COMPLETED；撤销未完成 → 停
    AWAITING_REVOCATION（结果照实记录），待撤销重跑完成后再
    由 settle_case_after_revocation 关案。"""
    with immediate(conn):
        case = conn.execute(
            "SELECT case_id, status FROM recovery_cases WHERE "
            "token_id=? AND account_id=? AND status IN "
            "('EXECUTED', 'AWAITING_REVOCATION')",
            (token_id, account_id),
        ).fetchone()
        if case is None:
            return False
        new_status = "COMPLETED" if revocation_done else "AWAITING_REVOCATION"
        conn.execute(
            "UPDATE recovery_cases SET session_revocation_result=?, "
            "status=?, updated_at=? WHERE case_id=?",
            (json.dumps(revocation_result), new_status, utc_iso(now),
             case["case_id"]),
        )
        _audit(
            conn, "system",
            "RECOVERY_CASE_COMPLETED" if revocation_done
            else "RECOVERY_CASE_AWAITING_REVOCATION",
            case["case_id"],
            {"account_id": account_id, "token_id": token_id,
             "session_revocation_result": revocation_result},
            now,
        )
    return True


def settle_case_after_revocation(
    conn: sqlite3.Connection,
    *,
    token_id: str,
    revocation_result: dict,
    now: datetime,
) -> bool:
    """撤销重跑完成后关案：AWAITING_REVOCATION 且 token_id 匹配
    的案件 → COMPLETED。"""
    with immediate(conn):
        case = conn.execute(
            "SELECT case_id FROM recovery_cases WHERE token_id=? "
            "AND status='AWAITING_REVOCATION'",
            (token_id,),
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
            {"token_id": token_id,
             "session_revocation_result": revocation_result},
            now,
        )
    return True


def mark_case_awaiting_revocation(
    conn: sqlite3.Connection,
    *,
    token_id: str,
    account_id: str,
    ownership_epoch: int,
    now: datetime,
) -> bool:
    """改密收敛事务内同步推进案件（M-04-R1）：与撤销责任登记在
    同一事务执行——案件进入 AWAITING_REVOCATION 与责任行同时
    落盘，崩溃后不存在「责任在、案件仍 EXECUTED」的断层。
    绑定 token_id+account_id+ownership_epoch 全核验。"""
    cur = conn.execute(
        "UPDATE recovery_cases SET status='AWAITING_REVOCATION', "
        "updated_at=? WHERE token_id=? AND account_id=? AND "
        "ownership_epoch=? AND status='EXECUTED'",
        (utc_iso(now), token_id, account_id, int(ownership_epoch)),
    )
    return cur.rowcount == 1


def complete_case_in_txn(
    conn: sqlite3.Connection,
    *,
    token_id: str,
    account_id: str,
    ownership_epoch: int,
    revocation_result: dict,
    now: datetime,
) -> bool:
    """撤销责任结算事务内的案件关案（M-04-R1）：与责任 DONE
    同一事务提交——不存在结算后崩溃导致案件永久停留的窗口。
    绑定 token_id+account_id+ownership_epoch 全核验；事务由
    调用方持有（immediate 可重入）。"""
    case = conn.execute(
        "SELECT case_id FROM recovery_cases WHERE token_id=? AND "
        "account_id=? AND ownership_epoch=? AND "
        "status='AWAITING_REVOCATION'",
        (token_id, account_id, int(ownership_epoch)),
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
        {"token_id": token_id,
         "session_revocation_result": revocation_result},
        now,
    )
    return True


def get_case(conn: sqlite3.Connection, case_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recovery_cases WHERE case_id=?", (case_id,)
    ).fetchone()
    return dict(row) if row is not None else None
