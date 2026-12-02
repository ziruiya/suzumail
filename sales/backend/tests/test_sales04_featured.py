"""SALES-04：首页展示池（§I-05 自动下架＋人工补位，不自动补位）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sales_api import claims, featured

from conftest import NOW, fresh_empty_sync


def _designate(conn, name, priority=10, category="吉利组合"):
    return featured.designate(
        conn, name, category=category, priority=priority, actor="op:test", now=NOW
    )


def test_cards_show_with_engine_prices(conn):
    fresh_empty_sync(conn)
    _designate(conn, "520", priority=30)
    _designate(conn, "love", priority=20)
    cards = featured.public_cards(conn, NOW)
    assert [c["name"] for c in cards] == ["520", "love"]
    assert cards[0]["monthly_minor"] == 8700  # 2900 × 3.0（吉利组合）
    assert cards[0]["address"] == "520@nopei.com"
    assert cards[0]["min_payment_minor"] == 8700  # 最低租期 1 个月
    assert cards[1]["monthly_minor"] == 2850  # 1900 × 1.5（词典词）


def test_temp_held_hides_and_restores(conn):
    fresh_empty_sync(conn)
    _designate(conn, "520")
    result = claims.create_claim(
        conn, "520", NOW, phase="PRE_CHECKOUT", checkout_session_id="other-session"
    )
    assert result.ok
    assert featured.public_cards(conn, NOW) == []
    row = featured.get_row(conn, "520")
    assert row["display_status"] == "TEMP_HELD"
    # 锁过期后恢复展示（投影同步到 later 时刻保持新鲜）
    later = NOW + timedelta(seconds=claims.PRE_CHECKOUT_TTL_SECONDS + 1)
    claims.expire_sweep(conn, later)
    fresh_empty_sync(conn, later)
    cards = featured.public_cards(conn, later)
    assert [c["name"] for c in cards] == ["520"]
    assert featured.get_row(conn, "520")["display_status"] == "FEATURED"


def test_rented_auto_delists_and_no_auto_refill(conn):
    fresh_empty_sync(conn)
    _designate(conn, "520", priority=30)
    _designate(conn, "love", priority=20)
    _designate(conn, "moon", priority=10)
    claims.create_system_claim(conn, "520", "ACCOUNT", NOW, account_id="acc-1")
    cards = featured.public_cards(conn, NOW)
    assert [c["name"] for c in cards] == ["love", "moon"]  # 只剩两张，不补位
    assert featured.get_row(conn, "520")["display_status"] == "RENTED"


def test_reserved_name_becomes_ineligible(conn):
    fresh_empty_sync(conn)
    _designate(conn, "admin")
    assert featured.public_cards(conn, NOW) == []
    assert featured.get_row(conn, "admin")["display_status"] == "INELIGIBLE"


def test_stale_projection_hides_without_status_change(conn):
    _designate(conn, "520")
    # 从未同步：投影未知，卡片不得报可租
    assert featured.public_cards(conn, NOW) == []
    assert featured.get_row(conn, "520")["display_status"] == "FEATURED"


def test_disable_and_redesignate(conn):
    fresh_empty_sync(conn)
    _designate(conn, "520")
    assert featured.disable(conn, "520", reason="ops", actor="op:test", now=NOW)
    assert featured.public_cards(conn, NOW) == []
    _designate(conn, "520")
    assert [c["name"] for c in featured.public_cards(conn, NOW)] == ["520"]


def test_limit_three(conn):
    fresh_empty_sync(conn)
    for i, name in enumerate(["aa1", "bb2", "cc3", "dd4"]):
        _designate(conn, name, priority=100 - i)
    cards = featured.public_cards(conn, NOW)
    assert len(cards) == 3
