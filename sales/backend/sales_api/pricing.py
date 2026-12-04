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

# 规则型乘数（纳入 pricing_rules 版本化定义，引擎只读库、不读常量作账务依据）
RULE_MULTIPLIERS_BPS: dict[str, int] = {
    "pure_numeric": MULT_PURE_NUMERIC_BPS,
    "sequence": MULT_SEQUENCE_BPS,
    "repeat": MULT_REPEAT_BPS,
}

# 普通档位最低租期（纳入 pricing_tier_policies 版本化定义；契约 U-01 全档可
# 月租，故首发全部 1 个月＝不额外设限，字段与执行机制保留，M-05-R1）
TIER_MINIMUM_MONTHS: dict[str, int] = {code: 1 for code in TIER_BASE_MINOR}

CURRENCY = "CNY"
DEFAULT_PLAN_CODE = "mail20"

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


class PricingVersionConflict(Exception):
    """已发布价表版本被尝试改价（M-05：版本不可变，同版本差异即失败）。"""


def seed_pricing(conn: sqlite3.Connection, version: str = CURRENT_PRICING_VERSION) -> None:
    """写入价表数据（tiers / 名单特征 / 规则乘数 / 档位策略 / 租期折扣）。

    版本不可变：任一数据集已有数据且与种子定义不一致即抛
    PricingVersionConflict（须新建版本）；数据集为空时补齐——兼容旧库升级
    （如 0001 时期种子无 rules/policies，迁移后在此回填，M-05-R1）。
    """
    existing_tiers = {
        r["tier_code"]: int(r["base_monthly_minor"])
        for r in conn.execute(
            "SELECT tier_code, base_monthly_minor FROM pricing_tiers "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    existing_features = {
        (r["kind"], r["value"]): int(r["multiplier_bps"])
        for r in conn.execute(
            "SELECT kind, value, multiplier_bps FROM pricing_features "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    existing_rules = {
        r["rule_code"]: int(r["multiplier_bps"])
        for r in conn.execute(
            "SELECT rule_code, multiplier_bps FROM pricing_rules "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    existing_policies = {
        r["tier_code"]: int(r["minimum_term_months"])
        for r in conn.execute(
            "SELECT tier_code, minimum_term_months FROM pricing_tier_policies "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    existing_terms = {
        r["term_code"]: (int(r["months"]), int(r["discount_bps"]))
        for r in conn.execute(
            "SELECT term_code, months, discount_bps FROM term_discounts "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    expected_features = {
        **{("dictionary", w): MULT_DICTIONARY_BPS for w in DICTIONARY_WORDS},
        **{("lucky", w): MULT_LUCKY_BPS for w in LUCKY_COMBOS},
    }
    datasets = [
        ("tiers", existing_tiers, TIER_BASE_MINOR),
        ("features", existing_features, expected_features),
        ("rules", existing_rules, RULE_MULTIPLIERS_BPS),
        ("tier_policies", existing_policies, TIER_MINIMUM_MONTHS),
        ("terms", existing_terms, TERM_DATA),
    ]
    for label, existing, expected in datasets:
        if existing and existing != expected:
            raise PricingVersionConflict(
                f"价表版本 {version} 的 {label} 已存在且与种子定义不一致，"
                "禁止同版本改价，须新建版本"
            )
    if not existing_tiers:
        conn.executemany(
            "INSERT INTO pricing_tiers (pricing_version, tier_code, base_monthly_minor) "
            "VALUES (?, ?, ?)",
            [(version, code, minor) for code, minor in TIER_BASE_MINOR.items()],
        )
    if not existing_features:
        conn.executemany(
            "INSERT INTO pricing_features (pricing_version, kind, value, multiplier_bps) "
            "VALUES (?, ?, ?, ?)",
            [(version, kind, value, bps) for (kind, value), bps in expected_features.items()],
        )
    if not existing_rules:
        conn.executemany(
            "INSERT INTO pricing_rules (pricing_version, rule_code, multiplier_bps) "
            "VALUES (?, ?, ?)",
            [(version, code, bps) for code, bps in RULE_MULTIPLIERS_BPS.items()],
        )
    if not existing_policies:
        conn.executemany(
            "INSERT INTO pricing_tier_policies (pricing_version, tier_code, "
            "minimum_term_months) VALUES (?, ?, ?)",
            [(version, code, months) for code, months in TIER_MINIMUM_MONTHS.items()],
        )
    if not existing_terms:
        conn.executemany(
            "INSERT INTO term_discounts (pricing_version, term_code, months, discount_bps) "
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
    plan_code: str
    plan_version: int
    quota_bytes: int
    currency: str


class NotQuotable(Exception):
    """地址不可报价（精品仅询价/保留库存等）。"""


class BelowMinimumTerm(Exception):
    """所选租期低于该地址的最低租期（premium_inventory.minimum_term_months）。"""


def _feature_for(
    conn: sqlite3.Connection, name: str, version: str
) -> tuple[int, str]:
    """返回 (multiplier_bps, feature_kind)；无特征为 (10000, 'none')。

    乘数一律读版本化定义（pricing_features 名单＋pricing_rules 规则），
    不读 Python 常量作账务依据（M-05）。
    """
    rules = {
        r["rule_code"]: int(r["multiplier_bps"])
        for r in conn.execute(
            "SELECT rule_code, multiplier_bps FROM pricing_rules "
            "WHERE pricing_version=?",
            (version,),
        )
    }
    for code in ("pure_numeric", "sequence", "repeat"):
        if code not in rules:
            raise ValueError(f"价表规则缺失：{version}/{code}")
    candidates: dict[str, int] = {}
    row = conn.execute(
        "SELECT multiplier_bps FROM pricing_features "
        "WHERE pricing_version=? AND kind='lucky' AND value=?",
        (version, name),
    ).fetchone()
    if row is not None:
        candidates["lucky"] = int(row["multiplier_bps"])
    if is_sequence(name):
        candidates["sequence"] = rules["sequence"]
    if is_repeat_pattern(name):
        candidates["repeat"] = rules["repeat"]
    row = conn.execute(
        "SELECT multiplier_bps FROM pricing_features "
        "WHERE pricing_version=? AND kind='dictionary' AND value=?",
        (version, name),
    ).fetchone()
    if row is not None:
        candidates["dictionary"] = int(row["multiplier_bps"])
    if name.isdigit() and len(name) >= 3:
        candidates["pure_numeric"] = rules["pure_numeric"]
    if not candidates:
        return 10000, "none"
    best_bps = max(candidates.values())
    for kind in _KIND_PRIORITY:
        if candidates.get(kind) == best_bps:
            return best_bps, kind
    raise AssertionError("unreachable")


def _minimum_term(conn, tier_code, pricing_version, prem):
    policy = conn.execute(
        "SELECT minimum_term_months FROM pricing_tier_policies "
        "WHERE pricing_version=? AND tier_code=?",
        (pricing_version, tier_code),
    ).fetchone()
    if policy is None:
        raise ValueError(f"价表缺档位策略：{tier_code}")
    effective_min = int(policy["minimum_term_months"])
    if prem is not None:
        effective_min = max(effective_min, int(prem["minimum_term_months"]))
    return effective_min


def quote(
    conn: sqlite3.Connection,
    normalized_name: str,
    term_code: str,
    now: datetime,
    pricing_version: str = CURRENT_PRICING_VERSION,
    plan_code: str = DEFAULT_PLAN_CODE,
    *,
    tenant_renewal: bool = False,
) -> Quote:
    """生成报价并固化快照（pricing_quotes 表）。名字须已规范化且合法。

    premium_inventory 口径：RESERVED / PREMIUM_INQUIRY 不可报价（抛 NotQuotable）；
    manual_monthly_minor 非空时覆盖公式月租（feature_kind='manual'）；
    所选租期低于 minimum_term_months 抛 BelowMinimumTerm（M-05）。
    快照完整绑定：地址、价格版本、套餐 code/版本、币种、配额、期限、金额。
    零价/负价一律拒绝。

    tenant_renewal（SALES-06 R4 / M-06-R1）：现租户续租口径。续租资格
    与公开销售库存策略分离——RESERVED / PREMIUM_INQUIRY 只决定公开
    可见性，不得挡住合法现租户对自有地址的续租；人工价绑定与最低
    租期等其余口径与公开路径完全一致。公开购买路径不得传此参数。
    """
    term = conn.execute(
        "SELECT months, discount_bps FROM term_discounts "
        "WHERE pricing_version=? AND term_code=?",
        (pricing_version, term_code),
    ).fetchone()
    if term is None:
        raise ValueError(f"未知租期或价表版本：{term_code} / {pricing_version}")
    months, discount_bps = int(term["months"]), int(term["discount_bps"])

    plan = conn.execute(
        "SELECT version, quota_bytes FROM plans WHERE code=? AND enabled=1 "
        "ORDER BY version DESC LIMIT 1",
        (plan_code,),
    ).fetchone()
    if plan is None:
        raise ValueError(f"套餐不存在或未启用：{plan_code}")
    plan_version, quota_bytes = int(plan["version"]), int(plan["quota_bytes"])

    prem = conn.execute(
        "SELECT inventory_policy, manual_monthly_minor, minimum_term_months, "
        "pricing_version FROM premium_inventory WHERE normalized_address=?",
        (normalized_name,),
    ).fetchone()
    if not tenant_renewal and prem is not None \
            and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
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
    if base_minor <= 0:
        raise ValueError(f"价表档位价格非法（须为正）：{tier_code}={base_minor}")

    effective_min = _minimum_term(conn, tier_code, pricing_version, prem)
    if months < effective_min:
        raise BelowMinimumTerm(
            f"地址 {normalized_name} 最低租期 {effective_min} 个月，所选 {months} 个月"
        )

    if prem is not None and prem["manual_monthly_minor"] is not None:
        # 人工价绑定其授权时的价格版本（M-05-R1）：版本不符＝配置错误，失败关闭
        if prem["pricing_version"] != pricing_version:
            raise ValueError(
                f"人工价版本不匹配：{normalized_name} 授权于 {prem['pricing_version']}，"
                f"当前报价版本 {pricing_version}"
            )
        monthly_minor = int(prem["manual_monthly_minor"])
        if monthly_minor <= 0:
            raise ValueError(f"人工指定价非法（须为正）：{normalized_name}")
        base_out, mult_bps, kind = monthly_minor, 10000, "manual"
    else:
        mult_bps, kind = _feature_for(conn, normalized_name, pricing_version)
        monthly_minor = round_half_up_div(base_minor * mult_bps, 10000)
        base_out = base_minor

    return _record_quote(
        conn, normalized_name, term_code, now, pricing_version, plan_code,
        plan_version, quota_bytes, months, discount_bps, base_out, mult_bps,
        kind, monthly_minor,
    )


def _record_quote(
    conn, normalized_name, term_code, now, pricing_version, plan_code,
    plan_version, quota_bytes, months, discount_bps, base_out, mult_bps,
    kind, monthly_minor, valid_until=None,
) -> Quote:
    total_minor = round_half_up_div(monthly_minor * months * discount_bps, 10000)
    if total_minor <= 0:
        raise ValueError("报价金额非法（须为正）")
    created = utc_iso(now)
    expires_at = now + timedelta(minutes=QUOTE_TTL_MINUTES)
    if valid_until is not None and valid_until < expires_at:
        # SALES-06 R3 / M-08-R1: a quote that has not yet entered payment
        # must not stay valid across an applicable price-lock or
        # continuity boundary; cap its expiry at the boundary.
        expires_at = valid_until
    expires = utc_iso(expires_at)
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
        plan_code=plan_code,
        plan_version=plan_version,
        quota_bytes=quota_bytes,
        currency=CURRENCY,
    )
    conn.execute(
        "INSERT INTO pricing_quotes (quote_id, normalized_address, pricing_version, "
        "base_monthly_minor, feature_multiplier_bps, feature_kind, monthly_minor, "
        "term_code, term_months, term_discount_bps, quoted_amount_minor, created_at, "
        "quote_expires_at, plan_code, plan_version, quota_bytes, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            q.quote_id, q.normalized_address, q.pricing_version, q.base_monthly_minor,
            q.feature_multiplier_bps, q.feature_kind, q.monthly_minor, q.term_code,
            q.term_months, q.term_discount_bps, q.quoted_amount_minor, q.created_at,
            q.quote_expires_at, q.plan_code, q.plan_version, q.quota_bytes, q.currency,
        ),
    )
    return q


# ---------------------------------------------------------------------------
# SALES-04 追加：只读月租计算（展示层专用，不落快照）
#
# 与 quote() 共用同一套版本化价表与判定口径（档位/名单/规则/人工价/
# 最低租期），但不写 pricing_quotes——供首页卡片、可用性与续租报价
# 等高频展示路径实时取价。绑定性报价仍一律走 quote() 固化快照；
# 两条路径的一致性由 tests/test_sales04_pricing_parity.py 钉住。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MonthlyPrice:
    monthly_minor: int
    base_monthly_minor: int
    feature_multiplier_bps: int
    feature_kind: str
    minimum_term_months: int


def compute_monthly(
    conn: sqlite3.Connection,
    normalized_name: str,
    pricing_version: str = CURRENT_PRICING_VERSION,
    *,
    tenant_renewal: bool = False,
) -> MonthlyPrice:
    """只读计算月租（口径与 quote() 的月租段严格一致）。

    RESERVED / PREMIUM_INQUIRY 抛 NotQuotable；人工价版本不匹配抛
    ValueError（失败关闭，同 quote()）。
    tenant_renewal 的口径分离同 quote()（R4 / M-06-R1）。
    """
    prem = conn.execute(
        "SELECT inventory_policy, manual_monthly_minor, minimum_term_months, "
        "pricing_version FROM premium_inventory WHERE normalized_address=?",
        (normalized_name,),
    ).fetchone()
    if not tenant_renewal and prem is not None \
            and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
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
    if base_minor <= 0:
        raise ValueError(f"价表档位价格非法（须为正）：{tier_code}={base_minor}")

    effective_min = _minimum_term(conn, tier_code, pricing_version, prem)

    if prem is not None and prem["manual_monthly_minor"] is not None:
        if prem["pricing_version"] != pricing_version:
            raise ValueError(
                f"人工价版本不匹配：{normalized_name} 授权于 {prem['pricing_version']}，"
                f"当前报价版本 {pricing_version}"
            )
        monthly_minor = int(prem["manual_monthly_minor"])
        if monthly_minor <= 0:
            raise ValueError(f"人工指定价非法（须为正）：{normalized_name}")
        return MonthlyPrice(
            monthly_minor=monthly_minor,
            base_monthly_minor=monthly_minor,
            feature_multiplier_bps=10000,
            feature_kind="manual",
            minimum_term_months=effective_min,
        )

    mult_bps, kind = _feature_for(conn, normalized_name, pricing_version)
    monthly_minor = round_half_up_div(base_minor * mult_bps, 10000)
    return MonthlyPrice(
        monthly_minor=monthly_minor,
        base_monthly_minor=base_minor,
        feature_multiplier_bps=mult_bps,
        feature_kind=kind,
        minimum_term_months=effective_min,
    )


def term_total(monthly_minor: int, months: int, discount_bps: int) -> int:
    """租期总价（与 quote() 同公式：整数定点、四舍五入到分）。"""
    return round_half_up_div(monthly_minor * months * discount_bps, 10000)


def list_terms(
    conn: sqlite3.Connection,
    pricing_version: str = CURRENT_PRICING_VERSION,
) -> list[dict]:
    """当前价表版本的全部租期档（读 term_discounts 版本化定义）。"""
    rows = conn.execute(
        "SELECT term_code, months, discount_bps FROM term_discounts "
        "WHERE pricing_version=? ORDER BY months",
        (pricing_version,),
    ).fetchall()
    return [
        {
            "term_code": r["term_code"],
            "months": int(r["months"]),
            "discount_bps": int(r["discount_bps"]),
        }
        for r in rows
    ]


def term_discount_map(conn: sqlite3.Connection, version: str) -> dict[str, tuple[int, int]]:
    """续租的租期和折扣统一使用现行价表。"""
    terms = list_terms(conn)
    return {term["term_code"]: (term["months"], term["discount_bps"]) for term in terms}


def quote_locked(
    conn, normalized_name, term_code, now, *,
    locked_monthly_minor, locked_base_monthly_minor, locked_multiplier_bps,
    lock_pricing_version, plan_code=DEFAULT_PLAN_CODE, valid_until=None,
) -> Quote:
    """固化续租锁价报价，套餐与地址库存策略使用现行配置。

    valid_until（R3 / M-08-R1）：调用方给出的锁价/连续性边界，
    报价有效期不得跨越该边界（见 _record_quote）。"""
    term = term_discount_map(conn, lock_pricing_version).get(term_code)
    if term is None or locked_monthly_minor <= 0:
        raise ValueError("锁价金额或租期非法")
    months, discount_bps = term
    plan = conn.execute(
        "SELECT version, quota_bytes FROM plans WHERE code=? AND enabled=1 "
        "ORDER BY version DESC LIMIT 1", (plan_code,),
    ).fetchone()
    if plan is None:
        raise ValueError(f"套餐不存在或未启用：{plan_code}")
    if months < locked_minimum_term(conn, normalized_name):
        raise BelowMinimumTerm(f"地址 {normalized_name} 的租期低于最低要求")
    return _record_quote(
        conn, normalized_name, term_code, now, lock_pricing_version, plan_code,
        plan["version"], plan["quota_bytes"], months, discount_bps,
        locked_base_monthly_minor, locked_multiplier_bps, "locked", locked_monthly_minor,
        valid_until=valid_until,
    )



def locked_minimum_term(conn: sqlite3.Connection, normalized_name: str) -> int:
    """现租户续租的最低租期（SALES-06 R3 / M-06-R1）。

    续租资格与公开销售库存策略分离：premium_inventory 的
    RESERVED / PREMIUM_INQUIRY 只决定公开销售可见性（公开报价路径
    quote()/compute_monthly() 仍拒绝），不得挡住合法现租户对自有
    地址的续租。单地址 minimum_term_months 是租期条件、不是可见性
    策略，仍按现行配置沿用。"""
    premium = conn.execute(
        "SELECT inventory_policy, minimum_term_months FROM premium_inventory "
        "WHERE normalized_address=?", (normalized_name,),
    ).fetchone()
    return _minimum_term(conn, classify_tier(normalized_name), CURRENT_PRICING_VERSION, premium)
