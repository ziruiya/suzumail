"""来源隔离的远端限制执行（SALES-07-B/C 共用；R2 按 M-01/M-02 重构）。

TIER（冷启动风险阻断）与 ABUSE（封停）需要在生命周期之外落远端
限制（权限禁用集＋可选的主凭据冻结），且绝不能与 SALES-05/06 的
生命周期限制原语互斗。R1 的两处结构缺陷（R1 裁决 M-01/M-02）：

- marks 只记**增量所有权**（desired 减去他人已落位部分）——双来源
  同禁一个权限时后到来源记空集，先解除的一方会把仍被另一来源
  要求的限制误解掉；
- ENFORCE 操作没有 plan 持久化、最终所有权检查用固定 now、普通
  远端异常一律 FAILED（前一写可能已成功），也没有 UNKNOWN 的
  对账/收敛出口。

R2 口径（与 SALES-06 已签收纪律同一套，不另建弱化路径）：

- marks.disabled 记本来源的**完整需求集**；远端目标集恒为独立
  需求并集：（现状 − 本来源旧需求）∪ 本来源新需求 ∪ lifecycle
  owned ∪ 另一来源需求。任一来源的解除只撤自己的需求，仍被
  其他来源要求的权限原样保留；
- R4 / M-02：远端既存限制（任何销售侧来源施加前已存在、无人
  认领的禁用）记 account_preexisting_restrictions 台账并恒
  并入目标集——来源归属三分：本系统施加的归各来源 marks，
  管理员登记的归 admin_holds，此外的既存禁用归台账；解除只
  动自己名下的那份（见 apply_source_restrictions 内注）；
- 主凭据冻结经 account_freeze_holds 并集台账协调：先冻者登记
  共享的冻前原始过期值，后冻者采纳同一原始值（不许把已冻结值
  当恢复目标）；任一来源解冻时只要还有其他持有者（含 lifecycle
  冻结未清）就让位不写凭据，全部持有者解除后才由最后执行者
  恢复共享原始值；
- 远端写之前先把 plan 持久化进 op detail（写前/目标权限集、
  过期快照、冻结写、marks 前后态、共享原始值），写后读回核验，
  最终所有权检查用实际经过时间（lifecycle._worker_time 同口径）；
- 异常分类：plan 已提交或任一远端写已发出后的异常一律 UNKNOWN
  （不许 FAILED 释放保护），写前失败才是 FAILED；
- UNKNOWN/MANUAL 的 ENFORCE op 与 lifecycle 同一出口：
  reconcile_enforce_op 对账（达标只记观察并停 MANUAL，绝不自动
  收敛），最终由 lifecycle.resolve_remote_op 以终止记录＋新鲜
  读回双重验证裁决，APPLIED 时经 _converge_enforce_resolution
  在同一事务内收敛 marks 与冻结台账。

返回值：'APPLIED' 已落并读回核验 / 'NOOP' 目标与现状一致 /
'WAIT' 账户有其他远端操作在途 / 'UNKNOWN' 远端结果未定（op 已
记 UNKNOWN，保护不释放）/ 'FAILED' 写前失败（op 已记 FAILED，
审计已落）。
"""

from __future__ import annotations

import hashlib
import json
import time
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


# --------------------------------------- 远端既存限制来源台账（R4）

def load_preexisting(conn, account_id: str) -> set:
    """远端既存限制台账（迁移 0032）：在任何销售侧来源施加之前
    就已存在于远端的禁用权限集合。它们不归任何销售侧来源所有，
    任何来源的解除都不许把它们减掉（R3 裁决
    M02_PREEXISTING_RESTRICTION_PROVENANCE：ABUSE 冒领既存的
    emailSend 禁用、结案解除时顺带撤销即此谓）。"""
    row = conn.execute(
        "SELECT disabled_json FROM account_preexisting_restrictions "
        "WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        return set()
    return set(json.loads(row["disabled_json"] or "[]"))


def _save_preexisting(conn, account_id: str, disabled: set, now) -> None:
    conn.execute(
        "INSERT INTO account_preexisting_restrictions (account_id, "
        "disabled_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET "
        "disabled_json=excluded.disabled_json, "
        "updated_at=excluded.updated_at",
        (account_id, json.dumps(sorted(disabled)), utc_iso(now)))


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


# ------------------------------------------------------- 冻结并集台账

def external_freeze_holds(conn, account_id: str) -> list[dict]:
    """ENFORCE 来源的主凭据冻结持有登记（account_freeze_holds）。

    每行＝一个来源仍在要求冻结，original_expiry 是全并集共享的
    冻前原始过期值。lifecycle 计划据此采纳共享原始值并抑制凭据
    恢复写（见 lifecycle._restriction_plan）。"""
    return [dict(row) for row in conn.execute(
        "SELECT * FROM account_freeze_holds WHERE account_id=? "
        "ORDER BY source", (account_id,))]


def _shared_original_expiry(conn, account_id, marks, record, snapshot,
                            password_key):
    """冻前原始过期值的唯一裁定顺序：已有持有行 → lifecycle 冻结
    快照 → 本来源既有 marks → 远端当前值（确未冻结时）。"""
    holds = external_freeze_holds(conn, account_id)
    if holds:
        return holds[0]["original_expiry"]
    if record.get("expiry_before"):
        return record["expiry_before"].get(password_key)
    if marks["expiry_before"] is not None:
        return marks["expiry_before"]
    return snapshot.get(password_key)


def _sync_freeze_hold(conn, account_id, source, original_expiry, now):
    conn.execute(
        "INSERT OR IGNORE INTO account_freeze_holds (account_id, "
        "source, original_expiry, created_at, updated_at) VALUES "
        "(?, ?, ?, ?, ?)",
        (account_id, source, original_expiry, utc_iso(now),
         utc_iso(now)))


def _drop_freeze_hold(conn, account_id, source):
    conn.execute(
        "DELETE FROM account_freeze_holds WHERE account_id=? AND "
        "source=?", (account_id, source))


# ------------------------------------------------------- plan 收敛

def _enforce_reached(remote, plan, now) -> bool:
    """ENFORCE plan 的远端后置条件（resolve/reconcile 共用）：
    权限集恰为目标集，且冻结写已落位（或冻结需求下主凭据已过期）。"""
    observed = lifecycle._permissions(remote)
    desired = plan["permissions_after"]
    if (observed["@type"] != desired["@type"]
            or lifecycle._disabled(observed) != lifecycle._disabled(desired)
            or (observed.get("enabledPermissions") or {})
            != (desired.get("enabledPermissions") or {})):
        return False
    freeze_write = plan.get("freeze_write")
    if freeze_write is not None:
        snapshot = lifecycle._expiry_snapshot(remote)
        return snapshot.get(plan["password_key"]) == freeze_write[1]
    if plan.get("freeze"):
        snapshot = lifecycle._expiry_snapshot(remote)
        current = snapshot.get(plan["password_key"])
        return current is not None and parse_iso(current) <= now
    return True


def _converge_plan(conn, account_id, source, plan, now) -> None:
    """把 plan 的 marks 后态与冻结台账落账（调用方事务内）。"""
    marks_after = plan["marks_after"]
    _save_marks(conn, account_id, source, {
        "disabled": set(marks_after["disabled"]),
        "freeze_applied": bool(marks_after["freeze_applied"]),
        "expiry_before": marks_after["expiry_before"],
    }, now)
    # R4 / M-02：既存限制台账随后态一并收敛；旧 plan（R4 之前落盘
    # 的在途 op）无此键时不动台账，绝不凭缺省值清掉既存归属。
    if plan.get("preexisting_after") is not None:
        _save_preexisting(conn, account_id,
                          set(plan["preexisting_after"]), now)
    if marks_after["freeze_applied"]:
        _sync_freeze_hold(conn, account_id, source,
                          plan.get("hold_after"), now)
    else:
        _drop_freeze_hold(conn, account_id, source)


def _converge_enforce_resolution(conn, op, detail, now) -> None:
    """resolve_remote_op 的 ENFORCE 业务收敛（同事务）：marks 与
    冻结台账收敛到 plan 后态——只关 op 记录不算裁决完成。"""
    _converge_plan(conn, op["account_id"], detail["source"],
                   detail["plan"], now)


# ------------------------------------------------------- 执行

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
        # GPT 全审 M1-14：本地 marks 与期望一致不等于远端仍在执法
        # ——管理员直改服务器、恢复操作或其他远端写入都可能已把
        # 限制撤掉，只看本地台账会让 NOOP 永远不纠偏。返回 NOOP
        # 前先抽验远端：本来源的禁用集仍在远端禁用集之内、且本
        # 来源施加的冻结在远端仍成立（主凭据过期值已落位且已过
        # 期）。抽验不符 → 落入下方完整申领/规划路径按远端现状
        # 重新收敛；抽验本身失败（主体不可达等）异常照常上抛，
        # 由调用方按失败计数，绝不静默当作已执法。
        # 抽验是只读核对，按 pid 直读主体即可：不用
        # _check_principal 的地址断言——那是写路径的所有权守卫，
        # 且其地址由 domain 参数拼成，与若干调用方（如
        # sending_tier.sync_account_block 不传 domain）口径不一，
        # 借它做只读抽验会把域口径差异误报成执法失败。
        remote = client.get_account(pid)
        if remote is not None:
            remote_disabled = lifecycle._disabled(
                lifecycle._permissions(remote))
            if not set(desired) <= remote_disabled:
                pass  # 远端漂移：落入完整路径纠偏
            elif freeze and marks["freeze_applied"]:
                snapshot = lifecycle._expiry_snapshot(remote)
                current = snapshot.get(_password_key(remote))
                if current is not None and parse_iso(current) <= now:
                    return "NOOP"
                # 冻结已不在远端成立：落入完整路径纠偏
            else:
                return "NOOP"
        # remote is None（主体消失）同样落入完整路径，由其
        # _check_principal 给出权威失败口径。
    digest = hashlib.sha256(
        f"{source}|{sorted(desired)}|{freeze}".encode()).hexdigest()[:12]
    ref = f"{source}:{account_id}:{digest}"
    detail = {"source": source, "desired": sorted(desired),
              "freeze": freeze, "pid": pid, "address": address}
    op = remote_ops.claim(conn, account_id, "ENFORCE", ref, executor,
                          now, detail)
    if op is None:
        return "WAIT"
    started = time.monotonic()
    writes_started = False
    plan_committed = False
    try:
        remote = lifecycle._check_principal(client, pid, address)
        permissions = lifecycle._permissions(remote)
        current = lifecycle._disabled(permissions)
        other_source = SOURCE_ABUSE if source == SOURCE_TIER else SOURCE_TIER
        other_marks = load_marks(conn, account_id, other_source)
        record = lifecycle._restriction_record(conn, account_id)
        lifecycle_owned = set(record.get("owned") or [])
        # 目标集＝独立需求并集（M-02）：撤本来源旧需求、并上全部
        # 来源现行需求；远端既有的非需求禁用（管理员独立持有等）
        # 经 current 基底原样保留。
        # R3 / M-02-R1：管理员独立 hold 即使与本来源旧需求同名也
        # 必须显式并入——(current − 本来源旧需求) 会把同名项减掉，
        # 若不并回，本来源解除时就会顺带撤销管理员的独立限制。
        # R4 / M-02（PREEXISTING_RESTRICTION_PROVENANCE）：远端
        # 现状中无人认领的禁用（不在 lifecycle owned、任一来源
        # marks、admin_holds 与既存台账之内）＝既存独立限制——
        # 记入台账并恒并入目标集：本来源的需求增减只动自己的
        # 那份，绝不冒领既存限制、更不许在解除时把它减掉（R3
        # 反例：远端原已禁用 emailSend，ABUSE 随后同禁并记满
        # 需求，结案解除时该权限被减掉）。台账修剪口径：条目既
        # 不在远端现状、也不被任一来源现行需求要求时才移除
        # （外部持有者已自行解除且无人需要，不许凭台账重禁）。
        preexisting = load_preexisting(conn, account_id)
        claimed = (lifecycle_owned | set(other_marks["disabled"])
                   | set(record.get("admin_holds") or [])
                   | set(marks["disabled"]))
        unattributed = current - claimed - preexisting
        demands_now = (set(desired) | lifecycle_owned
                       | set(other_marks["disabled"])
                       | set(record.get("admin_holds") or []))
        preexisting_after = ((preexisting | unattributed)
                             & (current | demands_now))
        desired_total = (
            (current - marks["disabled"]) | set(desired)
            | lifecycle_owned | set(other_marks["disabled"])
            | set(record.get("admin_holds") or [])
            | preexisting_after)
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
            "disabled": set(desired),
            "freeze_applied": marks["freeze_applied"],
            "expiry_before": marks["expiry_before"],
        }
        freeze_write = None  # (key, iso|None) 待写凭据过期
        hold_after = None
        if freeze and not marks["freeze_applied"]:
            shared = _shared_original_expiry(
                conn, account_id, marks, record, snapshot, password_key)
            new_marks["freeze_applied"] = True
            new_marks["expiry_before"] = shared
            hold_after = shared
            freeze_write = (password_key,
                            utc_iso(now - timedelta(seconds=1)))
        elif not freeze and marks["freeze_applied"]:
            others_hold = any(
                hold["source"] != source
                for hold in external_freeze_holds(conn, account_id)
            ) or _lifecycle_freeze_outstanding(conn, account_id)
            if others_hold:
                # 仍有其他持有者要求冻结：本来源的**需求**到此
                # 结束（marks 与 hold 立即收敛），只是凭据恢复写
                # 让位不发——远端冻结由其他持有者的需求继续支撑，
                # 其解除时按共享原始值恢复。若簿记不收敛，残留
                # hold 会反过来阻挡 lifecycle 的正常恢复路径。
                new_marks["freeze_applied"] = False
                new_marks["expiry_before"] = None
            else:
                freeze_write = (password_key, marks["expiry_before"])
                new_marks["freeze_applied"] = False
                new_marks["expiry_before"] = None
        plan = {
            "permissions_before": permissions,
            "permissions_after": after,
            "expiry_before": snapshot,
            "password_key": password_key,
            "desired": sorted(desired),
            "desired_total": sorted(desired_total),
            "freeze": freeze,
            "freeze_write": (list(freeze_write)
                             if freeze_write is not None else None),
            "marks_before": {
                "disabled": sorted(marks["disabled"]),
                "freeze_applied": marks["freeze_applied"],
                "expiry_before": marks["expiry_before"],
            },
            "marks_after": {
                "disabled": sorted(new_marks["disabled"]),
                "freeze_applied": new_marks["freeze_applied"],
                "expiry_before": new_marks["expiry_before"],
            },
            "hold_after": hold_after,
            # R4 / M-02：既存限制台账前后态（收敛与裁决都以此为据）
            "preexisting_before": sorted(preexisting),
            "preexisting_after": sorted(preexisting_after),
        }
        detail = {**detail, "plan": plan}
        # plan 先行持久化：远端写只在 plan 落盘后发出（resolve 的
        # NOT_APPLIED 证明与 APPLIED 后置条件都以此为据）。
        op = remote_ops.update(
            conn, op, "RUNNING", lifecycle._worker_time(now, started),
            detail)
        plan_committed = True
        if freeze_write is not None:
            writes_started = True
            client.set_credentials_expiry_map(
                pid, {freeze_write[0]: (parse_iso(freeze_write[1])
                                        if freeze_write[1] else None)})
            if after != permissions:
                # R3 / M-01-R1：两次连续远端写之间必须复核执行权
                # （代次＋租约仍有效）——第一项写返回后执行权可能
                # 已被接管/过期，最终收敛时的检查替代不了写前
                # 保护；失去执行权立即中止，绝不发出第二项写。
                if not remote_ops.owns(
                        conn, op, lifecycle._worker_time(now, started)):
                    raise remote_ops.LostExecution()
        if after != permissions:
            writes_started = True
            client.set_account_permissions(pid, after)
        post = lifecycle._check_principal(client, pid, address)
        if not _enforce_reached(
                post, plan, lifecycle._worker_time(now, started)):
            raise StalwartError("限制读回不一致")
        with immediate(conn):
            tick = lifecycle._worker_time(now, started)
            if not remote_ops.owns(conn, op, tick):
                raise remote_ops.LostExecution()
            _converge_plan(conn, account_id, source, plan, tick)
            remote_ops.update(conn, op, "DONE", tick)
        return "APPLIED"
    except remote_ops.LostExecution:
        raise
    except StalwartError as exc:
        # R3 / M-01-R2：分类直接以 plan 是否已提交为准（plan 已落盘
        # 即意味着远端写序列已获授权、结果可能已部分生效），不再
        # 只看 writes_started/异常类型推断；状态更新用实际执行
        # 时间（_worker_time），不用固定 now。
        tick = lifecycle._worker_time(now, started)
        with immediate(conn):
            # plan 已提交或任一写已发出 → 结果未定，UNKNOWN 不释放；
            # 只有写前失败（读回/校验在写之前）才 FAILED。
            state = ("UNKNOWN" if (plan_committed or writes_started
                                   or isinstance(exc, StalwartUnavailable))
                     else "FAILED")
            try:
                remote_ops.update(conn, op, state, tick)
            except remote_ops.LostExecution:
                pass
            remote_ops.audit(conn, executor, "REMOTE_OP_" + state,
                             account_id, {"source": source,
                                          "reason": type(exc).__name__}, tick)
        return state


def reconcile_enforce_op(conn, client, op, now):
    """ENFORCE 版 reconcile（与 lifecycle.reconcile_remote_ops 同
    语义）：达标只记观察并停 MANUAL（不自动收敛）、无 plan 且租约
    过期才回 INTENT 重试、远端未变保持 UNKNOWN、其余不确定进
    MANUAL。最终收敛只经 resolve_remote_op 的证据门。"""
    detail = json.loads(op["detail_json"])
    plan = detail.get("plan")
    expired = op["lease_expires_at"] <= utc_iso(now)
    if op["state"] == "RUNNING" and not expired:
        return "WAIT"
    try:
        if plan:
            remote = lifecycle._check_principal(
                client, detail["pid"], detail["address"])
            if _enforce_reached(remote, plan, now):
                if not plan.get("target_observed_at"):
                    observed_plan = dict(plan)
                    observed_plan["target_observed_at"] = utc_iso(now)
                    observed_detail = {**detail, "plan": observed_plan}
                    with immediate(conn):
                        remote_ops.update(conn, op, "MANUAL", now,
                                          observed_detail)
                        remote_ops.audit(
                            conn, op["executor"],
                            "REMOTE_OP_TARGET_OBSERVED", op["id"],
                            {"reason": "TARGET_REACHED_TERMINATION_UNPROVEN",
                             "source": detail.get("source")}, now)
                return "MANUAL"
            unchanged = (
                lifecycle._permissions(remote) == plan["permissions_before"]
                and (plan["expiry_before"] is None
                     or lifecycle._expiry_snapshot(remote)
                     == plan["expiry_before"]))
        else:
            unchanged = True  # plan 未落盘前不会有远端写
    except (StalwartError, ValueError, TypeError):
        unchanged = False
    if not expired:
        return "WAIT"
    if plan is None:
        with immediate(conn):
            remote_ops.update(conn, op, "INTENT", now, detail)
        return "RETRY"
    if op["state"] == "MANUAL":
        return "MANUAL"
    with immediate(conn):
        if unchanged:
            if op["state"] != "UNKNOWN":
                remote_ops.update(conn, op, "UNKNOWN", now)
            remote_ops.audit(conn, op["executor"], "REMOTE_OP_UNKNOWN",
                             op["id"],
                             {"reason": "ENFORCE_OUTCOME_UNOBSERVED"}, now)
            return "WAIT"
        remote_ops.update(conn, op, "MANUAL", now)
        remote_ops.audit(conn, op["executor"], "REMOTE_OP_MANUAL",
                         op["id"],
                         {"reason": "ENFORCE_OUTCOME_UNCERTAIN"}, now)
    return "MANUAL"
