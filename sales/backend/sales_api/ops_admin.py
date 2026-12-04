"""运营管理最小接口（SALES-07-D，契约 §H/§J）。

不做新前端页（UI_REVIEW 按 J-X2 另行登记）：本模块是运营动作的
唯一程序入口，全部动作落 audit_events（actor/event_type/
subject_ref/detail_json），detail 脱敏——不含密码、哈希、令牌、
支付凭据。

四组能力：
1. 风控阈值读/改（risk LIMIT_DEFAULTS 冻结集；改动经
   capacity.set_config 落值＋审计旧值/新值/生效时间）；
2. 封停案件列表/裁决（转 abuse 模块状态机原语）；
3. 人工提额（quota_grants 台账＋账户/订阅配额同步＋Stalwart
   实际配额写入读回，M-06）；
4. **生产人工退款台账**：讯虎通道无 API 退款（sales-d08 实证），
   生产退款由运营在通道后台人工执行后回系统登记——登记绑定
   具体退款单（金额/类别核对）并以外部退款凭证为证据（凭证
   防重）走 payments.adjudicate_refund(CONFIRMED_REFUNDED)
   唯一收敛入口（订单/权益卷积与 Telegram E4 随之触发）。此
   口径同时供 DEPLOY 契约附件「退款人工 SOP」引用。
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime

from . import abuse, capacity, lifecycle, remote_ops
from . import orders as orders_mod, payments, risk
from .db import immediate, utc_iso
from .stalwart_client import StalwartError, StalwartUnavailable

MAX_THRESHOLD = 10_000_000


def _audit_event(conn, actor: str, event_type: str, subject_ref: str,
                 detail: dict, now: datetime) -> None:
    import json as _json

    conn.execute(
        "INSERT INTO audit_events (id, actor, event_type, subject_ref, "
        "detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, actor, event_type, subject_ref,
         _json.dumps(detail, ensure_ascii=False, sort_keys=True),
         utc_iso(now)))


# ------------------------------------------------------------ 阈值

def get_thresholds(conn) -> dict[str, int]:
    return risk.get_limits(conn)


def set_threshold(conn, key: str, value: int, *, actor: str,
                  now: datetime) -> dict:
    if key not in risk.LIMIT_DEFAULTS:
        raise ValueError(f"未知风控阈值：{key}")
    if not isinstance(value, int) or not (1 <= value <= MAX_THRESHOLD):
        raise ValueError("阈值须为 1..10000000 的整数")
    old = risk.get_limit(conn, key)
    with immediate(conn):
        capacity.set_config(conn, key, str(value))
        _audit_event(conn, actor, "RISK_THRESHOLD_CHANGED", key,
                     {"old": old, "new": value, "effective_at": utc_iso(now)},
                     now)
    return {"key": key, "old": old, "new": value}


# ------------------------------------------------------------ 案件

def list_abuse_cases(conn, *, status: str | None = None,
                     account_id: str | None = None) -> list[dict]:
    return abuse.list_cases(conn, status=status, account_id=account_id)


def decide_abuse_case(conn, case_id: str, decision: str, *,
                      decided_by: str, reason: str, now: datetime) -> None:
    abuse.decide_case(conn, case_id, decision, decided_by=decided_by,
                      reason=reason, now=now)
    with immediate(conn):
        _audit_event(conn, decided_by, "ABUSE_CASE_DECIDED_OPS", case_id,
                     {"decision": decision, "reason": reason}, now)


# ------------------------------------------------------------ 提额

def register_quota_grant(conn, account_id: str, extra_bytes: int, *,
                         actor: str, reason: str, now: datetime,
                         client=None, disk=None, inputs=None) -> dict:
    """人工提额登记（M-06）：提额是一个完整业务动作，不是改一个
    字段——同一事务内落 quota_grants 台账、同步 mail_accounts 与
    当前订阅（权益账本）的 quota_bytes；Stalwart 实际配额由
    apply_quota_grant 写入并读回核验后才置 APPLIED。给 client 时
    登记后立即尝试应用；不给 client（或远端失败）时台账停在
    PENDING_REMOTE/FAILED，返回值如实标注，绝不冒称提额完成。
    容量承诺侧由 committed 快照实时汇总 mail_accounts.quota_bytes
    （committed.py 口径），台账落定即同步计入。

    R3 / M-06-R1：正提额（extra_bytes>0）在承诺增加**之前**必须
    过容量硬门——调用方须提供与销售准入同一套的 disk 探针与
    admission inputs，本函数在登记事务内先跑
    capacity.admission_check（增量即 delta）再落任何账；未提供
    输入或硬门未过一律拒绝登记（fail-closed），不重演 R2「只把
    新增容量计入承诺汇总、从不查硬门」。负调整（回收配额）不
    增加承诺，免硬门。"""
    if extra_bytes == 0:
        raise ValueError("提额字节数不得为 0")
    if extra_bytes > 0 and (disk is None or inputs is None):
        raise ValueError(
            "正提额必须提供容量准入输入（disk/inputs），拒绝在未过"
            "容量硬门时登记承诺增加（R3 / M-06-R1）")
    grant_id = uuid.uuid4().hex
    with immediate(conn):
        row = conn.execute(
            "SELECT quota_bytes FROM mail_accounts WHERE id=?",
            (account_id,)).fetchone()
        if row is None:
            raise ValueError("账户不存在")
        old_quota = int(row["quota_bytes"])
        new_quota = old_quota + int(extra_bytes)
        if new_quota < 0:
            raise ValueError("调整后配额不得为负")
        if extra_bytes > 0:
            gate = capacity.admission_check(
                conn, int(extra_bytes), disk, inputs, now)
            if not gate.admitted:
                raise ValueError(f"容量硬门未通过，拒绝登记提额：{gate.reason}")
        conn.execute(
            "INSERT INTO quota_grants (id, account_id, delta_bytes, "
            "old_quota_bytes, new_quota_bytes, actor, reason, status, "
            "created_at, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?, "
            "'PENDING_REMOTE', ?, NULL)",
            (grant_id, account_id, int(extra_bytes), old_quota,
             new_quota, actor, reason, utc_iso(now)))
        conn.execute(
            "UPDATE mail_accounts SET quota_bytes=?, updated_at=? "
            "WHERE id=?", (new_quota, utc_iso(now), account_id))
        # 权益账本同步：当前订阅的 quota_bytes 与账户一致（续租/
        # 开通均以订阅/订单口径核对配额，单改账户行会账实不符）。
        sub = conn.execute(
            "SELECT id FROM subscriptions WHERE account_id=? AND "
            "lifecycle_status<>'DELETED' ORDER BY created_at DESC, "
            "rowid DESC LIMIT 1", (account_id,)).fetchone()
        if sub is not None:
            conn.execute(
                "UPDATE subscriptions SET quota_bytes=? WHERE id=?",
                (new_quota, sub["id"]))
        _audit_event(conn, actor, "QUOTA_GRANTED", account_id,
                     {"grant_id": grant_id, "old": old_quota,
                      "new": new_quota, "delta": int(extra_bytes),
                      "reason": reason, "status": "PENDING_REMOTE"},
                     now)
    result = {"account_id": account_id, "quota_bytes": new_quota,
              "grant_id": grant_id, "status": "PENDING_REMOTE"}
    if client is not None:
        result = apply_quota_grant(conn, client, grant_id, now)
    return result


def apply_quota_grant(conn, client, grant_id: str,
                      now: datetime) -> dict:
    """提额远端应用：写 Stalwart 实际配额并读回核验，一致才
    APPLIED；写前失败落 FAILED＋审计，台账不冒称完成，可由运
    营修复后重跑本函数；写已发出而结果不确定时进 UNKNOWN 保
    护态（台账保持 PENDING_REMOTE、op 不释放），按
    reconcile/resolve 纪律收敛（R4 / M06，见函数内注）。

    R3 / M-06-R1 安全执行（针对 R2 反例：旧提额 A 重试覆盖已生效
    的新提额 B）：①账户级串行化——执行全程持有 remote_ops 的
    账户互斥 claim（QUOTA_GRANT），与生命周期/执法等一切远端写
    互斥，账户上有其他 op 在途时本次不执行、台账保持
    PENDING_REMOTE；②主体验证——写前经
    lifecycle._check_principal 核对远端主体地址与账户一致，写后
    读回再核；③过时计划检查——claim 内先复核账户当前配额仍等
    于本提额目标（register 同步维护的最新有效目标），不等即本
    计划已被更新的提额取代：落 SUPERSEDED、绝不把旧目标写回远
    端。每次重跑都重新过这三关，远端结果不确定（FAILED）后的
    重放同样受过时检查约束，不会无条件重演旧计划。"""
    grant = conn.execute(
        "SELECT * FROM quota_grants WHERE id=?", (grant_id,)).fetchone()
    if grant is None:
        raise ValueError("提额台账不存在")
    if grant["status"] == "APPLIED":
        return {"account_id": grant["account_id"],
                "quota_bytes": int(grant["new_quota_bytes"]),
                "grant_id": grant_id, "status": "APPLIED"}
    if grant["status"] == "SUPERSEDED":
        return {"account_id": grant["account_id"],
                "quota_bytes": int(grant["new_quota_bytes"]),
                "grant_id": grant_id, "status": "SUPERSEDED"}
    account = conn.execute(
        "SELECT stalwart_principal_id, normalized_address, quota_bytes "
        "FROM mail_accounts WHERE id=?",
        (grant["account_id"],)).fetchone()
    if account is None:
        raise ValueError("账户不存在")
    pid = account["stalwart_principal_id"]
    address = f"{account['normalized_address']}@nopei.com"
    target = int(grant["new_quota_bytes"])
    op = remote_ops.claim(
        conn, grant["account_id"], "QUOTA_GRANT", grant_id,
        grant["actor"], now,
        {"grant_id": grant_id, "target_quota_bytes": target,
         "pid": pid, "address": address})
    if op is None:
        return {"account_id": grant["account_id"],
                "quota_bytes": target, "grant_id": grant_id,
                "status": "PENDING_REMOTE",
                "reason": "REMOTE_OP_IN_FLIGHT"}
    # R4 / M06_QUOTA_UNCERTAIN_EXECUTION：QUOTA_GRANT 继承
    # ENFORCE 同一套执行安全纪律（R3 只做了串行化/主体验证/过时
    # 检查，异常路径仍是旧口径：任何远端异常一律 FAILED＋op 无
    # 条件 DONE——写已发出而结果未知的提额被冒判失败、账户保护
    # 随之释放，迟到落地的旧写可覆盖更新的提额，SUPERSEDED 检
    # 查拦不住已在途的请求）。本轮补齐四件：
    # ①写前 plan：写前远端配额读数与目标先落 op detail 持久化，
    #   远端写只在 plan 落盘后发出（resolve 的 APPLIED/
    #   NOT_APPLIED 双重验证以此为据）；
    # ②真实时间所有权复核：plan 提交后、写前、收尾前均以
    #   _worker_time 的实际经过时间调 remote_ops.owns 复核执行
    #   权，失去执行权立即中止（LostExecution 上抛）；
    # ③UNKNOWN 保护：plan 已提交或写已发出后的异常（含读回不
    #   一致）一律 UNKNOWN——op 留在账户互斥集内、台账保持
    #   PENDING_REMOTE，绝不 FAILED＋DONE 释放保护；
    # ④证据收敛：UNKNOWN 的出口只有 reconcile 观察停 MANUAL、
    #   再由 lifecycle.resolve_remote_op 以终止记录＋新鲜读回
    #   双重验证裁决（APPLIED 时同事务收敛台账为 APPLIED）。
    # 写前失败（主体核验/读数在 plan 提交前失败）维持 FAILED：
    # 无写发出，结果确定，保护可释放。
    started = time.monotonic()
    plan_committed = False
    writes_started = False
    status, detail = "APPLIED", {}
    try:
        fresh = conn.execute(
            "SELECT quota_bytes FROM mail_accounts WHERE id=?",
            (grant["account_id"],)).fetchone()
        if int(fresh["quota_bytes"]) != target:
            status = "SUPERSEDED"
            detail = {"account_quota_bytes": int(fresh["quota_bytes"]),
                      "expected": target}
        else:
            remote = lifecycle._check_principal(client, pid, address)
            quota_before = client.disk_quota_of(remote)
            plan = {"grant_id": grant_id,
                    "quota_before": quota_before,
                    "quota_after": target}
            op = remote_ops.update(
                conn, op, "RUNNING",
                lifecycle._worker_time(now, started),
                {"grant_id": grant_id, "target_quota_bytes": target,
                 "pid": pid, "address": address, "plan": plan})
            plan_committed = True
            if not remote_ops.owns(
                    conn, op, lifecycle._worker_time(now, started)):
                raise remote_ops.LostExecution()
            writes_started = True
            client.set_disk_quota(pid, target)
            remote = lifecycle._check_principal(client, pid, address)
            actual = client.disk_quota_of(remote)
            if actual != target:
                raise StalwartError("提额读回不一致")
    except remote_ops.LostExecution:
        raise
    except Exception as exc:  # 分类口径与 ENFORCE 一致（见上方注）
        if (plan_committed or writes_started
                or isinstance(exc, StalwartUnavailable)):
            tick = lifecycle._worker_time(now, started)
            with immediate(conn):
                try:
                    remote_ops.update(conn, op, "UNKNOWN", tick)
                except remote_ops.LostExecution:
                    pass
                _audit_event(
                    conn, grant["actor"], "QUOTA_GRANT_UNKNOWN",
                    grant["account_id"],
                    {"grant_id": grant_id, "quota_bytes": target,
                     "reason": type(exc).__name__}, tick)
            return {"account_id": grant["account_id"],
                    "quota_bytes": target, "grant_id": grant_id,
                    "status": "UNKNOWN",
                    "reason": "REMOTE_OUTCOME_UNCERTAIN"}
        status = "FAILED"
        detail = {"error": type(exc).__name__}
    with immediate(conn):
        conn.execute(
            "UPDATE quota_grants SET status=?, applied_at=? WHERE id=?",
            (status, utc_iso(now) if status == "APPLIED" else None,
             grant_id))
        _audit_event(conn, grant["actor"], "QUOTA_GRANT_" + status,
                     grant["account_id"],
                     {"grant_id": grant_id, "quota_bytes": target,
                      **detail}, now)
        remote_ops.update(conn, op, "DONE", now)
    return {"account_id": grant["account_id"], "quota_bytes": target,
            "grant_id": grant_id, "status": status}


def reconcile_quota_grant_op(conn, client, op, now):
    """QUOTA_GRANT 版 reconcile（与 enforcement.reconcile_enforce_op
    同语义，lifecycle.reconcile_remote_ops 按 op_kind 分发至此）：
    达标只记观察并停 MANUAL（不自动收敛）、无 plan 且租约过期才
    回 INTENT 重试、远端未变保持 UNKNOWN、其余不确定进 MANUAL。
    最终收敛只经 resolve_remote_op 的证据门（终止记录＋新鲜读
    回双重验证，APPLIED 时同事务收敛提额台账）。"""
    detail = json.loads(op["detail_json"])
    plan = detail.get("plan")
    expired = op["lease_expires_at"] <= utc_iso(now)
    if op["state"] == "RUNNING" and not expired:
        return "WAIT"
    try:
        if plan:
            remote = lifecycle._check_principal(
                client, detail["pid"], detail["address"])
            actual = client.disk_quota_of(remote)
            if actual == plan["quota_after"]:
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
                            {"reason":
                             "TARGET_REACHED_TERMINATION_UNPROVEN",
                             "grant_id": detail.get("grant_id")}, now)
                return "MANUAL"
            unchanged = actual == plan["quota_before"]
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
                             {"reason": "QUOTA_OUTCOME_UNOBSERVED"}, now)
            return "WAIT"
        remote_ops.update(conn, op, "MANUAL", now)
        remote_ops.audit(conn, op["executor"], "REMOTE_OP_MANUAL",
                         op["id"],
                         {"reason": "QUOTA_OUTCOME_UNCERTAIN"}, now)
    return "MANUAL"


# ------------------------------------------------------------ 人工退款台账

def register_manual_refund(conn, order_no: str, *, actor: str,
                           external_ref: str, amount_minor: int,
                           reason_category: str, now: datetime,
                           refund_id: str | None = None) -> dict:
    """登记一笔已在通道侧人工执行完毕的生产退款并收敛系统状态。

    external_ref＝通道后台退款记录引用（必填，作为裁决证据）；
    reason_category 限必退四类（MUST_REFUND_CATEGORIES）。

    绑定纪律（M-06）：登记必须落到**具体退款单**——给 refund_id
    时核验其属于本单、处于 MANUAL_REVIEW、且金额与类别与本次
    登记逐项一致；不给时，待裁决退款单恰一条才可自动绑定（同
    样核对金额/类别），多条必须显式指定，绝不「取最早一条」
    含糊收敛。凭证防重：同一 external_ref 已在任一裁决中作为
    证据使用过的，一律拒绝再登记（一个通道退款凭证只证明一笔
    退款）。没有待裁决单时才新建台账行——两条路径都只经
    adjudicate_refund 一个收敛入口，不另开状态迁移。
    """
    if not external_ref or not external_ref.strip():
        raise ValueError("人工退款登记必须附通道退款凭证引用")
    if amount_minor <= 0:
        raise ValueError("退款金额必须为正")
    if reason_category not in payments.MUST_REFUND_CATEGORIES:
        raise ValueError(f"非法退款类别：{reason_category}")
    # R3 / M-06-R2：凭证防重与资金裁决原子绑定——凭证已用查询、
    # 目标退款单选择、台账新建（无待裁决单时）与 adjudicate_refund
    # 裁决收敛全部在同一个外层 immediate 事务内完成（内层原语的
    # immediate 可重入）。R2 是查凭证→选单→建行→裁决分属多个事
    # 务：两个并发登记可同时查到凭证未用、再分别裁决不同退款
    # 单。本事务以 BEGIN IMMEDIATE 写锁串行化，后到者在事务内
    # 读到先到者已提交的裁决记录，凭证占用与裁决不可分。
    with immediate(conn):
        order = orders_mod.get_order(conn, order_no)
        if order is None:
            raise ValueError("订单不存在")
        used = conn.execute(
            "SELECT refund_id FROM refund_adjudications WHERE "
            "evidence_ref=? LIMIT 1", (external_ref,)).fetchone()
        if used is not None:
            raise ValueError(
                "外部退款凭证已被使用，拒绝重复登记（凭证防重）")
        candidates = conn.execute(
            "SELECT * FROM refunds WHERE order_no=? AND "
            "refund_status='MANUAL_REVIEW' ORDER BY created_at",
            (order_no,)).fetchall()
        target = None
        if refund_id is not None:
            target = next(
                (r for r in candidates if r["id"] == refund_id), None)
            if target is None:
                raise ValueError(
                    "指定退款单不存在、不属于本订单或不在人工复核中")
        elif len(candidates) > 1:
            raise ValueError(
                "本订单有多条待裁决退款单，必须以 refund_id 显式指定"
                "登记目标，拒绝含糊绑定")
        elif len(candidates) == 1:
            target = candidates[0]
        if target is not None:
            if int(target["amount_minor"]) != int(amount_minor):
                raise ValueError(
                    "登记金额与目标退款单金额不一致，拒绝绑定")
            if target["reason_category"] != reason_category:
                raise ValueError(
                    "登记类别与目标退款单类别不一致，拒绝绑定")
            refund_id = target["id"]
        else:
            refund_id = payments._create_refund_row(
                conn, order=order, kind="ENTITLEMENT",
                reason_category=reason_category,
                amount_minor=amount_minor, requested_by=actor, now=now,
                status="MANUAL_REVIEW",
                decision_reason="生产人工退款登记（讯虎无 API 退款）："
                                "通道侧已执行，待裁决收敛")
        result = payments.adjudicate_refund(
            conn, refund_id, outcome="CONFIRMED_REFUNDED",
            evidence_ref=external_ref, operator_id=actor, now=now,
            note="生产人工退款（通道后台执行）登记收敛")
        _audit_event(conn, actor, "MANUAL_REFUND_REGISTERED", order_no,
                     {"refund_id": refund_id, "amount_minor": amount_minor,
                      "reason_category": reason_category,
                      "external_ref": external_ref}, now)
    return result
