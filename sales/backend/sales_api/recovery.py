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


def _obligation_detail(row) -> dict:
    raw = row["detail_json"] if not isinstance(row, dict) else row.get(
        "detail_json")
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except ValueError:
        return {}


def _coverage_scope(covering: dict) -> set | None:
    """覆盖责任实际完成的撤销范围（M-04-R1-R1-R1；R6 证据判定
    修正 M-04-R1-R1-R1-R1）：
    - 返回 None＝全量覆盖：仅当存在正向全量核验证据——执行型
      DONE、无冻结键快照（revoker 无键枚举、未按快照受限执行）
      且 detail 明确记录 secondary_deletion_verified 为真，
      即无过滤全量删除已读回核验；
    - 返回键集＝受限覆盖：存在冻结键快照时一律只承认该键集
      ——快照可能在首次执行未结算时即已落盘（其后 UNKNOWN→
      REQUEUE 按快照受限重跑），不得由 attempts（结算次数）
      推断快照是本次新鲜全枚举；
    - 人工核实 DONE（detail 含 release 子对象）：其读回证据只
      证明该责任自身范围，覆盖其他案件只能以落盘快照为据，
      无快照即空集（证不了不关案）；
    - 删除核验记录缺失或与 DONE 矛盾时一律空集：缺失证据不
      得被解释为完整覆盖证据。"""
    detail = _obligation_detail(covering)
    keys = detail.get("secondary_keys")
    if "secondary_deletion_verified" in detail and not detail.get(
        "secondary_deletion_verified"
    ):
        # DONE 结算与其删除核验记录矛盾——不作为覆盖依据
        return set()
    if "release" in detail:
        return set(keys) if isinstance(keys, list) else set()
    if isinstance(keys, list):
        return set(keys)
    if detail.get("secondary_deletion_verified") is True:
        return None
    return set()


def complete_covered_cases_in_txn(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    covered_by_obligation_id: str,
    now: datetime,
) -> int:
    """被覆盖案件的关案（M-04-R1-R1；R5 范围核验 M-04-R1-R1-R1）：
    某案件的撤销责任已被更新的改密 SUPERSEDED 时，案件保持
    AWAITING_REVOCATION 不直接关案；后续责任 DONE 后随同事务
    关案，但关案前必须逐案核验覆盖成立：
    - 覆盖责任真实存在、确属本账户、状态为 DONE；
    - 案件与自身责任的所有权代次一致，覆盖责任的所有权/凭据
      代次不低于被覆盖责任（代次关系成立、非旧责任冒充）；
    - 覆盖责任的实际撤销范围证明覆盖被覆盖责任尚未完成的
      范围：有正向全量核验证据（无快照的无过滤全量删除已读
      回核验）时视为全量覆盖；存在冻结快照时只承认该键集，
      旧责任落盘快照键集必须为其子集；旧范围未落盘且覆盖受
      限时视为不可证明。
    任一核验不成立即保留该案件 AWAITING_REVOCATION 不关案。
    结果如实记录 covered_by_obligation（覆盖来源），不冒报其
    自身责任已执行。事务由调用方持有。返回关案数。"""
    covering_row = conn.execute(
        "SELECT * FROM password_reset_revocations WHERE id=?",
        (covered_by_obligation_id,),
    ).fetchone()
    if covering_row is None:
        return 0
    covering = dict(covering_row)
    if covering["account_id"] != account_id \
            or covering["status"] != "DONE":
        return 0
    scope = _coverage_scope(covering)
    rows = conn.execute(
        "SELECT c.case_id AS case_id, "
        "c.ownership_epoch AS case_epoch, o.id AS ob_id, "
        "o.ownership_epoch AS ob_epoch, "
        "o.credential_generation AS ob_gen, "
        "o.detail_json AS ob_detail, o.created_at AS ob_created "
        "FROM recovery_cases c "
        "JOIN password_reset_revocations o ON o.token_id = c.token_id "
        "WHERE c.account_id=? AND c.status='AWAITING_REVOCATION' "
        "AND o.status='SUPERSEDED'",
        (account_id,),
    ).fetchall()
    result = {"status": "DONE",
              "covered_by_obligation": covered_by_obligation_id}
    closed = 0
    closed_cases: set = set()
    for row in rows:
        if row["case_id"] in closed_cases:
            continue
        # ---- 代次与归属核验 ----
        if int(row["case_epoch"]) != int(row["ob_epoch"]):
            continue
        if covering["id"] == row["ob_id"]:
            continue
        if int(covering["ownership_epoch"]) < int(row["ob_epoch"]):
            continue
        if int(covering["credential_generation"]) < int(row["ob_gen"]):
            continue
        if covering["created_at"] < row["ob_created"]:
            continue
        # ---- 范围覆盖证明 ----
        if scope is not None:
            old_detail = _obligation_detail(
                {"detail_json": row["ob_detail"]})
            old_keys = old_detail.get("secondary_keys")
            if not isinstance(old_keys, list):
                # 旧范围未落盘且覆盖受限——不可证明，不关案
                continue
            if not set(old_keys) <= scope:
                continue
        conn.execute(
            "UPDATE recovery_cases SET session_revocation_result=?, "
            "status='COMPLETED', updated_at=? WHERE case_id=?",
            (json.dumps(result), utc_iso(now), row["case_id"]),
        )
        _audit(
            conn, "system", "RECOVERY_CASE_COMPLETED", row["case_id"],
            {"covered_by_obligation": covered_by_obligation_id,
             "session_revocation_result": result},
            now,
        )
        closed_cases.add(row["case_id"])
        closed += 1
    return closed
