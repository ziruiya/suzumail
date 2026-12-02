"""SALES-04：pricing.compute_monthly 与 quote() 的一致性（展示价＝引擎价）。

展示路径（首页卡片/查名/续租）走只读 compute_monthly，绑定报价走
quote() 固化快照；两条路径若漂移就是 J-X8 的「价格与后端不一致」
阻断项。本文件以 handcalc 同源用例钉住两边月租与租期总价全等。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sales_api import pricing

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

NAMES = [
    "1", "a", "88", "ab", "a1", "520", "739", "aaa", "love", "1314",
    "hello", "abc123", "first.last", "a-1", "888", "666", "123", "321",
    "abab", "suzu", "x", "zz999",
]


@pytest.mark.parametrize("name", NAMES)
def test_monthly_parity(conn, name):
    monthly = pricing.compute_monthly(conn, name)
    for term in pricing.list_terms(conn):
        q = pricing.quote(conn, name, term["term_code"], NOW)
        assert q.monthly_minor == monthly.monthly_minor, name
        assert q.base_monthly_minor == monthly.base_monthly_minor, name
        assert q.feature_multiplier_bps == monthly.feature_multiplier_bps, name
        assert q.feature_kind == monthly.feature_kind, name
        assert q.quoted_amount_minor == pricing.term_total(
            monthly.monthly_minor, term["months"], term["discount_bps"]
        ), name


def test_compute_monthly_is_read_only(conn):
    before = conn.execute("SELECT COUNT(*) AS n FROM pricing_quotes").fetchone()["n"]
    pricing.compute_monthly(conn, "520")
    after = conn.execute("SELECT COUNT(*) AS n FROM pricing_quotes").fetchone()["n"]
    assert before == after == 0


def test_manual_price_parity(conn):
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, pricing_version, updated_at) "
        "VALUES ('vip', 'PUBLIC', 12345, 1, ?, '2026-12-02T00:00:00Z')",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    monthly = pricing.compute_monthly(conn, "vip")
    assert monthly.monthly_minor == 12345 and monthly.feature_kind == "manual"
    q = pricing.quote(conn, "vip", "month", NOW)
    assert q.monthly_minor == 12345


def test_not_quotable_parity(conn):
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, pricing_version, updated_at) "
        "VALUES ('hidden', 'PREMIUM_INQUIRY', NULL, 1, ?, '2026-12-02T00:00:00Z')",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    with pytest.raises(pricing.NotQuotable):
        pricing.compute_monthly(conn, "hidden")
