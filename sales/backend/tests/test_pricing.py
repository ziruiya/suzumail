"""价表引擎测试：契约示例、档位、乘数取最高不累乘、租期总价、四舍五入、快照。"""

from __future__ import annotations

import pytest

from sales_api import pricing
from sales_api.pricing import NotQuotable, quote

from conftest import NOW


def monthly(conn, name: str) -> int:
    return quote(conn, name, "month", NOW).monthly_minor


def test_contract_examples(conn):
    # 契约 §C 示例逐项：739＝¥43.50、520＝¥87、aaa＝¥58、love＝¥28.50、1314＝¥57
    assert monthly(conn, "739") == 4350
    assert monthly(conn, "520") == 8700
    assert monthly(conn, "aaa") == 5800
    assert monthly(conn, "love") == 2850
    assert monthly(conn, "1314") == 5700


def test_tiers(conn):
    assert monthly(conn, "8") == 19900       # 1 位纯数字
    assert monthly(conn, "a") == 12900       # 1 位纯字母
    assert monthly(conn, "73") == 7900       # 2 位纯数字（无特征命中）
    assert monthly(conn, "ab") == 4900       # 2 位纯字母
    assert monthly(conn, "a1") == 3900       # 2 位混合
    assert monthly(conn, "abc") == 5800      # 3 位基础 2900 × 连续 2.0
    assert monthly(conn, "abdc") == 1900     # 4 位无特征
    assert monthly(conn, "zxqvj") == 990     # ≥5 位


def test_feature_max_not_stacked(conn):
    # 520 同时命中吉利 3.0 与纯数字 1.5，只取 3.0（8700 而非 2900×3×1.5）
    q = quote(conn, "520", "month", NOW)
    assert q.feature_multiplier_bps == 30000
    assert q.feature_kind == "lucky"
    assert q.monthly_minor == 8700


def test_pure_numeric_not_applied_to_short_digits(conn):
    # 2 位纯数字基础价已含稀缺，不叠加纯数字乘数
    q = quote(conn, "73", "month", NOW)
    assert q.feature_multiplier_bps == 10000
    # 3 位纯数字则适用 ×1.5
    q3 = quote(conn, "739", "month", NOW)
    assert q3.feature_multiplier_bps == 15000
    assert q3.feature_kind == "pure_numeric"


def test_sequence_and_repeat(conn):
    assert monthly(conn, "123") == 5800   # 连续 2.0 胜过纯数字 1.5
    assert monthly(conn, "cba") == 5800   # 降序连续
    assert monthly(conn, "88") == 15800   # 2 位数字 7900 × 重复 2.0
    assert monthly(conn, "1212") == 3800  # 4 位 1900 × ABAB 规律 2.0


def test_dictionary(conn):
    assert monthly(conn, "hello") == 1485  # ≥5 位 990 × 词典 1.5


def test_term_totals(conn):
    assert quote(conn, "520", "quarter", NOW).quoted_amount_minor == 24795
    assert quote(conn, "520", "half", NOW).quoted_amount_minor == 46980
    assert quote(conn, "520", "three_year", NOW).quoted_amount_minor == 250560


def test_rounding_half_up(conn):
    # ≥5 位普通名季付：990×3×0.95＝2821.5 → 四舍五入 2822
    q = quote(conn, "zxqvj", "quarter", NOW)
    assert q.quoted_amount_minor == 2822


def test_snapshot_persisted(conn):
    q = quote(conn, "739", "quarter", NOW)
    row = conn.execute(
        "SELECT * FROM pricing_quotes WHERE quote_id=?", (q.quote_id,)
    ).fetchone()
    assert row is not None
    assert row["pricing_version"] == pricing.CURRENT_PRICING_VERSION
    assert row["base_monthly_minor"] == 2900
    assert row["feature_multiplier_bps"] == 15000
    assert row["term_discount_bps"] == 9500
    assert row["quoted_amount_minor"] == q.quoted_amount_minor
    assert row["quote_expires_at"] > row["created_at"]


def test_manual_price_override(conn):
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, display_enabled, updated_at, pricing_version) "
        "VALUES ('vip', 'PUBLIC', 50000, 1, 0, '2026-12-02T00:00:00+00:00', "
        "'2026-12-02.1')"
    )
    q = quote(conn, "vip", "month", NOW)
    assert q.monthly_minor == 50000
    assert q.feature_kind == "manual"


def test_not_quotable_policies(conn):
    for policy in ("RESERVED", "PREMIUM_INQUIRY"):
        conn.execute(
            "INSERT OR REPLACE INTO premium_inventory (normalized_address, "
            "inventory_policy, manual_monthly_minor, minimum_term_months, "
            "display_enabled, updated_at) "
            f"VALUES ('heldname', '{policy}', NULL, 1, 0, '2026-12-02T00:00:00+00:00')"
        )
        with pytest.raises(NotQuotable):
            quote(conn, "heldname", "month", NOW)
