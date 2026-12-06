"""风控限流与限购（契约 §H / SALES-07-A，备工稿 §4 接口冻结）。

对外只暴露两个入口：
- admit(conn, action, *, ip, payer_key, recovery_identity_id,
  session_id, account_id, order_no, address, now) -> AdmitResult
- record_outcome(conn, action, *, ip, payer_key, now)

冻结值（§H）即默认值，存 capacity_config（复用 capacity 的 config
机制，key 前缀 risk_），后台可调；改动必须经 ops_admin 写审计
（操作者/旧值/新值/生效时间），本模块只读配置不写配置。

计数实现：risk_counters 按 (bucket_key, window_start) 聚合，粒度按
窗口长度选 10 秒/分钟/小时，滑动窗口以整桶求和近似（边界误差不
超过一个桶宽）。频率类（查询/建单/重发）在 admit 内先计数后判定
——被拒的尝试同样占用计数，持续撞限不会越撞越松。限购类（新开
户）只在 record_outcome 于建单成功同事务落账后计数：开户后续失
败（开通失败/退款）不回滚计数（§H「开户失败不立即恢复额度」）；
建单本身失败（异常回滚）从未计数。同订单幂等重提不重复计数
（record_outcome 只在真实建单路径调用）。

同支付账户限购以 cilipay 提供稳定付款人标识为前提（§H 原文）：
payer_key 为空时该维度不声称实现、直接跳过，由 IP/恢复邮箱/订单
行为补偿——调用方（app 层）目前无稳定付款人标识可传，恒为 None。

客户端 IP 只信可信反代头：resolve_client_ip 仅当直连对端在可信
代理名单内时才采信 X-Forwarded-For 的首跳，否则用对端地址，
绝不采信客户端自报的转发头（§H）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import capacity as capacity_mod
from .db import immediate, parse_iso, utc_iso

# §H 冻结默认值（后台可调，key → (默认值, 说明)）
LIMIT_DEFAULTS: dict[str, tuple[int, str]] = {
    "risk_availability_per_minute": (60, "可用性查询同 IP 每分钟上限"),
    "risk_availability_burst_10s": (10, "可用性查询同 IP 每 10 秒突发上限"),
    "risk_create_order_per_10min": (5, "建单同 IP 每 10 分钟上限"),
    "risk_create_order_per_day": (20, "建单同 IP 每日上限"),
    "risk_purchase_per_ip_24h": (3, "同 IP 新开户 24 小时上限"),
    "risk_purchase_per_ip_30d": (10, "同 IP 新开户 30 天上限"),
    "risk_purchase_per_payer_24h": (3, "同支付账户新开户 24 小时上限"),
    "risk_purchase_per_payer_30d": (10, "同支付账户新开户 30 天上限"),
    "risk_recovery_max_accounts": (5, "同恢复邮箱最多关联有效商业邮箱数"),
    "risk_session_max_claims": (1, "同会话有效锁名上限"),
    "risk_ip_max_pending_claims": (3, "同 IP 有效待支付锁名上限"),
    "risk_payment_resend_per_minute": (1, "同订单重发支付每分钟上限"),
    "risk_payment_resend_max": (5, "同订单重发支付总上限"),
}

HARD_CAP_RETRY_AFTER = 3600  # 硬顶被拒时的名义 Retry-After（秒）


@dataclass(frozen=True)
class AdmitResult:
    allowed: bool
    retry_after_seconds: int | None
    reason: str  # OK / 具体拒绝码（只回调用方内部与日志，不披露给买家细节）


def get_limit(conn: sqlite3.Connection, key: str) -> int:
    raw = capacity_mod.get_config(conn, key)
    if raw is not None:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return LIMIT_DEFAULTS[key][0]


def get_limits(conn: sqlite3.Connection) -> dict[str, int]:
    return {key: get_limit(conn, key) for key in LIMIT_DEFAULTS}


# ---------------------------------------------------------------- 计数桶

def _floor(dt: datetime, span_seconds: int) -> datetime:
    epoch = int(dt.timestamp())
    return datetime.fromtimestamp(epoch - epoch % span_seconds, tz=dt.tzinfo)


def _bump(conn: sqlite3.Connection, bucket_key: str, now: datetime, span: int) -> None:
    start = utc_iso(_floor(now, span))
    conn.execute(
        "INSERT INTO risk_counters (bucket_key, window_start, count) "
        "VALUES (?, ?, 1) ON CONFLICT(bucket_key, window_start) "
        "DO UPDATE SET count = count + 1",
        (bucket_key, start),
    )


def _sum_window(
    conn: sqlite3.Connection, bucket_key: str, now: datetime,
    window_seconds: int, span: int,
) -> int:
    """[now-window, now] 内的整桶求和（起点对齐到桶边界）。"""
    start = utc_iso(_floor(now - timedelta(seconds=window_seconds), span))
    row = conn.execute(
        "SELECT COALESCE(SUM(count), 0) AS total FROM risk_counters "
        "WHERE bucket_key=? AND window_start>=?",
        (bucket_key, start),
    ).fetchone()
    return int(row["total"])


def _retry_after(now: datetime, span: int) -> int:
    """当前桶结束还剩多少秒（频率窗被拒时的 Retry-After）。"""
    end = _floor(now, span) + timedelta(seconds=span)
    return max(1, int((end - now).total_seconds()) + 1)


# ---------------------------------------------------------------- IP 解析

def resolve_client_ip(
    peer_ip: str | None,
    forwarded_for: str | None,
    trusted_proxies: tuple[str, ...] | list[str],
) -> str:
    """只信可信反代头：对端在可信名单内才采信 XFF 首跳。
    对端未知（None/空）时绝不采信转发头，直接回落 0.0.0.0。"""
    if not peer_ip:
        return "0.0.0.0"
    peer = peer_ip.strip()
    if forwarded_for and peer in set(trusted_proxies or ()):
        first = forwarded_for.split(",")[0].strip()
        if first:
            return first
    return peer


# ---------------------------------------------------------------- 准入判定

def _deny(reason: str, retry_after: int | None) -> AdmitResult:
    return AdmitResult(False, retry_after, reason)


def _count_active_session_claims(
    conn: sqlite3.Connection, session_id: str, now: datetime
) -> list[dict]:
    """会话的有效锁名：直接绑会话的 claim＋经订单 checkout_session
    归属的 claim（正式锁创建路径不总写 claim.checkout_session_id，
    须经 orders.checkout_session_id 回溯）。"""
    rows = conn.execute(
        "SELECT c.* FROM address_claims c WHERE c.claim_status='ACTIVE' "
        "AND c.claim_type='CHECKOUT' AND (c.checkout_session_id=? OR "
        "c.order_id IN (SELECT order_no FROM orders "
        "WHERE checkout_session_id=?))",
        (session_id, session_id),
    ).fetchall()
    active = []
    for row in rows:
        if row["expires_at"] is None or parse_iso(row["expires_at"]) > now:
            active.append(dict(row))
    return active


def _count_ip_pending_claims(conn: sqlite3.Connection, ip: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM address_claims c "
        "JOIN orders o ON o.order_no = c.order_id "
        "WHERE c.claim_status='ACTIVE' AND c.claim_phase='CHECKOUT' "
        "AND o.payment_status IN ('UNPAID', 'UNKNOWN') AND o.client_ip=?",
        (ip,),
    ).fetchone()
    return int(row["n"])


def _count_recovery_accounts(
    conn: sqlite3.Connection, recovery_identity_id: str, now: datetime
) -> int:
    """同恢复邮箱已关联的有效商业邮箱：已开通账户（未删除）＋已付款
    待开通订单＋**未付款但仍可支付的订单**（M-03：只数已付款单时，
    多个未付款订单随后集中付款即可突破上限——未付款订单是有效
    预留，付款截止已过的自动出局）。

    GPT 全审 M1-34：聚合边界必须是**规范化邮箱**而不是 identity
    行 id——同一邮箱在不同 customer/session 下会生成多个
    recovery_identities 行，按 id 计数等于每换一个会话就重置
    5 个上限。邮箱在 identity 写入时已 strip().lower() 规范化
    （verification.get_or_create_identity），故按 email 跨全部
    identity 行聚合即为规范化邮箱口径。identity 不存在时回落到
    按 id 计数（结果恒为该 id 名下计数，不放大）。"""
    identity = conn.execute(
        "SELECT email FROM recovery_identities WHERE id=?",
        (recovery_identity_id,),
    ).fetchone()
    if identity is not None:
        scope = "IN (SELECT id FROM recovery_identities WHERE email=?)"
        key = identity["email"]
    else:
        scope = "=?"
        key = recovery_identity_id
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM mail_accounts WHERE "
        f"recovery_identity_id {scope} AND status<>'DELETED') + "
        f"(SELECT COUNT(*) FROM orders WHERE recovery_identity_id {scope} "
        "AND account_id IS NULL AND ("
        "(payment_status='PAID' AND fulfillment_status<>'COMPLETED') "
        "OR (payment_status IN ('UNPAID', 'UNKNOWN') AND "
        "(payment_deadline IS NULL OR payment_deadline>?)))) AS n",
        (key, key, utc_iso(now)),
    ).fetchone()
    return int(row["n"])


def admit(
    conn: sqlite3.Connection,
    action: str,
    *,
    ip: str | None = None,
    payer_key: str | None = None,
    recovery_identity_id: str | None = None,
    session_id: str | None = None,
    account_id: str | None = None,
    order_no: str | None = None,
    address: str | None = None,
    now: datetime,
) -> AdmitResult:
    """风控准入判定。频率类动作在本函数内先计数后判定（同一写事务）；
    限购类只读计数与业务表。被拒只回笼统原因码，路由层一律以
    429＋Retry-After 应答、不披露风控细节（§H）。"""
    if action == "availability_query":
        if not ip:
            return _deny("IP_MISSING", HARD_CAP_RETRY_AFTER)
        burst_key = f"availability10|ip|{ip}"
        minute_key = f"availability60|ip|{ip}"
        with immediate(conn):
            _bump(conn, burst_key, now, 10)
            _bump(conn, minute_key, now, 60)
            burst_count = _sum_window(conn, burst_key, now, 10, 10)
            minute_count = _sum_window(conn, minute_key, now, 60, 60)
        if burst_count > get_limit(conn, "risk_availability_burst_10s"):
            return _deny("AVAILABILITY_BURST", _retry_after(now, 10))
        if minute_count > get_limit(conn, "risk_availability_per_minute"):
            return _deny("AVAILABILITY_RATE", _retry_after(now, 60))
        return AdmitResult(True, None, "OK")

    if action == "claim":
        if not session_id:
            return _deny("SESSION_MISSING", HARD_CAP_RETRY_AFTER)
        claims = _count_active_session_claims(conn, session_id, now)
        others = [
            c for c in claims
            if address is None or c["normalized_address"] != address
        ]
        # 已持有其他名字的有效锁名 → 会话锁名上限（默认 1）；同名的
        # 重入（重复点击/刷新）不算新锁名，放行。
        if len(others) >= get_limit(conn, "risk_session_max_claims"):
            return _deny("SESSION_CLAIM_LIMIT", HARD_CAP_RETRY_AFTER)
        return AdmitResult(True, None, "OK")

    if action == "create_order":
        if ip:
            freq_key = f"create_order|ip|{ip}"
            with immediate(conn):
                _bump(conn, freq_key, now, 60)
                per_10min = _sum_window(conn, freq_key, now, 600, 60)
                per_day = _sum_window(conn, freq_key, now, 86400, 60)
            if per_10min > get_limit(conn, "risk_create_order_per_10min"):
                return _deny("CREATE_ORDER_RATE_10MIN", _retry_after(now, 60))
            if per_day > get_limit(conn, "risk_create_order_per_day"):
                return _deny("CREATE_ORDER_RATE_DAY", HARD_CAP_RETRY_AFTER)
            bought_24h = _sum_window(
                conn, f"purchase|ip|{ip}", now, 86400, 3600)
            if bought_24h >= get_limit(conn, "risk_purchase_per_ip_24h"):
                return _deny("PURCHASE_IP_24H", HARD_CAP_RETRY_AFTER)
            bought_30d = _sum_window(
                conn, f"purchase|ip|{ip}", now, 30 * 86400, 3600)
            if bought_30d >= get_limit(conn, "risk_purchase_per_ip_30d"):
                return _deny("PURCHASE_IP_30D", HARD_CAP_RETRY_AFTER)
            if _count_ip_pending_claims(conn, ip) >= get_limit(
                conn, "risk_ip_max_pending_claims"
            ):
                return _deny("IP_PENDING_CLAIMS", HARD_CAP_RETRY_AFTER)
        if payer_key:
            bought_24h = _sum_window(
                conn, f"purchase|payer|{payer_key}", now, 86400, 3600)
            if bought_24h >= get_limit(conn, "risk_purchase_per_payer_24h"):
                return _deny("PURCHASE_PAYER_24H", HARD_CAP_RETRY_AFTER)
            bought_30d = _sum_window(
                conn, f"purchase|payer|{payer_key}", now, 30 * 86400, 3600)
            if bought_30d >= get_limit(conn, "risk_purchase_per_payer_30d"):
                return _deny("PURCHASE_PAYER_30D", HARD_CAP_RETRY_AFTER)
        if recovery_identity_id:
            if _count_recovery_accounts(conn, recovery_identity_id, now) >= get_limit(
                conn, "risk_recovery_max_accounts"
            ):
                return _deny("RECOVERY_ACCOUNT_LIMIT", HARD_CAP_RETRY_AFTER)
        if session_id:
            claims = _count_active_session_claims(conn, session_id, now)
            others = [
                c for c in claims
                if address is None or c["normalized_address"] != address
            ]
            if len(others) >= get_limit(conn, "risk_session_max_claims"):
                return _deny("SESSION_CLAIM_LIMIT", HARD_CAP_RETRY_AFTER)
        return AdmitResult(True, None, "OK")

    if action == "payment_attempt":
        if not order_no:
            return _deny("ORDER_MISSING", HARD_CAP_RETRY_AFTER)
        return _payment_attempt_caps(conn, order_no, now)

    raise ValueError(f"未知风控动作: {action}")


def _payment_attempt_caps(
    conn: sqlite3.Connection, order_no: str, now: datetime
) -> AdmitResult:
    """支付重发硬顶的只读判定（admit 先行门与建尝试事务内复核
    共用同一口径）：同订单尝试总数上限＋每分钟重发上限。"""
    rows = conn.execute(
        "SELECT created_at FROM payment_attempts WHERE order_no=? "
        "ORDER BY created_at DESC",
        (order_no,),
    ).fetchall()
    max_total = get_limit(conn, "risk_payment_resend_max")
    if len(rows) >= max_total:
        return _deny("PAYMENT_RESEND_MAX", HARD_CAP_RETRY_AFTER)
    if rows:
        last = parse_iso(rows[0]["created_at"])
        per_minute = get_limit(conn, "risk_payment_resend_per_minute")
        recent = sum(
            1 for r in rows
            if (now - parse_iso(r["created_at"])).total_seconds() < 60
        )
        if recent >= per_minute:
            wait = 60 - int((now - last).total_seconds())
            return _deny("PAYMENT_RESEND_RATE", max(1, wait))
    return AdmitResult(True, None, "OK")


def enforce_payment_attempt_caps(
    conn: sqlite3.Connection, order_no: str, now: datetime
) -> AdmitResult:
    """支付重发占用事务内的原子硬顶复核（R3 / M-03-R1）：必须由
    storefront.start_payment_attempt 在与建尝试同一 immediate()
    事务内、落账之前调用。路由层 admit() 是事务外先行门——并发
    重发可同时读到未耗尽的快照并全部通过；本复核与尝试落账同
    事务，写锁串行化后到者读到已提交的尝试行，硬顶不可穿透。
    payments.create_attempt 本身保持纯记账语义，内部调用方
    （对账补建等）不经此门。"""
    return _payment_attempt_caps(conn, order_no, now)


def enforce_claim_caps(
    conn: sqlite3.Connection,
    *,
    session_id: str | None = None,
    ip: str | None = None,
    address: str | None = None,
    now: datetime,
) -> AdmitResult:
    """锁名写事务内的原子硬顶复核（R3 / M-03-R1）：必须由
    claims.create_claim / convert_precheckout_to_checkout 在其
    immediate() 事务内、锁名落账之前调用。口径与 admit 的
    claim/create_order 段一致（同会话有效锁名上限＋同 IP 待支付
    锁名上限），只读不计数——并发锁名被写锁串行化，后到者在
    同一事务内读到先到者已落账的锁，硬顶不可穿透。"""
    if session_id:
        claims = _count_active_session_claims(conn, session_id, now)
        others = [
            c for c in claims
            if address is None or c["normalized_address"] != address
        ]
        if len(others) >= get_limit(conn, "risk_session_max_claims"):
            return _deny("SESSION_CLAIM_LIMIT", HARD_CAP_RETRY_AFTER)
    if ip:
        if _count_ip_pending_claims(conn, ip) >= get_limit(
            conn, "risk_ip_max_pending_claims"
        ):
            return _deny("IP_PENDING_CLAIMS", HARD_CAP_RETRY_AFTER)
    return AdmitResult(True, None, "OK")


def count_recovery_accounts(
    conn: sqlite3.Connection, recovery_identity_id: str, now: datetime
) -> int:
    """恢复邮箱当前占用（账户＋有效预留订单）——供权益授予环节
    在付款确认事务内复核上限（R3 / M-03-R2），与 admit/硬顶复核
    同一计数口径。"""
    return _count_recovery_accounts(conn, recovery_identity_id, now)


def enforce_purchase_caps(
    conn: sqlite3.Connection,
    *,
    ip: str | None = None,
    payer_key: str | None = None,
    recovery_identity_id: str | None = None,
    session_id: str | None = None,
    address: str | None = None,
    now: datetime,
) -> AdmitResult:
    """建单事务内的硬顶复核（M-03）：必须由建单方在自己的
    immediate() 写事务内、幂等核验之后、业务落账之前调用。

    admit() 是事务外的先行门：并发请求可以同时读到未耗尽的额度
    并全部通过。本函数与业务提交同事务执行——SQLite 写锁把建单
    事务串行化，后到者读到的是先到者已提交的计数桶与订单行，
    硬顶不可穿透。检查口径与 admit 的限购段一致（计数达上限即
    拒，本单计入即超顶）；不开新事务、不碰频率桶（频率的近似
    时间桶口径按裁决保留在 admit 先行门）。"""
    if ip:
        bought_24h = _sum_window(conn, f"purchase|ip|{ip}", now, 86400, 3600)
        if bought_24h >= get_limit(conn, "risk_purchase_per_ip_24h"):
            return _deny("PURCHASE_IP_24H", HARD_CAP_RETRY_AFTER)
        bought_30d = _sum_window(
            conn, f"purchase|ip|{ip}", now, 30 * 86400, 3600)
        if bought_30d >= get_limit(conn, "risk_purchase_per_ip_30d"):
            return _deny("PURCHASE_IP_30D", HARD_CAP_RETRY_AFTER)
        if _count_ip_pending_claims(conn, ip) >= get_limit(
            conn, "risk_ip_max_pending_claims"
        ):
            return _deny("IP_PENDING_CLAIMS", HARD_CAP_RETRY_AFTER)
    if payer_key:
        bought_24h = _sum_window(
            conn, f"purchase|payer|{payer_key}", now, 86400, 3600)
        if bought_24h >= get_limit(conn, "risk_purchase_per_payer_24h"):
            return _deny("PURCHASE_PAYER_24H", HARD_CAP_RETRY_AFTER)
        bought_30d = _sum_window(
            conn, f"purchase|payer|{payer_key}", now, 30 * 86400, 3600)
        if bought_30d >= get_limit(conn, "risk_purchase_per_payer_30d"):
            return _deny("PURCHASE_PAYER_30D", HARD_CAP_RETRY_AFTER)
    if recovery_identity_id:
        if _count_recovery_accounts(conn, recovery_identity_id, now) >= get_limit(
            conn, "risk_recovery_max_accounts"
        ):
            return _deny("RECOVERY_ACCOUNT_LIMIT", HARD_CAP_RETRY_AFTER)
    if session_id:
        claims = _count_active_session_claims(conn, session_id, now)
        others = [
            c for c in claims
            if address is None or c["normalized_address"] != address
        ]
        if len(others) >= get_limit(conn, "risk_session_max_claims"):
            return _deny("SESSION_CLAIM_LIMIT", HARD_CAP_RETRY_AFTER)
    return AdmitResult(True, None, "OK")


def record_outcome(
    conn: sqlite3.Connection,
    action: str,
    *,
    ip: str | None = None,
    payer_key: str | None = None,
    now: datetime,
) -> None:
    """结果落账（与业务落定同事务调用）：purchase_created 把新开户
    计入 IP/付款人 24h 与 30d 窗口（小时桶）。"""
    if action != "purchase_created":
        raise ValueError(f"未知风控结果: {action}")
    with immediate(conn):
        if ip:
            _bump(conn, f"purchase|ip|{ip}", now, 3600)
        if payer_key:
            _bump(conn, f"purchase|payer|{payer_key}", now, 3600)
