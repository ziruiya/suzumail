"""首页展示池 featured_inventory（契约 §I-03/I-04/I-05）。

定案：自动下架＋人工指定补位，绝不自动补位（防未经运营确认的精品
名被意外公开售卖）。本模块提供：
- designate / disable：运营指定与下架（管理侧最小实现，留痕）；
- public_cards：公开读取——逐个展示位按实时状态裁决：正式出租
  （库存投影占用或 ACCOUNT/PAID 归属锁）→自动下架（RENTED）；
  被他人临时锁定（CHECKOUT 锁）→暂时隐藏（TEMP_HELD），锁释放且
  仍可租时自动恢复展示；保留名/不可售→INELIGIBLE 下架。
  卡片价格一律实时取正式价格引擎（compute_monthly），本表不存价。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime

from . import claims as claims_mod
from . import inventory as inventory_mod
from . import pricing as pricing_mod
from . import reserved as reserved_mod
from .db import immediate, parse_iso, utc_iso
from .names import normalize_and_validate

MAX_PUBLIC_CARDS = 3

STATUS_FEATURED = "FEATURED"
STATUS_TEMP_HELD = "TEMP_HELD"
STATUS_RENTED = "RENTED"
STATUS_DISABLED = "DISABLED"
STATUS_INELIGIBLE = "INELIGIBLE"


def get_row(conn: sqlite3.Connection, normalized_address: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM featured_inventory WHERE normalized_address=?",
        (normalized_address,),
    ).fetchone()
    return dict(row) if row is not None else None


def designate(
    conn: sqlite3.Connection,
    raw_name: str,
    *,
    category: str | None,
    priority: int,
    actor: str,
    now: datetime,
) -> dict:
    """指定/更换展示位（同名重复指定＝更新分类与优先级并重新启用）。"""
    name = normalize_and_validate(raw_name)
    if name is None:
        raise ValueError("邮箱名不合法")
    ts = utc_iso(now)
    with immediate(conn):
        existing = get_row(conn, name)
        if existing is None:
            conn.execute(
                "INSERT INTO featured_inventory (id, normalized_address, "
                "display_status, display_priority, feature_category, "
                "enabled_at, disabled_at, disabled_reason, created_by, "
                "updated_by, created_at, updated_at, version) VALUES "
                "(?, ?, 'FEATURED', ?, ?, ?, NULL, NULL, ?, ?, ?, ?, 1)",
                (
                    uuid.uuid4().hex, name, int(priority), category,
                    ts, actor, actor, ts, ts,
                ),
            )
        else:
            conn.execute(
                "UPDATE featured_inventory SET display_status='FEATURED', "
                "display_priority=?, feature_category=?, enabled_at=?, "
                "disabled_at=NULL, disabled_reason=NULL, updated_by=?, "
                "updated_at=?, version=version+1 WHERE normalized_address=?",
                (int(priority), category, ts, actor, ts, name),
            )
    row = get_row(conn, name)
    assert row is not None
    return row


def disable(
    conn: sqlite3.Connection,
    raw_name: str,
    *,
    reason: str,
    actor: str,
    now: datetime,
) -> bool:
    name = normalize_and_validate(raw_name)
    if name is None:
        return False
    ts = utc_iso(now)
    with immediate(conn):
        cur = conn.execute(
            "UPDATE featured_inventory SET display_status='DISABLED', "
            "disabled_at=?, disabled_reason=?, updated_by=?, updated_at=?, "
            "version=version+1 WHERE normalized_address=? "
            "AND display_status IN ('FEATURED', 'TEMP_HELD')",
            (ts, reason, actor, ts, name),
        )
    return cur.rowcount == 1


def _transition(
    conn: sqlite3.Connection, row: dict, status: str, reason: str | None, now: datetime
) -> None:
    ts = utc_iso(now)
    with immediate(conn):
        conn.execute(
            "UPDATE featured_inventory SET display_status=?, disabled_at=?, "
            "disabled_reason=?, updated_at=?, version=version+1 "
            "WHERE id=? AND version=?",
            (
                status,
                ts if status in (STATUS_RENTED, STATUS_DISABLED, STATUS_INELIGIBLE) else row["disabled_at"],
                reason,
                ts,
                row["id"],
                int(row["version"]),
            ),
        )


def _card_for(conn: sqlite3.Connection, row: dict, now: datetime) -> dict | None:
    """单个展示位的实时裁决：返回卡片 dict，或 None（本次不展示）。

    顺带落自动状态流转（RENTED / TEMP_HELD / 恢复 FEATURED /
    INELIGIBLE），与 §I-05 的事件行为表一致。
    """
    name = row["normalized_address"]
    if reserved_mod.is_reserved(conn, name):
        _transition(conn, row, STATUS_INELIGIBLE, "reserved", now)
        return None
    prem = conn.execute(
        "SELECT inventory_policy FROM premium_inventory WHERE normalized_address=?",
        (name,),
    ).fetchone()
    if prem is not None and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
        _transition(conn, row, STATUS_INELIGIBLE, "not_sellable", now)
        return None
    claim = claims_mod.get_claim(conn, name)
    claim_active = (
        claim is not None
        and claim["claim_status"] == "ACTIVE"
        and (
            claim.get("funds_unresolved")
            or claim["expires_at"] is None
            or parse_iso(claim["expires_at"]) > now
        )
    )
    if claim_active and claim is not None and claim["claim_type"] in (
        "ACCOUNT",
        "PAID_PROVISIONING",
    ):
        _transition(conn, row, STATUS_RENTED, "rented", now)
        return None
    if inventory_mod.lookup(conn, name) is not None:
        _transition(conn, row, STATUS_RENTED, "rented", now)
        return None
    if claim_active:
        # 他人临时锁定（预锁/支付锁）：暂时隐藏，不下架
        if row["display_status"] != STATUS_TEMP_HELD:
            _transition(conn, row, STATUS_TEMP_HELD, "temporarily_locked", now)
        return None
    if row["display_status"] == STATUS_TEMP_HELD:
        _transition(conn, row, STATUS_FEATURED, None, now)
    if not inventory_mod.is_fresh(conn, now):
        # 投影过期：不得把未知地址报为可租，本轮不展示（不改状态）
        return None
    try:
        price = pricing_mod.compute_monthly(conn, name)
    except pricing_mod.NotQuotable:
        _transition(conn, row, STATUS_INELIGIBLE, "not_quotable", now)
        return None
    terms = pricing_mod.list_terms(conn)
    min_term = next(
        (t for t in terms if t["months"] == price.minimum_term_months),
        terms[0] if terms else None,
    )
    min_payment = (
        pricing_mod.term_total(price.monthly_minor, min_term["months"], min_term["discount_bps"])
        if min_term
        else price.monthly_minor
    )
    return {
        "name": name,
        "address": f"{name}@nopei.com",
        "category": row["feature_category"],
        "monthly_minor": price.monthly_minor,
        "feature_kind": price.feature_kind,
        "minimum_term_months": price.minimum_term_months,
        "min_payment_minor": min_payment,
        "currency": pricing_mod.CURRENCY,
    }


def public_cards(
    conn: sqlite3.Connection, now: datetime, limit: int = MAX_PUBLIC_CARDS
) -> list[dict]:
    """公开首页卡片（≤limit 张，按优先级降序）。

    只遍历 FEATURED / TEMP_HELD 展示位——下架后不自动补位，空位
    就少展示（§I-05：剩 2/1 个自适应、无库存整区隐藏）。
    """
    rows = conn.execute(
        "SELECT * FROM featured_inventory WHERE display_status IN "
        "('FEATURED', 'TEMP_HELD') ORDER BY display_priority DESC, enabled_at ASC"
    ).fetchall()
    cards: list[dict] = []
    for raw in rows:
        if len(cards) >= limit:
            break
        card = _card_for(conn, dict(raw), now)
        if card is not None:
            cards.append(card)
    return cards
