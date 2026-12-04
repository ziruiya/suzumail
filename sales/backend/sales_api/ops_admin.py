"""运营管理最小接口（SALES-07-D，契约 §H/§J）。

不做新前端页（UI_REVIEW 按 J-X2 另行登记）：本模块是运营动作的
唯一程序入口，全部动作落 audit_events（actor/event_type/
subject_ref/detail_json），detail 脱敏——不含密码、哈希、令牌、
支付凭据。

四组能力：
1. 风控阈值读/改（risk LIMIT_DEFAULTS 冻结集；改动经
   capacity.set_config 落值＋审计旧值/新值/生效时间）；
2. 封停案件列表/裁决（转 abuse 模块状态机原语）；
3. 人工提额登记（quota_bytes 调整＋审计）；
4. **生产人工退款台账**：讯虎通道无 API 退款（sales-d08 实证），
   生产退款由运营在通道后台人工执行后回系统登记——登记即创建
   MANUAL_REVIEW 退款行并以外部退款凭证为证据走
   payments.adjudicate_refund(CONFIRMED_REFUNDED) 唯一收敛入口
   （订单/权益卷积与 Telegram E4 随之触发）。此口径同时供 DEPLOY
   契约附件「退款人工 SOP」引用。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from . import abuse, capacity, orders as orders_mod, payments, risk
from .db import immediate, utc_iso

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
                         actor: str, reason: str, now: datetime) -> dict:
    if extra_bytes == 0:
        raise ValueError("提额字节数不得为 0")
    with immediate(conn):
        row = conn.execute(
            "SELECT quota_bytes FROM mail_accounts WHERE id=?",
            (account_id,)).fetchone()
        if row is None:
            raise ValueError("账户不存在")
        new_quota = int(row["quota_bytes"]) + int(extra_bytes)
        if new_quota < 0:
            raise ValueError("调整后配额不得为负")
        conn.execute(
            "UPDATE mail_accounts SET quota_bytes=?, updated_at=? "
            "WHERE id=?", (new_quota, utc_iso(now), account_id))
        _audit_event(conn, actor, "QUOTA_GRANTED", account_id,
                     {"old": int(row["quota_bytes"]), "new": new_quota,
                      "delta": int(extra_bytes), "reason": reason}, now)
    return {"account_id": account_id, "quota_bytes": new_quota}


# ------------------------------------------------------------ 人工退款台账

def register_manual_refund(conn, order_no: str, *, actor: str,
                           external_ref: str, amount_minor: int,
                           reason_category: str, now: datetime) -> dict:
    """登记一笔已在通道侧人工执行完毕的生产退款并收敛系统状态。

    external_ref＝通道后台退款记录引用（必填，作为裁决证据）；
    reason_category 限必退四类（MUST_REFUND_CATEGORIES）。
    已有 MANUAL_REVIEW 退款单时直接裁决收敛；没有时先建
    MANUAL_REVIEW 台账行再裁决——两条路径都只经 adjudicate_refund
    一个收敛入口，不另开状态迁移。
    """
    if not external_ref or not external_ref.strip():
        raise ValueError("人工退款登记必须附通道退款凭证引用")
    if amount_minor <= 0:
        raise ValueError("退款金额必须为正")
    if reason_category not in payments.MUST_REFUND_CATEGORIES:
        raise ValueError(f"非法退款类别：{reason_category}")
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise ValueError("订单不存在")
    existing = conn.execute(
        "SELECT id FROM refunds WHERE order_no=? AND "
        "refund_status='MANUAL_REVIEW' ORDER BY created_at LIMIT 1",
        (order_no,)).fetchone()
    if existing is None:
        with immediate(conn):
            refund_id = payments._create_refund_row(
                conn, order=order, kind="ENTITLEMENT",
                reason_category=reason_category,
                amount_minor=amount_minor, requested_by=actor, now=now,
                status="MANUAL_REVIEW",
                decision_reason="生产人工退款登记（讯虎无 API 退款）："
                                "通道侧已执行，待裁决收敛")
    else:
        refund_id = existing["id"]
    result = payments.adjudicate_refund(
        conn, refund_id, outcome="CONFIRMED_REFUNDED",
        evidence_ref=external_ref, operator_id=actor, now=now,
        note="生产人工退款（通道后台执行）登记收敛")
    with immediate(conn):
        _audit_event(conn, actor, "MANUAL_REFUND_REGISTERED", order_no,
                     {"refund_id": refund_id, "amount_minor": amount_minor,
                      "reason_category": reason_category,
                      "external_ref": external_ref}, now)
    return result
