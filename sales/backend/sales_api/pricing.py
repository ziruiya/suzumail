"""价表与报价引擎（契约 §C）。

金额一律整数分（minor）＋定点运算，禁用二进制浮点参与账务计算。
特征乘数取最高单项、绝不累乘；判定靠版本化名单（pricing_features 表）
与确定性规则（纯数字/连续/重复），不靠实时猜测。
人工指定价（premium_inventory.manual_monthly_minor）优先于公式。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import utc_iso

CURRENT_PRICING_VERSION = "2026-12-02.1"
QUOTE_TTL_MINUTES = 15

# 基础月租（整数分）：tier_code -> base_monthly_minor
TIER_BASE_MINOR: dict[str, int] = {
    "len1_digit": 19900,
    "len1_alpha": 12900,
    "len2_digit": 7900,
    "len2_alpha": 4900,
    "len2_mixed": 3900,
    "len3": 2900,
    "len4": 1900,
    "len5plus": 990,
}

# 租期：term_code -> (months, discount_bps)
TERM_DATA: dict[str, tuple[int, int]] = {
    "month": (1, 10000),
    "quarter": (3, 9500),
    "half": (6, 9000),
    "three_year": (36, 8000),
}

# 名单型特征种子（版本化，可扩充；判定＝精确命中）
DICTIONARY_WORDS: list[str] = [
    "love", "hello", "happy", "smile", "star", "moon", "sun", "dream",
    "king", "queen", "best", "cool", "gold", "rose", "angel", "sweet",
    "baby", "hero", "super", "lucky",
]
LUCKY_COMBOS: list[str] = [
    "520", "521", "168", "1314", "888", "666", "5201314", "8888",
    "6666", "1688", "99", "999",
]

MULT_PURE_NUMERIC_BPS = 15000
MULT_DICTIONARY_BPS = 15000
MULT_SEQUENCE_BPS = 20000
MULT_REPEAT_BPS = 20000
MULT_LUCKY_BPS = 30000

# 乘数相同时 feature_kind 的优先标注顺序（数值优先，其次按此序）
_KIND_PRIORITY = ["lucky", "sequence", "repeat", "dictionary", "pure_numeric"]


def round_half_up_div(numerator: int, denominator: int) -> int:
    """非负整数的四舍五入除法（.5 进位），纯整数运算。"""
    if numerator < 0 or denominator <= 0:
        raise ValueError("round_half_up_div 仅支持非负被除数与正除数")
    return (2 * numerator + denominator) // (2 * denominator)


def classify_tier(name: str) -> str:
    n = len(name)
    if n == 1:
        return "len1_digit" if name.isdigit() else "len1_alpha"
    if n == 2:
        if name.isdigit():
            return "len2_digit"
        if name.isalpha():
            return "len2_alpha"
        return "len2_mixed"
    if n == 3:
        return "len3"
    if n == 4:
        return "len4"
    return "len5plus"


def _char_class(ch: str) -> str:
    return "d" if ch.isdigit() else "a"


def _char_value(ch: str) -> int:
    return int(ch) if ch.isdigit() else ord(ch) - ord("a")


def is_sequence(name: str) -> bool:
    """len>=3、同类字符（全数字或全字母）、严格单调连续（升或降）。"""
    if len(name) < 3:
        return False
    if len({_char_class(c) for c in name}) != 1:
        return False
    diffs = [
        _char_value(name[i + 1]) - _char_value(name[i]) for i in range(len(name) - 1)
    ]
    return all(d == 1 for d in diffs) or all(d == -1 for d in diffs)


def is_repeat_pattern(name: str) -> bool:
    """全同字符，或 len>=4 的 ABAB 型周期（周期 2、两字符不同）。"""
    if len(name) < 2:
        return False
    if len(set(name)) == 1:
        return True
    if len(name) >= 4 and name[0] != name[1]:
        return all(name[i] == name[i % 2] for i in range(len(name)))
    return False


def seed_pricing(conn: sqlite3.Connection, version: str = CURRENT_PRICING_VERSION) -> None:
    """幂等写入价表数据（tiers / 名单特征 / 租期折扣）。"""
    conn.executemany(
        "INSERT OR REPLACE INTO pricing_tiers (pricing_version, tier_code, base_monthly_minor) "
        "VALUES (?, ?, ?)",
        [(version, code, minor) for code, minor in TIER_BASE_MINOR.items()],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO pricing_features (pricing_version, kind, value, multiplier_bps) "
        "VALUES (?, 'dictionary', ?, ?)",
        [(version, w, MULT_DICTIONARY_BPS) for w in DICTIONARY_WORDS],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO pricing_features (pricing_version, kind, value, multiplier_bps) "
        "VALUES (?, 'lucky', ?, ?)",
        [(version, w, MULT_LUCKY_BPS) for w in LUCKY_COMBOS],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO term_discounts (pricing_version, term_code, months, discount_bps) "
        "VALUES (?, ?, ?, ?)",
        [(version, code, months, bps) for code, (months, bps) in TERM_DATA.items()],
    )


@dataclass(frozen=True)
class Quote:
    quote_id: str
    normalized_address: str
    pricing_version: str
    base_monthly_minor: int
    feature_multiplier_bps: int
    feature_kind: str
    monthly_minor: int
    term_code: str
    term_months: int
    term_discount_bps: int
    quoted_amount_minor: int
    created_at: str
    quote_expires_at: str


class NotQuotable(Exception):
    """地址不可报价（精品仅询价/保留库存等）。"""


def _feature_for(
    conn: sqlite3.Connection, name: str, version: str
) -> tuple[int, str]:
    """返回 (multiplier_bps, feature_kind)；无特征为 (10000, 'none')。"""
    candidates: dict[str, int] = {}
    row = conn.execute(
        "SELECT multiplier_bps FROM pricing_features "
        "WHERE pricing_version=? AND kind='lucky' AND value=?",
        (version, name),
    ).fetchone()
    if row is not None:
        candidates["lucky"] = int(row["multiplier_bps"])
    if is_sequence(name):
        candidates["sequence"] = MULT_SEQUENCE_BPS
    if is_repeat_pattern(name):
        candidates["repeat"] = MULT_REPEAT_BPS
    row = conn.execute(
        "SELECT multiplier_bps FROM pricing_features "
        "WHERE pricing_version=? AND kind='dictionary' AND value=?",
        (version, name),
    ).fetchone()
    if row is not None:
        candidates["dictionary"] = int(row["multiplier_bps"])
    if name.isdigit() and len(name) >= 3:
        candidates["pure_numeric"] = MULT_PURE_NUMERIC_BPS
    if not candidates:
        return 10000, "none"
    best_bps = max(candidates.values())
    for kind in _KIND_PRIORITY:
        if candidates.get(kind) == best_bps:
            return best_bps, kind
    raise AssertionError("unreachable")


def quote(
    conn: sqlite3.Connection,
    normalized_name: str,
    term_code: str,
    now: datetime,
    pricing_version: str = CURRENT_PRICING_VERSION,
) -> Quote:
    """生成报价并固化快照（pricing_quotes 表）。名字须已规范化且合法。

    premium_inventory 口径：RESERVED / PREMIUM_INQUIRY 不可报价（抛 NotQuotable）；
    manual_monthly_minor 非空时覆盖公式月租（feature_kind='manual'）。
    """
    term = conn.execute(
        "SELECT months, discount_bps FROM term_discounts "
        "WHERE pricing_version=? AND term_code=?",
        (pricing_version, term_code),
    ).fetchone()
    if term is None:
        raise ValueError(f"未知租期或价表版本：{term_code} / {pricing_version}")
    months, discount_bps = int(term["months"]), int(term["discount_bps"])

    prem = conn.execute(
        "SELECT inventory_policy, manual_monthly_minor FROM premium_inventory "
        "WHERE normalized_address=?",
        (normalized_name,),
    ).fetchone()
    if prem is not None and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
        raise NotQuotable(f"地址不在公开报价范围：{normalized_name}")

    tier_code = classify_tier(normalized_name)
    tier = conn.execute(
        "SELECT base_monthly_minor FROM pricing_tiers "
        "WHERE pricing_version=? AND tier_code=?",
        (pricing_version, tier_code),
    ).fetchone()
    if tier is None:
        raise ValueError(f"价表缺档位：{tier_code}")
    base_minor = int(tier["base_monthly_minor"])

    if prem is not None and prem["manual_monthly_minor"] is not None:
        monthly_minor = int(prem["manual_monthly_minor"])
        base_out, mult_bps, kind = monthly_minor, 10000, "manual"
    else:
        mult_bps, kind = _feature_for(conn, normalized_name, pricing_version)
        monthly_minor = round_half_up_div(base_minor * mult_bps, 10000)
        base_out = base_minor

    total_minor = round_half_up_div(monthly_minor * months * discount_bps, 10000)
    created = utc_iso(now)
    expires = utc_iso(now + timedelta(minutes=QUOTE_TTL_MINUTES))
    q = Quote(
        quote_id=uuid.uuid4().hex,
        normalized_address=normalized_name,
        pricing_version=pricing_version,
        base_monthly_minor=base_out,
        feature_multiplier_bps=mult_bps,
        feature_kind=kind,
        monthly_minor=monthly_minor,
        term_code=term_code,
        term_months=months,
        term_discount_bps=discount_bps,
        quoted_amount_minor=total_minor,
        created_at=created,
        quote_expires_at=expires,
    )
    conn.execute(
        "INSERT INTO pricing_quotes (quote_id, normalized_address, pricing_version, "
        "base_monthly_minor, feature_multiplier_bps, feature_kind, monthly_minor, "
        "term_code, term_months, term_discount_bps, quoted_amount_minor, created_at, "
        "quote_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            q.quote_id, q.normalized_address, q.pricing_version, q.base_monthly_minor,
            q.feature_multiplier_bps, q.feature_kind, q.monthly_minor, q.term_code,
            q.term_months, q.term_discount_bps, q.quoted_amount_minor, q.created_at,
            q.quote_expires_at,
        ),
    )
    return q
