"""可用性决策（契约 §B 对外口径的后端结论层）。

只输出结论枚举，不泄露占用类别/所有者/租期：
- INVALID：名字不符合规则
- OCCUPIED：保留名 / 投影占用 / 活跃锁名 / 不可售精品库存，任一命中（统一口径）
- AVAILABLE：未命中且库存投影新鲜（≤120 秒）
- UNKNOWN_STALE：未命中但投影过期或从未同步——不得报可注册
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from . import claims as claims_mod
from . import inventory as inventory_mod
from . import reserved as reserved_mod
from .names import normalize_and_validate
from .db import parse_iso

INVALID = "INVALID"
OCCUPIED = "OCCUPIED"
AVAILABLE = "AVAILABLE"
UNKNOWN_STALE = "UNKNOWN_STALE"


def check_availability(
    conn: sqlite3.Connection,
    raw_name: str,
    now: datetime,
    ignore_session_claim: str | None = None,
) -> str:
    name = normalize_and_validate(raw_name)
    if name is None:
        return INVALID
    if reserved_mod.is_reserved(conn, name):
        return OCCUPIED
    prem = conn.execute(
        "SELECT inventory_policy FROM premium_inventory WHERE normalized_address=?",
        (name,),
    ).fetchone()
    if prem is not None and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
        return OCCUPIED
    claim = claims_mod.get_claim(conn, name)
    if claim is not None and claim["claim_status"] == "ACTIVE":
        # 资金未决的锁即使已过 TTL 也保持占用（M-01），不得报可注册
        if (
            claim.get("funds_unresolved")
            or claim["expires_at"] is None
            or parse_iso(claim["expires_at"]) > now
        ):
            # 仅豁免「本人有效预锁本身」这一项占用来源（M-05-R1-R1）：
            # 保留名/精品政策/权威库存/新鲜度等其余硬门照常执行
            own_preclaim = (
                ignore_session_claim is not None
                and claim.get("checkout_session_id") == ignore_session_claim
                and claim.get("claim_type") == "CHECKOUT"
                and claim.get("claim_phase") == "PRE_CHECKOUT"
                and not claim.get("funds_unresolved")
                and claim["expires_at"] is not None
                and parse_iso(claim["expires_at"]) > now
            )
            if not own_preclaim:
                return OCCUPIED
    if inventory_mod.lookup(conn, name) is not None:
        return OCCUPIED
    if inventory_mod.is_fresh(conn, now):
        return AVAILABLE
    return UNKNOWN_STALE
