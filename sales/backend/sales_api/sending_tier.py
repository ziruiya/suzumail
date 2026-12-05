"""发信冷启动三档台账（SALES-07-B，契约 §H）。

档位与数值（§H 冻结，L3＝M-12 原值）：

| 档 | 账龄 | 日 | 时 | 单封收件人 | 每分钟持续 | 突发 |
|----|------|----|----|-----------|-----------|------|
| L1 | 0–7 天 | 50 | 20 | 20 | 5 | 20 |
| L2 | 8–30 天 | 200 | 50 | 50 | 10 | 50 |
| L3 | 31 天起 | 500 | 100 | 50 | 20 | 50 |

边界（如实声明）：数值配额自 SALES-08 R2 起由邮件服务器在提交
受理点逐账户执法——档位经 permissions 的 enabledPermissions 标记
（suzuTierL2 / suzuTierL3，无标记＝L1，suzuTierExempt＝豁免）传达，
服务器按冻结表计量扣减（见 crates/common/src/send_quota.rs）。本
模块负责**台账与升档闸门**、标记的远端同步（TIER_SYNC op，纪律
同 enforcement），以及风险阻断态经 enforcement 以来源 TIER 落
emailSend 禁用。

升档闸门（§H）：账龄达标＋账户 ACTIVE＋无未处理滥用/盗用/异常
退信投诉/中继警告（risk_status='OK'）＋无 manual_hold。阻断不降
档，只停升档并禁用发信；解除后从原档位继续累计。

内部账户（account_kind='INTERNAL'）不套用冷启动（§H 内部账户
单列）：不评估、不阻断。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
import time

from . import enforcement
from .db import immediate, parse_iso, utc_iso

TIERS = {
    "L1": {"min_age_days": 0, "daily": 50, "hourly": 20,
           "per_message_recipients": 20, "per_minute_sustained": 5,
           "burst": 20},
    "L2": {"min_age_days": 7, "daily": 200, "hourly": 50,
           "per_message_recipients": 50, "per_minute_sustained": 10,
           "burst": 50},
    "L3": {"min_age_days": 30, "daily": 500, "hourly": 100,
           "per_message_recipients": 50, "per_minute_sustained": 20,
           "burst": 50},
}
TIER_ORDER = ("L1", "L2", "L3")

SEND_PERMISSION = "emailSend"


def is_commercial_account(account) -> bool:
    """§H 内部账户单列的判定闸门：非 COMMERCIAL 一律不套冷启动/
    限购/自动封停。列缺失（旧行）按 COMMERCIAL 处理。"""
    try:
        kind = account["account_kind"]
    except (KeyError, IndexError):
        kind = None
    return (kind or "COMMERCIAL") == "COMMERCIAL"


def tier_for_age(age: timedelta) -> str:
    chosen = "L1"
    for name in TIER_ORDER:
        if age >= timedelta(days=TIERS[name]["min_age_days"]):
            chosen = name
    return chosen


def _next_eligible(created_at: datetime, current_tier: str,
                   now: datetime) -> str | None:
    idx = TIER_ORDER.index(current_tier)
    if idx + 1 >= len(TIER_ORDER):
        return None
    nxt = TIER_ORDER[idx + 1]
    return utc_iso(created_at + timedelta(days=TIERS[nxt]["min_age_days"]))


def _audit(conn, event_type: str, account_id: str, detail: dict, now) -> None:
    from . import remote_ops

    remote_ops.audit(conn, "sending_tier", event_type, account_id, detail, now)


def evaluate_account(conn, account_id: str, now: datetime) -> str:
    """纯台账评估：升档/阻断计数。返回 promoted/blocked/steady/skipped。"""
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    if account is None or account["status"] == "DELETED":
        return "skipped"
    if not is_commercial_account(account):
        return "skipped"
    created_at = parse_iso(account["created_at"])
    desired = tier_for_age(now - created_at)
    current = account["sending_tier"]
    blocked = account["risk_status"] == "BLOCKED" or bool(account["manual_hold"])
    next_eligible = _next_eligible(
        created_at, max(current, desired, key=TIER_ORDER.index), now)
    with immediate(conn):
        if next_eligible != account["next_eligible_at"]:
            conn.execute(
                "UPDATE mail_accounts SET next_eligible_at=? WHERE id=?",
                (next_eligible, account_id))
        if TIER_ORDER.index(desired) > TIER_ORDER.index(current):
            if blocked:
                return "blocked"
            if account["status"] != "ACTIVE":
                return "steady"
            conn.execute(
                "UPDATE mail_accounts SET sending_tier=?, "
                "tier_entered_at=?, tier_change_reason=?, updated_at=? "
                "WHERE id=?",
                (desired, utc_iso(now),
                 f"AGE_{TIERS[desired]['min_age_days']}D", utc_iso(now),
                 account_id))
            _audit(conn, "TIER_PROMOTED", account_id,
                   {"from": current, "to": desired}, now)
            return "promoted"
    return "blocked" if blocked else "steady"


def sync_account_block(conn, client, account, now, *,
                       executor: str = "sending_tier") -> str:
    """风险阻断态 → 远端 emailSend 禁用（来源 TIER，与 lifecycle /
    ABUSE 隔离）。非商业账户不落。

    TIER 的需求只按**自己的**来源计算（M-02/M-04 并集口径）：
    本来源事件来源（中继警告/退信激增等）未清或人工冻结在册才
    要求禁用；ABUSE_CASE:* 是 ABUSE 的需求，不许按聚合
    risk_status 冒领——否则案件 LIFT 后 TIER 会把已结束的案件
    限制继续当自己的需求维持下去，永远解不掉。"""
    if not is_commercial_account(account):
        return "SKIPPED"
    own_sources = [
        key for key in active_risk_sources(conn, account["id"])
        if not key.startswith("ABUSE_CASE:")]
    blocked = bool(own_sources) or bool(account["manual_hold"])
    desired = {SEND_PERMISSION} if blocked else set()
    return enforcement.apply_source_restrictions(
        conn, client, account, enforcement.SOURCE_TIER, desired, False,
        now, executor=executor)


def _source_key_for(reason: str) -> str:
    """风险来源键：案件类按案件逐个独立（ABUSE_CASE:<case_id>），
    其余按事件类别（RELAY_WARNING / BOUNCE_SPIKE 等）。"""
    if reason.startswith("ABUSE_CASE:"):
        return reason
    return reason.split(":", 1)[0]


def active_risk_sources(conn, account_id: str) -> list[str]:
    """当前未清的风险来源键（独立保存，M-04）：risk_status 是这组
    来源的卷积——任一来源未清，账户就仍是 BLOCKED。"""
    return [row["source_key"] for row in conn.execute(
        "SELECT source_key FROM account_risk_sources WHERE account_id=? "
        "AND cleared_at IS NULL ORDER BY source_key", (account_id,))]


def record_risk_event(conn, account_id: str, reason: str, now, *,
                      source_key: str | None = None) -> None:
    """风险事件登记：来源独立落账＋置 BLOCKED（阻断升档＋驱动发信
    禁用），不降档。登记一个来源不清其他来源（M-04）。"""
    key = source_key or _source_key_for(reason)
    with immediate(conn):
        conn.execute(
            "INSERT INTO account_risk_sources (account_id, source_key, "
            "reason, created_at, cleared_at, cleared_by) VALUES "
            "(?, ?, ?, ?, NULL, NULL) ON CONFLICT(account_id, source_key) "
            "DO UPDATE SET reason=excluded.reason, "
            "created_at=excluded.created_at, cleared_at=NULL, "
            "cleared_by=NULL",
            (account_id, key, reason, utc_iso(now)))
        conn.execute(
            "UPDATE mail_accounts SET risk_status='BLOCKED', "
            "last_abuse_at=?, tier_change_reason=?, updated_at=? "
            "WHERE id=?", (utc_iso(now), reason, utc_iso(now), account_id))
        _audit(conn, "TIER_RISK_BLOCKED", account_id,
               {"reason": reason, "source_key": key}, now)


def clear_risk_block(conn, account_id: str, *, actor: str, reason: str,
                     now, source_key: str | None = None) -> None:
    """解除风险阻断：只清 source_key 指定的单一来源（M-04——一个
    案件 LIFT 不得顺带清掉独立的中继警告/退信来源）。

    R3 / M-04-R1：source_key=None 的旧「全清」口径已封闭——它
    可以无差别清掉仍有效的 ABUSE 案件来源，使风险账本与案件
    状态互相矛盾。现口径：不给 source_key 时只清非案件来源
    （TIER 风险事件），ABUSE_CASE:* 来源一律保全、只能经案件
    LIFT 裁决清除；案件来源仍在时账户保持 BLOCKED。逐来源解
    除仍按 source_key 逐个调用、逐个留痕。全部来源清完才置
    OK，仍有未清来源时保持 BLOCKED 并留部分解除审计。"""
    with immediate(conn):
        if source_key:
            conn.execute(
                "UPDATE account_risk_sources SET cleared_at=?, "
                "cleared_by=? WHERE account_id=? AND source_key=? "
                "AND cleared_at IS NULL",
                (utc_iso(now), actor, account_id, source_key))
        else:
            conn.execute(
                "UPDATE account_risk_sources SET cleared_at=?, "
                "cleared_by=? WHERE account_id=? AND "
                "source_key NOT LIKE 'ABUSE_CASE:%' AND "
                "cleared_at IS NULL",
                (utc_iso(now), actor, account_id))
        remaining = active_risk_sources(conn, account_id)
        if remaining:
            _audit(conn, "TIER_RISK_SOURCE_CLEARED", account_id,
                   {"actor": actor, "reason": reason,
                    "source_key": source_key, "remaining": remaining}, now)
            return
        conn.execute(
            "UPDATE mail_accounts SET risk_status='OK', "
            "tier_change_reason=?, updated_at=? WHERE id=?",
            (reason, utc_iso(now), account_id))
        _audit(conn, "TIER_RISK_CLEARED", account_id,
               {"actor": actor, "reason": reason,
                "source_key": source_key}, now)


def set_manual_hold(conn, account_id: str, hold: bool, *, actor: str,
                    reason: str, now) -> None:
    with immediate(conn):
        conn.execute(
            "UPDATE mail_accounts SET manual_hold=?, "
            "tier_change_reason=?, updated_at=? WHERE id=?",
            (1 if hold else 0, reason, utc_iso(now), account_id))
        _audit(conn, "TIER_MANUAL_HOLD" if hold else "TIER_MANUAL_HOLD_LIFTED",
               account_id, {"actor": actor, "reason": reason}, now)


# ---------------------------------------------------------------------------
# SALES-08 R2 (D-1): server-side tier enforcement markers.
#
# The numeric quotas are enforced by the mail server itself at the
# submission acceptance point (crates/common/src/send_quota.rs): the
# server resolves the account tier from permission markers in the
# account's enabledPermissions -- no marker means L1 (every new
# account is limited from its first delivery), suzuTierL2 / suzuTierL3
# raise the tier, suzuTierExempt exempts INTERNAL/operator accounts.
# This module owns the COMMERCIAL side of that contract: whenever the
# ledger tier changes (promotion), the marker set on the remote
# principal must converge to it. The sync runs through the same
# remote_ops discipline as enforcement (claim -> plan persisted ->
# write -> readback verify -> DONE; failures classified FAILED only
# when provably nothing was written, otherwise UNKNOWN and parked for
# the reconcile path). Tier sync touches ONLY the two tier markers in
# enabledPermissions: disabledPermissions (ABUSE / lifecycle / admin
# restrictions) and every other enabled permission are preserved
# byte-for-byte, so a promotion can never lift an existing block.
# The exempt marker is operator-granted (ops channel) and is never
# written or removed by this sync.

TIER_PERMISSIONS = {"L2": "suzuTierL2", "L3": "suzuTierL3"}
EXEMPT_PERMISSION = "suzuTierExempt"
TIER_MARKERS = frozenset(TIER_PERMISSIONS.values())


def tier_of_permissions(permissions) -> str:
    """Resolve the commercial tier from a permissions object.

    Highest marker wins; no marker is L1. The exempt marker is not a
    commercial tier and is ignored here (server-side it takes
    precedence over every tier)."""
    permissions = permissions or {}
    enabled = permissions.get("enabledPermissions") or {}
    if enabled.get("suzuTierL3"):
        return "L3"
    if enabled.get("suzuTierL2"):
        return "L2"
    return "L1"


def tier_permissions_after(permissions, tier: str) -> dict:
    """The permissions object with ONLY the tier markers changed.

    enabledPermissions: tier markers are replaced by exactly the
    target tier's marker (L1 removes both); every other entry --
    including the exempt marker -- is preserved. disabledPermissions
    and any other fields are preserved untouched."""
    permissions = permissions or {}
    enabled = {
        name: on
        for name, on in (permissions.get("enabledPermissions") or {}).items()
        if name not in TIER_MARKERS
    }
    marker = TIER_PERMISSIONS.get(tier)
    if marker is not None:
        enabled[marker] = True
    ptype = permissions.get("@type") or "Inherit"
    if ptype == "Inherit" and (enabled or permissions.get("disabledPermissions")):
        ptype = "Merge"
    after = dict(permissions)
    after["@type"] = ptype
    after["enabledPermissions"] = enabled
    return after


def _elapsed_tick(started: float, tick: datetime) -> datetime:
    """The caller's tick advanced by the real time elapsed since
    `started` (a time.monotonic() reading).

    R3 / SALES-08 M-03: lease checks around a remote call must see
    the time that actually passed *during* the call. Reusing the
    entry tick verbatim cannot observe the lease expiring mid-call;
    substituting the raw wall clock would break the caller's clock
    domain (leases are anchored to the tick). Advancing the tick by
    the measured elapsed time keeps one clock domain and makes
    mid-call expiry visible."""
    return tick + timedelta(seconds=time.monotonic() - started)


def _tier_ref(account_id: str, target: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"TIER|{target}".encode()).hexdigest()[:12]
    return f"TIER_SYNC:{account_id}:{target}:{digest}"


def sync_account_tier(conn, client, account, now, *,
                      executor: str = "sending_tier",
                      domain: str = "nopei.com") -> str:
    """Converge the remote tier markers to the ledger tier.

    Returns APPLIED / NOOP / WAIT / UNKNOWN / FAILED / SKIPPED.
    INTERNAL accounts are SKIPPED: their exemption is operator-granted
    and this sync never writes it. Raises nothing for remote errors --
    they are classified onto the op, mirroring enforcement."""
    from . import remote_ops
    from .lifecycle import _check_principal
    from .stalwart_client import StalwartError, StalwartUnavailable

    if (account["account_kind"] or "COMMERCIAL") != "COMMERCIAL":
        return "SKIPPED"
    account_id = account["id"]
    pid = account["stalwart_principal_id"]
    target = account["sending_tier"]
    address = f"{account['normalized_address']}@{domain}"
    ref = _tier_ref(account_id, target)
    detail: dict = {"pid": pid, "address": address, "target": target}
    op = remote_ops.claim(conn, account_id, "TIER_SYNC", ref, executor,
                          now, detail)
    if op is None:
        return "WAIT"
    _sync_started = time.monotonic()
    plan = None
    writes_started = False
    try:
        remote = _check_principal(client, pid, address)
        before = remote.get("permissions") or {}
        after = tier_permissions_after(before, target)
        if after == before:
            remote_ops.update(conn, op, "DONE", now, detail={
                **detail, "noop": True,
                "permissions_before": before, "permissions_after": after})
            return "NOOP"
        plan = {"permissions_before": before, "permissions_after": after,
                "target": target}
        op = remote_ops.update(conn, op, "RUNNING", now,
                               detail={**detail, "plan": plan})
        if not remote_ops.owns(conn, op, _elapsed_tick(_sync_started, now)):
            raise remote_ops.LostExecution()
        writes_started = True
        client.set_account_permissions(pid, after)
        if not remote_ops.owns(conn, op, _elapsed_tick(_sync_started, now)):
            raise remote_ops.LostExecution()
        readback = _check_principal(client, pid, address)
        rb = readback.get("permissions") or {}
        if (tier_of_permissions(rb) != target
                or (rb.get("disabledPermissions") or {})
                != (before.get("disabledPermissions") or {})):
            raise StalwartError(
                "TIER_SYNC 读回与计划不符（档位或禁用集漂移）")
        # R4 / SALES-08 M-03 (tail only): the readback itself is a
        # remote call, so the lease can expire *during* it. Re-verify
        # execution ownership once more after the readback, before
        # DONE is written — losing it here must not close the op.
        if not remote_ops.owns(conn, op, _elapsed_tick(_sync_started, now)):
            raise remote_ops.LostExecution()
        remote_ops.update(conn, op, "DONE", now, detail={
            **detail, "plan": plan,
            "permissions_before": before, "permissions_after": rb})
        _audit(conn, "TIER_SYNCED", account_id,
               {"from": tier_of_permissions(before), "to": target}, now)
        return "APPLIED"
    except remote_ops.LostExecution:
        return "WAIT"
    except Exception as exc:  # noqa: BLE001 - classified onto the op
        unavailable = isinstance(exc, StalwartUnavailable)
        unknown = plan is not None or writes_started or unavailable
        state = "UNKNOWN" if unknown else "FAILED"
        try:
            remote_ops.update(conn, op, state, now, detail={
                **detail, "plan": plan,
                "error": f"{type(exc).__name__}: {exc}"[:500]})
        except Exception:  # noqa: BLE001 - op row may be gone
            pass
        _audit(conn, "TIER_SYNC_" + state, account_id,
               {"target": target, "error": str(exc)[:300]}, now)
        return state


def reconcile_tier_op(conn, client, op, now) -> str:
    """Reconcile a TIER_SYNC op whose write outcome is uncertain.

    Mirrors enforcement.reconcile_enforce_op: a target-state readback
    is recorded as evidence and the op parks in MANUAL -- convergence
    to DONE happens only through resolve_remote_op with a registered
    termination record. An unchanged remote with an expired lease and
    no plan returns INTENT (safe retry); a changed-but-off-target
    remote parks in MANUAL."""
    from . import remote_ops
    from .lifecycle import _check_principal

    detail = json.loads(op["detail_json"])
    plan = detail.get("plan")
    expired = op["lease_expires_at"] <= utc_iso(now)
    if op["state"] == "RUNNING" and not expired:
        return "WAIT"
    try:
        if plan:
            remote = _check_principal(client, detail["pid"],
                                      detail["address"])
            rb = remote.get("permissions") or {}
            before = plan["permissions_before"] or {}
            reached = (
                tier_of_permissions(rb) == plan["target"]
                and (rb.get("disabledPermissions") or {})
                == (before.get("disabledPermissions") or {}))
            if reached:
                if not plan.get("target_observed_at"):
                    observed_plan = dict(plan)
                    observed_plan["target_observed_at"] = utc_iso(now)
                    observed_detail = {**detail, "plan": observed_plan}
                    remote_ops.update(conn, op, "MANUAL", now,
                                      detail=observed_detail)
                    _audit(conn, "REMOTE_OP_TARGET_OBSERVED", op["id"],
                           {"kind": "TIER_SYNC",
                            "target": plan["target"]}, now)
                return "MANUAL"
            unchanged = rb == before
            if unchanged:
                if op["state"] != "UNKNOWN":
                    remote_ops.update(conn, op, "UNKNOWN", now)
                _audit(conn, "REMOTE_OP_UNKNOWN", op["id"],
                       {"reason": "TIER_SYNC_OUTCOME_UNOBSERVED"}, now)
                return "WAIT"
            remote_ops.update(conn, op, "MANUAL", now)
            _audit(conn, "REMOTE_OP_MANUAL", op["id"],
                   {"reason": "TIER_SYNC_OUTCOME_UNCERTAIN"}, now)
            return "MANUAL"
    except Exception:  # noqa: BLE001 - read failure keeps the op parked
        if op["state"] in ("PENDING", "RUNNING") and expired:
            remote_ops.update(conn, op, "UNKNOWN", now)
        return "WAIT"
    # No plan persisted: the write provably never started.
    if expired:
        remote_ops.update(conn, op, "INTENT", now)
        return "INTENT"
    return "WAIT"
