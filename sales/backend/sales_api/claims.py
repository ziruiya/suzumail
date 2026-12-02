"""锁名 address_claims（契约 §B、§I-04 机制部分）。

一行一地址（normalized_address 主键）；状态流转在 BEGIN IMMEDIATE 事务内完成，
UNIQUE＋写锁保证同名并发只有一个成功。已付款（PAID_PROVISIONING）永不因
TTL 释放。过期释放前，上层可把「有未决资金事件」的地址放进 protected 集合，
sweep 会跳过它们。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import immediate, parse_iso, utc_iso

PRE_CHECKOUT_TTL_SECONDS = 300
CHECKOUT_TTL_SECONDS = 900

CLAIM_TYPES = {"CHECKOUT", "PAID_PROVISIONING", "ACCOUNT", "RESERVED", "TOMBSTONE"}


@dataclass(frozen=True)
class ClaimResult:
    ok: bool
    conflict: bool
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
    if row["claim_status"] != "ACTIVE":
        return False
    if row["expires_at"] is None:
        return True
    return parse_iso(row["expires_at"]) > now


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
    """原子锁名。已有未过期 ACTIVE claim → conflict；过期/已释放行就地复用。"""
    if claim_type not in CLAIM_TYPES:
        raise ValueError(f"未知 claim_type：{claim_type}")
    if ttl_seconds is None:
        ttl_seconds = (
            PRE_CHECKOUT_TTL_SECONDS if phase == "PRE_CHECKOUT" else CHECKOUT_TTL_SECONDS
        )
    expires = utc_iso(now + timedelta(seconds=ttl_seconds))
    ts = utc_iso(now)
    with immediate(conn):
        existing = get_claim(conn, normalized_address)
        if existing is not None and _is_active(existing, now):
            return ClaimResult(ok=False, conflict=True, claim=existing)
        if existing is None:
            conn.execute(
                "INSERT INTO address_claims (normalized_address, claim_type, claim_phase, "
                "claim_status, order_id, account_id, checkout_session_id, locked_at, "
                "expires_at, updated_at, version) "
                "VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, 1)",
                (
                    normalized_address, claim_type, phase, order_id, account_id,
                    checkout_session_id, ts, expires, ts,
                ),
            )
        else:
            conn.execute(
                "UPDATE address_claims SET claim_type=?, claim_phase=?, "
                "claim_status='ACTIVE', order_id=?, account_id=?, checkout_session_id=?, "
                "locked_at=?, expires_at=?, updated_at=?, version=version+1 "
                "WHERE normalized_address=?",
                (
                    claim_type, phase, order_id, account_id, checkout_session_id,
                    ts, expires, ts, normalized_address,
                ),
            )
    return ClaimResult(ok=True, conflict=False, claim=get_claim(conn, normalized_address))


def convert_precheckout_to_checkout(
    conn: sqlite3.Connection,
    normalized_address: str,
    checkout_session_id: str,
    order_id: str | None,
    now: datetime,
) -> bool:
    """同事务把本会话的 PRE_CHECKOUT 预锁原子转正式支付锁（15 分钟），不先释放。"""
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
        conn.execute(
            "UPDATE address_claims SET claim_phase='CHECKOUT', order_id=?, "
            "expires_at=?, updated_at=?, version=version+1 WHERE normalized_address=?",
            (order_id, expires, ts, normalized_address),
        )
    return True


def mark_paid_provisioning(
    conn: sqlite3.Connection,
    normalized_address: str,
    order_id: str | None,
    now: datetime,
) -> bool:
    """付款确认后转 PAID_PROVISIONING 并清除到期时间（永不 TTL 释放）。"""
    ts = utc_iso(now)
    with immediate(conn):
        row = get_claim(conn, normalized_address)
        if row is None or row["claim_status"] != "ACTIVE":
            return False
        conn.execute(
            "UPDATE address_claims SET claim_type='PAID_PROVISIONING', order_id=?, "
            "expires_at=NULL, updated_at=?, version=version+1 WHERE normalized_address=?",
            (order_id, ts, normalized_address),
        )
    return True


def release_claim(
    conn: sqlite3.Connection, normalized_address: str, now: datetime
) -> bool:
    """释放 ACTIVE claim；PAID_PROVISIONING 拒绝释放。"""
    ts = utc_iso(now)
    with immediate(conn):
        row = get_claim(conn, normalized_address)
        if row is None or row["claim_status"] != "ACTIVE":
            return False
        if row["claim_type"] == "PAID_PROVISIONING":
            return False
        conn.execute(
            "UPDATE address_claims SET claim_status='RELEASED', updated_at=?, "
            "version=version+1 WHERE normalized_address=?",
            (ts, normalized_address),
        )
    return True


def expire_sweep(
    conn: sqlite3.Connection,
    now: datetime,
    protected: frozenset[str] | set[str] = frozenset(),
) -> list[str]:
    """把过期 ACTIVE claim 置 EXPIRED，返回被释放的地址名单。

    protected 内的地址跳过（上层在有未决资金事件时传入）；
    PAID_PROVISIONING（expires_at 为 NULL）天然不被扫到。
    """
    released: list[str] = []
    with immediate(conn):
        rows = conn.execute(
            "SELECT normalized_address, expires_at FROM address_claims "
            "WHERE claim_status='ACTIVE' AND expires_at IS NOT NULL"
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
