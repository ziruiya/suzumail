"""封停状态机＋案件（SALES-07-C，契约 §H）。

状态机（mail_accounts.abuse_status，与订阅/生命周期状态分开）：
ACTIVE → SEND_RESTRICTED → SECURITY_LOCKED / ABUSE_SUSPENDED
       → TERMINATION_PENDING → TERMINATED。

- SEND_RESTRICTED：只禁 emailSend（发垃圾/退信率异常先行限制）；
- ABUSE_SUSPENDED / SECURITY_LOCKED / TERMINATION_PENDING：全集
  限制（复用 lifecycle.SUSPENDED_PERMISSIONS 口径）；其中
  SECURITY_LOCKED（盗用嫌疑）与 TERMINATION_PENDING 另加主凭据
  冻结（等同服务器侧冻结标记）；
- TERMINATED：删除执行完成后的终态（由 mark_terminated 落定，
  删除本身走既有 deletion 机器，不在本模块）。

执法经 enforcement 来源 ABUSE 落远端，与 lifecycle / TIER 隔离：
封停不改订阅状态、不延长租期、不删数据；未裁决案件一直保持
限制。案件打开同时登记冷启动风险阻断（与开案同事务，§H 升档
闸门）；风险来源按案件独立保存（M-04）——本案 LIFT 只清本案
来源，全部来源清完才解除阻断；UPHOLD 是已裁决但限制持续生效
的独立维度，计入 effective_scope。

申诉通道（§H）：已验证恢复邮箱的运营流程（非新页面）——运营在
ops_admin 侧登记申诉与裁决，本模块只提供状态机原语。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from . import enforcement, lifecycle, remote_ops, sending_tier
from .db import immediate, utc_iso

TRIGGER_TYPES = frozenset({
    "RELAY_WARNING", "BOUNCE_COMPLAINT", "ABUSE_REPORT",
    "TAKEOVER_SUSPECT", "MANUAL",
})
SEVERITIES = frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"})
SCOPES = (
    "NONE", "SEND_RESTRICTED", "ABUSE_SUSPENDED", "SECURITY_LOCKED",
    "TERMINATION_PENDING", "TERMINATED",
)
_SCOPE_RANK = {name: idx for idx, name in enumerate(SCOPES)}
SCOPE_PERMISSIONS = {
    "NONE": frozenset(),
    "SEND_RESTRICTED": frozenset({"emailSend"}),
    "ABUSE_SUSPENDED": lifecycle.SUSPENDED_PERMISSIONS,
    "SECURITY_LOCKED": lifecycle.SUSPENDED_PERMISSIONS,
    "TERMINATION_PENDING": lifecycle.SUSPENDED_PERMISSIONS,
    "TERMINATED": lifecycle.SUSPENDED_PERMISSIONS,
}
SCOPE_FREEZE = {
    "NONE": False, "SEND_RESTRICTED": False, "ABUSE_SUSPENDED": False,
    "SECURITY_LOCKED": True, "TERMINATION_PENDING": True,
    "TERMINATED": True,
}
REVIEW_DEADLINE_HOURS = 24  # §H：限制后 24 小时内复核


def _audit(conn, event_type, account_id, detail, now):
    remote_ops.audit(conn, "abuse", event_type, account_id, detail, now)


def open_case(conn, account_id: str, trigger_type: str, evidence_ref: str,
              severity: str, scope: str, now: datetime, *,
              actor: str = "system") -> str:
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"未知 trigger_type: {trigger_type}")
    if severity not in SEVERITIES:
        raise ValueError(f"未知 severity: {severity}")
    if scope not in SCOPES:
        raise ValueError(f"未知 restriction_scope: {scope}")
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        raise ValueError("账户不存在")
    if not sending_tier.is_commercial_account(account):
        raise ValueError("内部账户不套用自动封停（§H 内部账户单列）")
    case_id = "ABC" + uuid.uuid4().hex[:20].upper()
    restricted = scope != "NONE"
    with immediate(conn):
        conn.execute(
            "INSERT INTO abuse_cases (case_id, account_id, trigger_type, "
            "evidence_ref, severity, case_status, restriction_scope, "
            "restricted_at, review_deadline, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)",
            (case_id, account_id, trigger_type, evidence_ref, severity,
             scope, utc_iso(now) if restricted else None,
             utc_iso(now + timedelta(hours=REVIEW_DEADLINE_HOURS))
             if restricted else None,
             utc_iso(now), utc_iso(now)))
        if restricted:
            # 账户状态 ACTIVE 不在 scope 集合内，按 NONE（0）计；
            # TERMINATED 在集合内为最高位，不会被新案件降级。
            current_rank = _SCOPE_RANK.get(account["abuse_status"], 0)
            if _SCOPE_RANK[scope] > current_rank:
                conn.execute(
                    "UPDATE mail_accounts SET abuse_status=?, "
                    "updated_at=? WHERE id=?",
                    (scope, utc_iso(now), account_id))
        _audit(conn, "ABUSE_CASE_OPENED", account_id,
               {"case_id": case_id, "trigger": trigger_type,
                "severity": severity, "scope": scope, "actor": actor}, now)
        # 未处理滥用事件阻断冷启动升档（§H 闸门）——与开案同一
        # 事务（M-04）：案件落账而风险登记失败的半成品状态不存在。
        sending_tier.record_risk_event(
            conn, account_id, f"ABUSE_CASE:{case_id}", now,
            source_key=f"ABUSE_CASE:{case_id}")
    return case_id


def effective_scope(conn, account_id: str) -> str:
    account = conn.execute(
        "SELECT abuse_status FROM mail_accounts WHERE id=?",
        (account_id,)).fetchone()
    if account is not None and account["abuse_status"] == "TERMINATED":
        return "TERMINATED"
    # 「案件是否已裁决」与「限制是否仍生效」是两个维度（M-04）：
    # UPHOLD 是已裁决但限制持续生效，必须计入有效范围；只数 OPEN
    # 会让 UPHOLD 在下一次同步时被错误解除。
    rows = conn.execute(
        "SELECT restriction_scope FROM abuse_cases WHERE account_id=? "
        "AND (case_status='OPEN' OR (case_status='DECIDED' "
        "AND decision='UPHOLD'))", (account_id,)).fetchall()
    scope = "NONE"
    for row in rows:
        if _SCOPE_RANK[row["restriction_scope"]] > _SCOPE_RANK[scope]:
            scope = row["restriction_scope"]
    return scope


def apply_account_state(conn, client, account_id: str, now: datetime, *,
                        executor: str = "abuse") -> str:
    """把账户当前有效封停范围落到远端（来源 ABUSE）。"""
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None:
        return "SKIPPED"
    scope = effective_scope(conn, account_id)
    with immediate(conn):
        target_status = "ACTIVE" if scope == "NONE" else scope
        if account["abuse_status"] != target_status:
            conn.execute(
                "UPDATE mail_accounts SET abuse_status=?, updated_at=? "
                "WHERE id=?", (target_status, utc_iso(now), account_id))
    return enforcement.apply_source_restrictions(
        conn, client, account, enforcement.SOURCE_ABUSE,
        set(SCOPE_PERMISSIONS[scope]), SCOPE_FREEZE[scope], now,
        executor=executor)


def decide_case(conn, case_id: str, decision: str, *, decided_by: str,
                reason: str, now: datetime) -> None:
    """裁决：LIFT 解除本案限制 / UPHOLD 维持 / TERMINATE 转终止待办。

    R3 / M-04-R1：①LIFT 的案件状态更新与本案风险来源清除在同一
    事务内落定（R2 是裁决先提交、清风险在事务外——两步之间崩溃
    即出现「案件已解除但风险账本仍阻断」的矛盾态）；②UPHOLD 不
    是终局：已裁决 UPHOLD 的案件可经本入口复核改判（LIFT /
    TERMINATE），复核同样走完整裁决路径并留痕，避免 UPHOLD 后
    没有合法解除入口、运营只能绕过状态机。"""
    if decision not in ("LIFT", "UPHOLD", "TERMINATE"):
        raise ValueError(f"未知 decision: {decision}")
    case = conn.execute(
        "SELECT * FROM abuse_cases WHERE case_id=?", (case_id,)).fetchone()
    if case is None:
        raise ValueError("案件不存在或已裁决")
    redecision = (
        case["case_status"] == "DECIDED" and case["decision"] == "UPHOLD")
    if case["case_status"] != "OPEN" and not redecision:
        raise ValueError("案件不存在或已裁决")
    if redecision and decision == "UPHOLD":
        raise ValueError("UPHOLD 复核只许改判 LIFT 或 TERMINATE")
    account_id = case["account_id"]
    with immediate(conn):
        conn.execute(
            "UPDATE abuse_cases SET case_status='DECIDED', decision=?, "
            "decision_reason=?, decided_by=?, resolved_at=?, "
            "updated_at=? WHERE case_id=?",
            (decision, reason, decided_by, utc_iso(now), utc_iso(now),
             case_id))
        if decision == "TERMINATE":
            conn.execute(
                "UPDATE mail_accounts SET abuse_status="
                "'TERMINATION_PENDING', updated_at=? WHERE id=?",
                (utc_iso(now), account_id))
            # 终止待办以一条系统案件保持有效范围（原案已裁决关闭）
            conn.execute(
                "INSERT INTO abuse_cases (case_id, account_id, "
                "trigger_type, evidence_ref, severity, case_status, "
                "restriction_scope, restricted_at, review_deadline, "
                "created_at, updated_at) VALUES (?, ?, 'MANUAL', ?, "
                "'CRITICAL', 'OPEN', 'TERMINATION_PENDING', ?, ?, ?, ?)",
                ("ABC" + uuid.uuid4().hex[:20].upper(), account_id,
                 f"TERMINATE_FROM:{case_id}", utc_iso(now),
                 utc_iso(now + timedelta(hours=REVIEW_DEADLINE_HOURS)),
                 utc_iso(now), utc_iso(now)))
        _audit(conn, "ABUSE_CASE_DECIDED", account_id,
               {"case_id": case_id, "decision": decision,
                "by": decided_by, "reason": reason,
                "redecision": redecision,
                "previous_decision": case["decision"] if redecision else None},
               now)
        if decision == "LIFT":
            # 只清本案自己的风险来源（M-04），且与上方裁决落账同
            # 一事务（R3 / M-04-R1）：独立的中继警告、异常退信等
            # 来源不因一案 LIFT 被顺带解除；全部来源清完时
            # clear_risk_block 才把 risk_status 置 OK。
            sending_tier.clear_risk_block(
                conn, account_id, actor=decided_by,
                reason=f"ABUSE_LIFTED:{case_id}", now=now,
                source_key=f"ABUSE_CASE:{case_id}")


def mark_terminated(conn, account_id: str, *, actor: str, now: datetime) -> None:
    """删除执行完成后落终态（删除本身走既有 deletion 机器）。"""
    with immediate(conn):
        conn.execute(
            "UPDATE mail_accounts SET abuse_status='TERMINATED', "
            "updated_at=? WHERE id=?", (utc_iso(now), account_id))
        conn.execute(
            "UPDATE abuse_cases SET case_status='CLOSED', resolved_at=?, "
            "updated_at=? WHERE account_id=? AND case_status='OPEN'",
            (utc_iso(now), utc_iso(now), account_id))
        _audit(conn, "ABUSE_TERMINATED", account_id, {"actor": actor}, now)


def list_cases(conn, *, status: str | None = None,
               account_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM abuse_cases"
    clauses, params = [], []
    if status is not None:
        clauses.append("case_status=?")
        params.append(status)
    if account_id is not None:
        clauses.append("account_id=?")
        params.append(account_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at, case_id"
    return [dict(row) for row in conn.execute(sql, params)]
