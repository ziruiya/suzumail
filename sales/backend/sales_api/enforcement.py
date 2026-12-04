"""来源隔离的远端限制执行（SALES-07-B/C 共用）。

TIER（冷启动风险阻断）与 ABUSE（封停）需要在生命周期之外落远端
限制（权限禁用集＋可选的主凭据冻结），但绝不能与 SALES-05/06 的
生命周期限制原语互斗。隔离办法：

- 串行化复用 remote_ops.claim（同账户同时只有一个远端写操作）；
- 本模块在 account_restriction_marks 里只记**本来源**实际落下的
  禁用集与冻结快照；计算目标集时先减掉本来源旧集、再并上新集，
  其余来源（含 lifecycle）的禁用原样保留；
- lifecycle 的计划公式 desired=(current-owned)|required 本来就
  保留「非它拥有」的禁用，故本来源的禁用不会被生命周期恢复
  静默解除；反过来本来源解除时也只动自己的集；
- 主凭据冻结用本来源自己的 expiry 快照恢复；若 lifecycle 侧冻结
  尚未解除（其簿记 freeze 未清），本来源的解冻让位、不写凭据
  过期时间（避免把生命周期冻结一并解掉）。

返回值：'APPLIED' 已落并读回核验 / 'NOOP' 目标与现状一致 /
'WAIT' 账户有其他远端操作在途 / 'FAILED' 远端异常（op 已记
FAILED/UNKNOWN，审计已落）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta

from . import lifecycle, remote_ops
from .db import immediate, parse_iso, utc_iso
from .stalwart_client import StalwartError, StalwartUnavailable

SOURCE_TIER = "TIER"
SOURCE_ABUSE = "ABUSE"


def load_marks(conn, account_id: str, source: str) -> dict:
    row = conn.execute(
        "SELECT * FROM account_restriction_marks WHERE account_id=? "
        "AND source=?", (account_id, source)).fetchone()
    if row is None:
        return {"disabled": set(), "freeze_applied": False,
                "expiry_before": None}
    return {
        "disabled": set(json.loads(row["disabled_json"] or "[]")),
        "freeze_applied": bool(row["freeze_applied"]),
        "expiry_before": row["expiry_before"],
    }


def _save_marks(conn, account_id: str, source: str, marks: dict, now) -> None:
    conn.execute(
        "INSERT INTO account_restriction_marks (account_id, source, "
        "disabled_json, freeze_applied, expiry_before, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(account_id, source) DO "
        "UPDATE SET disabled_json=excluded.disabled_json, "
        "freeze_applied=excluded.freeze_applied, "
        "expiry_before=excluded.expiry_before, "
        "updated_at=excluded.updated_at",
        (account_id, source, json.dumps(sorted(marks["disabled"])),
         1 if marks["freeze_applied"] else 0, marks["expiry_before"],
         utc_iso(now)))


def _password_key(remote: dict) -> str:
    credentials = lifecycle.expiry_credentials(remote.get("credentials") or {})
    return next(
        key for key, cred in credentials.items()
        if cred["@type"] == "Password"
    )


def _lifecycle_freeze_outstanding(conn, account_id: str) -> bool:
    record = lifecycle._restriction_record(conn, account_id)
    return bool(record.get("freeze_applied") or record.get("expiry_before"))


def apply_source_restrictions(
    conn, client, account: dict, source: str, desired: set[str],
    freeze: bool, now: datetime, *, executor: str,
    domain: str = "nopei.com",
) -> str:
    account_id = account["id"]
    pid = account["stalwart_principal_id"]
    address = f"{account['normalized_address']}@{domain}"
    marks = load_marks(conn, account_id, source)
    if set(desired) == marks["disabled"] and freeze == marks["freeze_applied"]:
        return "NOOP"
    digest = hashlib.sha256(
        f"{source}|{sorted(desired)}|{freeze}".encode()).hexdigest()[:12]
    ref = f"{source}:{account_id}:{digest}:{uuid.uuid4().hex[:8]}"
    detail = {"source": source, "desired": sorted(desired), "freeze": freeze}
    op = remote_ops.claim(conn, account_id, "ENFORCE", ref, executor, now, detail)
    if op is None:
        return "WAIT"
    try:
        remote = lifecycle._check_principal(client, pid, address)
        permissions = lifecycle._permissions(remote)
        current = lifecycle._disabled(permissions)
        # 归属计算（来源隔离的核心）：他人已禁用的部分不归我——
        # 我只「拥有」自己期望集里、他人未先行禁用的那部分；解除
        # 时也只撤这部分，且 lifecycle 台账与另一来源声称拥有的
        # 权限一律受保护不撤（防把生命周期 SUSPENDED 的 emailSend
        # 在 TIER 解除时误 lifting）。
        others_remote = current - marks["disabled"]
        other_source = SOURCE_ABUSE if source == SOURCE_TIER else SOURCE_TIER
        protected = set(
            lifecycle._restriction_record(conn, account_id).get("owned") or []
        ) | load_marks(conn, account_id, other_source)["disabled"]
        removable = (marks["disabled"] - set(desired)) - protected
        desired_total = (current - removable) | set(desired)
        owned_after = set(desired) - others_remote
        permission_type = permissions.get("@type") or "Inherit"
        if permission_type == "Inherit" and desired_total:
            permission_type = "Merge"
        if permission_type == "Inherit":
            after = {"@type": "Inherit"}
        else:
            after = {
                **permissions, "@type": permission_type,
                "disabledPermissions": {
                    name: True for name in sorted(desired_total)},
            }
        password_key = _password_key(remote)
        snapshot = lifecycle._expiry_snapshot(remote)
        new_marks = {
            "disabled": owned_after,
            "freeze_applied": marks["freeze_applied"],
            "expiry_before": marks["expiry_before"],
        }
        freeze_write = None  # (key, datetime|None) 待写凭据过期
        if freeze and not marks["freeze_applied"]:
            new_marks["expiry_before"] = snapshot.get(password_key)
            new_marks["freeze_applied"] = True
            freeze_write = (password_key, now - timedelta(seconds=1))
        elif not freeze and marks["freeze_applied"]:
            if _lifecycle_freeze_outstanding(conn, account_id):
                # lifecycle 的冻结还没解除：本来源解冻让位，凭据保持
                # 冻结；本来源标记保留 freeze_applied，待 lifecycle
                # 解除后由下一次 apply 收尾。
                pass
            else:
                original = marks["expiry_before"]
                freeze_write = (
                    password_key, parse_iso(original) if original else None)
                new_marks["freeze_applied"] = False
                new_marks["expiry_before"] = None
        if freeze_write is not None:
            client.set_credentials_expiry_map(pid, {freeze_write[0]: freeze_write[1]})
        if after != permissions:
            client.set_account_permissions(pid, after)
        # 读回核验：本来源目标集必须恰好落位（并集口径），冻结标记
        # 以主凭据已过期为准。
        post = lifecycle._check_principal(client, pid, address)
        post_disabled = lifecycle._disabled(lifecycle._permissions(post))
        if post_disabled != desired_total:
            raise StalwartError("限制读回不一致")
        if new_marks["freeze_applied"]:
            post_snapshot = lifecycle._expiry_snapshot(post)
            current_expiry = post_snapshot.get(password_key)
            if current_expiry is None or parse_iso(current_expiry) > now:
                raise StalwartError("冻结读回未生效")
        with immediate(conn):
            if not remote_ops.owns(conn, op, now):
                raise remote_ops.LostExecution()
            _save_marks(conn, account_id, source, new_marks, now)
            remote_ops.update(conn, op, "DONE", now)
        return "APPLIED"
    except remote_ops.LostExecution:
        raise
    except StalwartError as exc:
        with immediate(conn):
            state = "UNKNOWN" if isinstance(exc, StalwartUnavailable) else "FAILED"
            try:
                remote_ops.update(conn, op, state, now)
            except remote_ops.LostExecution:
                pass
            remote_ops.audit(conn, executor, "REMOTE_OP_" + state,
                             account_id, {"source": source,
                                          "reason": type(exc).__name__}, now)
        return "FAILED"
