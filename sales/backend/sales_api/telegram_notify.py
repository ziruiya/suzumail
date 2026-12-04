"""SuzuMail 售卖站 Telegram 运营通知（SALES-07，备工骨架）。

规格正本：research/telegram-notify-spec-20261203.md；冻结接口见
research/sales07-prep-20261203.md。本模块只含两个新职责，均为旁路：

1. 入队：enqueue_ops_event() 在调用方业务事务内同事务插入一行
   kind='OPS_TELEGRAM' 的 notification_outbox（与业务落定原子一致）。
   幂等：行 id 由 (kind, order_no, event) 确定性派生，重复入队
   INSERT OR IGNORE，不产生第二行；迁移 0025 的 dedupe_key 列＋
   部分唯一索引为第二层保险（dedupe_key 存同一派生值，口径不变）。
2. 分发：dispatch_telegram_outbox() 独立领取 kind='OPS_TELEGRAM'
   的 PENDING 行（claim 协议与 verification.dispatch_outbox 同构：
   claimed_at/claim_id＋条件回写＋崩溃回收），渲染文案后调注入的
   sender 发送。任何发送故障只影响 outbox 行状态，绝不冒泡回滚
   业务主链（分发器与业务进程请求路径隔离）。

凭据纪律：bot token 与 owner chat_id 只从部署环境变量读取
（SUZUMAIL_TG_BOT_TOKEN / SUZUMAIL_TG_OWNER_CHAT_ID），不进仓库、
不进数据库、不进日志；日志与异常信息不得包含 token。

退避（规格 §6）：1 分钟 → 5 分钟 → 30 分钟 → 2 小时 → 6 小时，
最多 5 次尝试；Telegram 429 带 retry_after 时按其顺延。下次可发
时刻存正式列 next_attempt_at（迁移 0025，UTC ISO）；骨架期曾存
payload._dispatch 的历史行由分发器读时回退兼容，写只写正式列。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from .db import immediate, parse_iso, utc_iso

KIND = "OPS_TELEGRAM"
RECIPIENT = "telegram:owner"
DOMAIN = "nopei.com"
JST = timezone(timedelta(hours=9))

EVENT_PAID = "PAID"
EVENT_PROVISIONED = "PROVISIONED"          # payload.renewal=True 表示续租
EVENT_MANUAL_REVIEW = "MANUAL_REVIEW"
EVENT_REFUNDED = "REFUNDED"                 # payload.partial=True 表示部分退款
EVENTS = {EVENT_PAID, EVENT_PROVISIONED, EVENT_MANUAL_REVIEW, EVENT_REFUNDED}

MAX_ATTEMPTS = 5
BACKOFF_SECONDS = [60, 300, 1800, 7200, 21600]  # 第 n 次失败后等待（n 从 1 计）
CLAIM_STALE_SECONDS = 600  # 与 verification 领取回收口径同量级


class TelegramError(Exception):
    """发送失败。retry_after 为 Telegram 429 给出的顺延秒数（可空）。"""

    def __init__(self, message: str = "", retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class TelegramConfig:
    def __init__(self, bot_token: str, owner_chat_id: str):
        if not bot_token or not owner_chat_id:
            raise ValueError("Telegram 配置缺失（token/chat_id 必须由部署环境注入）")
        self.bot_token = bot_token
        self.owner_chat_id = owner_chat_id

    @classmethod
    def from_env(cls, env: dict | None = None) -> "TelegramConfig":
        env = os.environ if env is None else env
        return cls(env.get("SUZUMAIL_TG_BOT_TOKEN", ""), env.get("SUZUMAIL_TG_OWNER_CHAT_ID", ""))


# ---------------------------------------------------------------- 入队

def _row_id(order_no: str, event: str, event_ref: str | None = None) -> str:
    base = f"{KIND}|{order_no}|{event}"
    if event_ref:
        # 事件身份下沉到业务记录级（M-07）：如 E4 按退款单逐笔
        # 通知——同一订单多笔退款各有自己的通知身份，不再被
        # (订单, 事件) 级去重吞掉后续（含最终）退款通知。
        base = f"{base}|{event_ref}"
    return hashlib.sha256(base.encode()).hexdigest()


def enqueue_ops_event(
    conn: sqlite3.Connection,
    *,
    event: str,
    order_no: str,
    address_local: str,
    at: datetime,
    amount_minor: int | None = None,
    duration_months: int | None = None,
    expires_on: str | None = None,
    reason: str | None = None,
    renewal: bool = False,
    partial: bool = False,
    event_ref: str | None = None,
) -> bool:
    """在调用方事务内入队一条运营通知；返回 True 表示新入队。

    必须在 immediate() 事务内调用（与业务状态落定同事务）。同一
    (订单号, 事件[, event_ref]) 重复调用返回 False 且不产生
    第二行。event_ref 给出时通知身份细化到该业务记录（如退款
    单 id）：同订单同事件的不同记录各入一条，同一记录的重放
    仍被确定性 id 挡住。
    """
    if event not in EVENTS:
        raise ValueError(f"未知运营事件: {event}")
    payload = {
        "event": event,
        "order_no": order_no,
        "address": f"{address_local}@{DOMAIN}",
        "amount_minor": amount_minor,
        "duration_months": duration_months,
        "expires_on": expires_on,
        "reason": reason,
        "renewal": renewal,
        "partial": partial,
        "event_ref": event_ref,
        "at": utc_iso(at),
    }
    row_id = _row_id(order_no, event, event_ref)
    cur = conn.execute(
        "INSERT OR IGNORE INTO notification_outbox (id, kind, recipient, "
        "payload_json, status, attempts, created_at, dedupe_key) VALUES "
        "(?, ?, ?, ?, 'PENDING', 0, ?, ?)",
        (row_id, KIND, RECIPIENT, json.dumps(payload, ensure_ascii=False),
         utc_iso(at), row_id),
    )
    return cur.rowcount == 1


# ---------------------------------------------------------------- 渲染

def _fmt_money(amount_minor: int | None) -> str:
    if amount_minor is None:
        return ""
    return f"¥{amount_minor / 100:,.2f}"


def _fmt_jst(utc_text: str) -> str:
    return parse_iso(utc_text).astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def render_message(payload: dict) -> str:
    """按规格 §4 渲染四类文案（简体中文、JST、订单全号）。"""
    event = payload["event"]
    order_no = payload["order_no"]
    address = payload["address"]
    when = _fmt_jst(payload["at"])
    if event == EVENT_PAID:
        lines = ["💴 SuzuMail 新订单已付款", f"订单：{order_no}", f"地址：{address}"]
        money = _fmt_money(payload.get("amount_minor"))
        if money:
            term = payload.get("duration_months")
            suffix = f"（租期 {term} 个月）" if term else ""
            lines.append(f"金额：{money}{suffix}")
        lines.append(f"时间：{when}")
        return "\n".join(lines)
    if event == EVENT_PROVISIONED:
        title = "✅ SuzuMail 续租开通成功" if payload.get("renewal") else "✅ SuzuMail 开通成功"
        lines = [title, f"订单：{order_no}", f"地址：{address}"]
        if payload.get("expires_on"):
            lines.append(f"到期：{payload['expires_on']}")
        lines.append(f"时间：{when}")
        return "\n".join(lines)
    if event == EVENT_MANUAL_REVIEW:
        lines = [
            "⚠️ SuzuMail 开通异常 · 已转人工",
            f"订单：{order_no}",
            f"地址：{address}",
            f"原因：{payload.get('reason') or '未注明'}",
            "动作：已进入退款审核队列，请到管理面处理",
            f"时间：{when}",
        ]
        return "\n".join(lines)
    if event == EVENT_REFUNDED:
        money = _fmt_money(payload.get("amount_minor"))
        note = f"（部分退款 {money}）" if payload.get("partial") and money else " 已原路退回"
        lines = ["↩️ SuzuMail 退款完成", f"订单：{order_no}", f"地址：{address}"]
        if payload.get("partial"):
            lines.append(f"金额：{money}（部分退款）")
        elif money:
            lines.append(f"金额：{money} 已原路退回")
        lines.append(f"时间：{when}")
        return "\n".join(lines)
    raise ValueError(f"未知运营事件: {event}")


# ---------------------------------------------------------------- 分发

def _real_now() -> datetime:
    return datetime.now(timezone.utc)


def _recover_stale_claims(conn: sqlite3.Connection, now: datetime) -> None:
    cutoff = utc_iso(now - timedelta(seconds=CLAIM_STALE_SECONDS))
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='PENDING', claimed_at=NULL, "
            "claim_id=NULL WHERE kind=? AND status='SENDING' AND "
            "(claimed_at IS NULL OR claimed_at<=?)",
            (KIND, cutoff),
        )


def _next_attempt(row: dict, payload: dict) -> datetime | None:
    """下次可发时刻：正式列优先；骨架期历史行回退 payload._dispatch。"""
    raw = row.get("next_attempt_at")
    if not raw:
        raw = (payload.get("_dispatch") or {}).get("next_attempt_at")
    return parse_iso(raw) if raw else None


def dispatch_telegram_outbox(conn: sqlite3.Connection, sender, now: datetime | None = None, clock=None) -> dict:
    """领取并发送 OPS_TELEGRAM 待发行的分发器（独立进程/独立 tick 调用）。

    sender 签名：sender(text: str) -> None（chat_id 由 sender 工厂
    闭包绑定配置，dispatcher 不接触 chat_id），失败抛 TelegramError
    （可带 retry_after）或任意异常（按普通失败退避）。
    本函数不抛业务异常：发送失败只落 outbox 行状态。返回计数
    {sent, failed, deferred, skipped}。
    """
    if clock is not None:
        tick = clock
    elif now is not None:
        tick = lambda: now
    else:
        tick = _real_now
    _recover_stale_claims(conn, tick())
    stats = {"sent": 0, "failed": 0, "deferred": 0, "skipped": 0}
    refs = conn.execute(
        "SELECT id FROM notification_outbox WHERE kind=? AND status='PENDING' "
        "ORDER BY created_at",
        (KIND,),
    ).fetchall()
    for ref in refs:
        claim_id = uuid.uuid4().hex
        with immediate(conn):
            cur = conn.execute(
                "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
                "claim_id=? WHERE id=? AND status='PENDING'",
                (utc_iso(tick()), claim_id, ref["id"]),
            )
            if cur.rowcount != 1:
                stats["skipped"] += 1
                continue
            row = dict(conn.execute(
                "SELECT * FROM notification_outbox WHERE id=?", (ref["id"],)
            ).fetchone())
        payload = json.loads(row["payload_json"])
        due = _next_attempt(row, payload)
        if due is not None and due > tick():
            with immediate(conn):
                conn.execute(
                    "UPDATE notification_outbox SET status='PENDING', "
                    "claimed_at=NULL, claim_id=NULL WHERE id=? AND "
                    "status='SENDING' AND claim_id=?",
                    (row["id"], claim_id),
                )
            stats["deferred"] += 1
            continue
        try:
            sender(render_message(payload))
        except Exception as exc:  # 旁路：任何发送异常都不冒泡
            attempts = int(row["attempts"]) + 1
            terminal = attempts >= MAX_ATTEMPTS
            retry_after = getattr(exc, "retry_after", None)
            wait = retry_after if retry_after else BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
            payload["_dispatch"] = {"last_error": type(exc).__name__}
            with immediate(conn):
                conn.execute(
                    "UPDATE notification_outbox SET attempts=?, status=?, "
                    "payload_json=?, next_attempt_at=?, claimed_at=NULL, "
                    "claim_id=NULL WHERE id=? "
                    "AND status='SENDING' AND claim_id=?",
                    (attempts, "FAILED" if terminal else "PENDING",
                     json.dumps(payload, ensure_ascii=False),
                     None if terminal else utc_iso(tick() + timedelta(seconds=wait)),
                     row["id"], claim_id),
                )
            stats["failed"] += 1
            continue
        with immediate(conn):
            conn.execute(
                "UPDATE notification_outbox SET status='SENT', sent_at=?, "
                "claimed_at=NULL, claim_id=NULL WHERE id=? AND status='SENDING' "
                "AND claim_id=?",
                (utc_iso(tick()), row["id"], claim_id),
            )
        stats["sent"] += 1
    return stats


# ---------------------------------------------------------------- 真实发送器

def make_http_sender(config: TelegramConfig, opener=None, timeout: float = 10.0):
    """构造调 Bot API sendMessage 的 sender（chat_id 由配置闭包绑定）。

    token 只出现在请求 URL 中，绝不写入日志/异常文本；HTTP 错误与
    Telegram ok=false 一律转 TelegramError（429 透传 retry_after）。
    """
    open_fn = opener or urllib.request.urlopen
    url = f"https://api.telegram.org/bot{config.bot_token}/sendMessage"

    def _send(text: str) -> None:
        body = json.dumps({"chat_id": config.owner_chat_id, "text": text}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with open_fn(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
        except Exception as exc:
            retry_after = None
            resp_obj = getattr(exc, "read", None)
            if resp_obj is not None:
                try:
                    data = json.loads(exc.read().decode())
                    retry_after = (data.get("parameters") or {}).get("retry_after")
                except Exception:
                    pass
            raise TelegramError(f"telegram http error: {type(exc).__name__}", retry_after=retry_after)
        if not data.get("ok"):
            retry_after = (data.get("parameters") or {}).get("retry_after")
            raise TelegramError("telegram api returned ok=false", retry_after=retry_after)

    return _send