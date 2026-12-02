"""锁名 address_claims（契约 §B、§I-04；R1 返工 M-01/M-02/M-06）。

一行一地址（normalized_address 主键）。全部状态流转在 BEGIN IMMEDIATE
事务内完成，UNIQUE＋写锁保证同名并发只有一个成功。

归属与代次（M-02）：转正/标记已付款/释放都必须带 expected_version 做条件
更新，旧订单、旧会话的迟到操作改不动新归属的锁。
资金未决（M-01）：funds_unresolved=1 的锁不被 expire_sweep 释放、
create_claim 不可覆盖、release_claim 须显式资金安全裁决（funds_safe）。
资格闸门（M-06）：正式锁名入口在写事务内重查保留名、精品库存、库存投影
占用与新鲜度；未知/过期库存拒绝正式锁名（PRE_CHECKOUT 预锁免新鲜度，
转正时补全量重查）。PAID_PROVISIONING 等永久归属只能经状态流转或
create_system_claim 产生，不得带普通 TTL 直接创建。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import inventory as inventory_mod
from . import reserved as reserved_mod
from .db import immediate, parse_iso, utc_iso

PRE_CHECKOUT_TTL_SECONDS = 300
CHECKOUT_TTL_SECONDS = 900

SYSTEM_CLAIM_TYPES = {"ACCOUNT", "RESERVED", "TOMBSTONE"}

REASON_OK = "OK"
REASON_CONFLICT = "CONFLICT"
REASON_RESERVED = "RESERVED"
REASON_NOT_SELLABLE = "NOT_SELLABLE"
REASON_OCCUPIED_INVENTORY = "OCCUPIED_INVENTORY"
REASON_INVENTORY_STALE = "INVENTORY_STALE"


@dataclass(frozen=True)
class ClaimResult:
    ok: bool
    conflict: bool
    reason: str
    claim: dict | None


def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def get_claim(conn: sqlite3.Connection, normalized_address: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM address_claims WHERE normalized_address=?",
        (normalized_address,),
    ).fetchone()
    return _row_to_dict(row)


def _is_active(row: dict, now: datetime) -> bool:
    """锁是否仍排斥他人：ACTIVE 且（未过期或资金未决）。"""
    if row["claim_status"] != "ACTIVE":
        return False
    if row.get("funds_unresolved"):
        return True
    if row["expires_at"] is None:
        return True
    return parse_iso(row["expires_at"]) > now


def _eligibility(
    conn: sqlite3.Connection, normalized_address: str, phase: str, now: datetime
) -> str:
    """锁名前资格判定（须在写事务内调用）。返回 REASON_* 字符串。"""
    if reserved_mod.is_reserved(conn, normalized_address):
        return REASON_RESERVED
    prem = conn.execute(
        "SELECT inventory_policy FROM premium_inventory WHERE normalized_address=?",
        (normalized_address,),
    ).fetchone()
    if prem is not None and prem["inventory_policy"] in ("RESERVED", "PREMIUM_INQUIRY"):
        return REASON_NOT_SELLABLE
    if inventory_mod.lookup(conn, normalized_address) is not None:
        return REASON_OCCUPIED_INVENTORY
    if phase == "CHECKOUT" and not inventory_mod.is_fresh(conn, now):
        return REASON_INVENTORY_STALE
    return REASON_OK


def create_claim(
    conn: sqlite3.Connection,
    normalized_address: str,
    now: datetime,
    claim_type: str = "CHECKOUT",
    phase: str = "CHECKOUT",
    ttl_seconds: int | None = None,
    order_id: str | None = None,
    account_id: str | None = None,
    checkout_session_id: str | None = None,
) -> ClaimResult:
    """原子锁名（仅 CHECKOUT 类型可经此入口创建）。

    已有未过期/资金未决的 ACTIVE claim → conflict；资格不符 → conflict＋reason。
    """
    if claim_type != "CHECKOUT":
        raise ValueError(
            f"create_claim 只许 CHECKOUT，永久归属走 create_system_claim：{claim_type}"
        )
    if ttl_seconds is None:
        ttl_seconds = (
            PRE_CHECKOUT_TTL_SECONDS if phase == "PRE_CHECKOUT" else CHECKOUT_TTL_SECONDS
        )
    expires = utc_iso(now + timedelta(seconds=ttl_seconds))
    ts = utc_iso(now)
    with immediate(conn):
        existing = get_claim(conn, normalized_address)
        if existing is not None and _is_active(existing, now):
            return ClaimResult(False, True, REASON_CONFLICT, existing)
        reason = _eligibility(conn, normalized_address, phase, now)
        if reason != REASON_OK:
            return ClaimResult(False, True, reason, existing)
        if existing is None:
            conn.execute(
                "INSERT INTO address_claims (normalized_address, claim_type, claim_phase, "
                "claim_status, order_id, account_id, checkout_session_id, locked_at, "
                "expires_at, updated_at, version, funds_unresolved) "
                "VALUES (?, 'CHECKOUT', ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 1, 0)",
                (
                    normalized_address, phase, order_id, account_id,
                    checkout_session_id, ts, expires, ts,
                ),
            )
        else:
            conn.execute(
                "UPDATE address_claims SET claim_type='CHECKOUT', claim_phase=?, "
                "claim_status='ACTIVE', order_id=?, account_id=?, checkout_session_id=?, "
                "locked_at=?, expires_at=?, updated_at=?, version=version+1, "
                "funds_unresolved=0 WHERE normalized_address=?",
                (
                    phase, order_id, account_id, checkout_session_id,
                    ts, expires, ts, normalized_address,
                ),
            )
    return ClaimResult(True, False, REASON_OK, get_claim(conn, normalized_address))


def create_system_claim(
    conn: sqlite3.Connection,
    normalized_address: str,
    claim_type: str,
    now: datetime,
    account_id: str | None = None,
) -> ClaimResult:
    """系统/行政归属锁（ACCOUNT/RESERVED/TOMBSTONE）：无 TTL、不过销售资格闸门。"""
    if claim_type not in SYSTEM_CLAIM_TYPES:
        raise ValueError(f"create_system_claim 不接受的类型：{claim_type}")
    ts = utc_iso(now)
    with immediate(conn):
        existing = get_claim(conn, normalized_address)
        if existing is not None and _is_active(existing, now):
            return ClaimResult(False, True, REASON_CONFLICT, existing)
        if existing is None:
            conn.execute(
                "INSERT INTO address_claims (normalized_address, claim_type, claim_phase, "
                "claim_status, order_id, account_id, checkout_session_id, locked_at, "
                "expires_at, updated_at, version, funds_unresolved) "
                "VALUES (?, ?, 'CHECKOUT', 'ACTIVE', NULL, ?, NULL, ?, NULL, ?, 1, 0)",
                (normalized_address, claim_type, account_id, ts, ts),
            )
        else:
            conn.execute(
                "UPDATE address_claims SET claim_type=?, claim_status='ACTIVE', "
                "account_id=?, expires_at=NULL, updated_at=?, version=version+1, "
                "funds_unresolved=0 WHERE normalized_address=?",
                (claim_type, account_id, ts, normalized_address),
            )
    return ClaimResult(True, False, REASON_OK, get_claim(conn, normalized_address))


def convert_precheckout_to_checkout(
    conn: sqlite3.Connection,
    normalized_address: str,
    checkout_session_id: str,
    order_id: str | None,
    expected_version: int,
    now: datetime,
) -> bool:
    """预锁转正式锁：会话归属＋阶段＋代次全符才转，并在事务内补全量资格重查。"""
    ts = utc_iso(now)
    expires = utc_iso(now + timedelta(seconds=CHECKOUT_TTL_SECONDS))
    with immediate(conn):
        row = get_claim(conn, normalized_address)
        if row is None or not _is_active(row, now):
            return False
        if row["claim_phase"] != "PRE_CHECKOUT" or row["claim_status"] != "ACTIVE":
            return False
        if row["checkout_session_id"] != checkout_session_id:
            return False
        if int(row["version"]) != expected_version:
            return False
        if _eligibility(conn, normalized_address, "CHECKOUT", now) != REASON_OK:
            return False
        cur = conn.execute(
            "UPDATE address_claims SET claim_phase='CHECKOUT', order_id=?, "
            "expires_at=?, updated_at=?, version=version+1 "
            "WHERE normalized_address=? AND version=?",
            (order_id, expires, ts, normalized_address, expected_version),
        )
    return cur.rowcount == 1


def set_funds_unresolved(
    conn: sqlite3.Connection,
    normalized_address: str,
    expected_version: int,
    now: datetime,
) -> bool:
    """支付窗到期且资金状态未知时置未决标志（此后不得过期释放/复用）。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE address_claims SET funds_unresolved=1, updated_at=?, "
            "version=version+1 WHERE normalized_address=? AND version=? "
            "AND claim_status='ACTIVE'",
            (utc_iso(now), normalized_address, expected_version),
        )
    return cur.rowcount == 1


def mark_paid_provisioning(
    conn: sqlite3.Connection,
    normalized_address: str,
    order_id: str,
    expected_version: int,
    now: datetime,
) -> bool:
    """付款确认后转 PAID_PROVISIONING：须订单归属＋正式锁阶段＋代次全符。

    迟到付款若地址已被他人重锁（代次/订单不符）则更新落空，绝不抢占。
    """
    ts = utc_iso(now)
    with immediate(conn):
        cur = conn.execute(
            "UPDATE address_claims SET claim_type='PAID_PROVISIONING', order_id=?, "
            "expires_at=NULL, funds_unresolved=0, updated_at=?, version=version+1 "
            "WHERE normalized_address=? AND version=? AND claim_status='ACTIVE' "
            "AND claim_phase='CHECKOUT' AND (order_id IS NULL OR order_id=?)",
            (order_id, ts, normalized_address, expected_version, order_id),
        )
    return cur.rowcount == 1


def release_claim(
    conn: sqlite3.Connection,
    normalized_address: str,
    expected_version: int,
    now: datetime,
    funds_safe: bool = False,
) -> bool:
    """释放 ACTIVE claim：须代次相符；PAID_PROVISIONING 拒绝；
    funds_unresolved 的锁须 funds_safe=True（已记录的资金安全裁决）才放行。"""
    ts = utc_iso(now)
    with immediate(conn):
        row = get_claim(conn, normalized_address)
        if row is None or row["claim_status"] != "ACTIVE":
            return False
        if int(row["version"]) != expected_version:
            return False
        if row["claim_type"] == "PAID_PROVISIONING":
            return False
        if row.get("funds_unresolved") and not funds_safe:
            return False
        cur = conn.execute(
            "UPDATE address_claims SET claim_status='RELEASED', updated_at=?, "
            "version=version+1 WHERE normalized_address=? AND version=?",
            (ts, normalized_address, expected_version),
        )
    return cur.rowcount == 1


def expire_sweep(
    conn: sqlite3.Connection,
    now: datetime,
    protected: frozenset[str] | set[str] = frozenset(),
) -> list[str]:
    """过期 ACTIVE claim 置 EXPIRED，返回释放名单。

    跳过：protected 集合内的地址、funds_unresolved=1 的锁（M-01 持久化保护）、
    expires_at 为 NULL 的永久锁（PAID_PROVISIONING 等）。
    """
    released: list[str] = []
    with immediate(conn):
        rows = conn.execute(
            "SELECT normalized_address, expires_at FROM address_claims "
            "WHERE claim_status='ACTIVE' AND expires_at IS NOT NULL "
            "AND funds_unresolved=0"
        ).fetchall()
        ts = utc_iso(now)
        for row in rows:
            addr = row["normalized_address"]
            if addr in protected:
                continue
            if parse_iso(row["expires_at"]) <= now:
                conn.execute(
                    "UPDATE address_claims SET claim_status='EXPIRED', updated_at=?, "
                    "version=version+1 WHERE normalized_address=?",
                    (ts, addr),
                )
                released.append(addr)
    return released
