"""容量准入闸门（契约 §E 的 U-07）。

下单前核算：磁盘物理用量＋既有承诺配额（committed，调用方注入）＋本库活跃
预留（RESERVED/PAID）＋本次新配额，投影不得越过 disk_stop_percent（默认 80%）。
quota_bytes 按字节精确记账，不做 GB/GiB 换算。
"""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .db import immediate, utc_iso

DEFAULT_PLAN_CODE = "mail20"
DEFAULT_PLAN_QUOTA_BYTES = 20_000_000_000  # 20GB 的字节精确定义（见 README 对账说明）

REASON_OK = "OK"
REASON_SALES_DISABLED = "SALES_DISABLED"
REASON_HOST_NOT_OK = "HOST_NOT_OK"
REASON_DISK_THRESHOLD = "DISK_THRESHOLD"


class DiskProbe(Protocol):
    def total_bytes(self) -> int: ...

    def used_bytes(self) -> int: ...


class OsDiskProbe:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)

    def total_bytes(self) -> int:
        return shutil.disk_usage(self.path).total

    def used_bytes(self) -> int:
        return shutil.disk_usage(self.path).used


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reason: str
    projected_used_bytes: int
    limit_bytes: int


def seed_capacity_config(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO capacity_config (key, value) VALUES (?, ?)",
        [("sales_enabled", "true"), ("disk_stop_percent", "80")],
    )


def seed_plan(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO plans (code, version, quota_bytes, enabled) "
        "VALUES (?, 1, ?, 1)",
        (DEFAULT_PLAN_CODE, DEFAULT_PLAN_QUOTA_BYTES),
    )


def get_config(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM capacity_config WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row is not None else None


def set_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO capacity_config (key, value) VALUES (?, ?)",
        (key, value),
    )


def active_reserved_quota(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(quota_bytes), 0) AS s FROM capacity_reservations "
        "WHERE status IN ('RESERVED', 'PAID')"
    ).fetchone()
    return int(row["s"])


def admission_check(
    conn: sqlite3.Connection,
    new_quota_bytes: int,
    disk: DiskProbe,
    committed_quota_bytes: int,
    host_ok: bool,
) -> AdmissionResult:
    """容量准入判定。committed_quota_bytes＝库外既有承诺（Stalwart 现有账户配额
    合计等），由调用方注入；SALES-02 起接 mail_accounts 实算。"""
    total = disk.total_bytes()
    stop_percent = int(get_config(conn, "disk_stop_percent") or "80")
    limit = total * stop_percent // 100
    projected = (
        disk.used_bytes()
        + committed_quota_bytes
        + active_reserved_quota(conn)
        + new_quota_bytes
    )
    if (get_config(conn, "sales_enabled") or "true") != "true":
        return AdmissionResult(False, REASON_SALES_DISABLED, projected, limit)
    if not host_ok:
        return AdmissionResult(False, REASON_HOST_NOT_OK, projected, limit)
    if projected > limit:
        return AdmissionResult(False, REASON_DISK_THRESHOLD, projected, limit)
    return AdmissionResult(True, REASON_OK, projected, limit)


def reserve_capacity(
    conn: sqlite3.Connection,
    normalized_address: str,
    quota_bytes: int,
    now: datetime,
    order_id: str | None = None,
) -> str:
    rid = uuid.uuid4().hex
    ts = utc_iso(now)
    with immediate(conn):
        conn.execute(
            "INSERT INTO capacity_reservations (id, normalized_address, order_id, "
            "quota_bytes, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'RESERVED', ?, ?)",
            (rid, normalized_address, order_id, quota_bytes, ts, ts),
        )
    return rid


def mark_paid_capacity(conn: sqlite3.Connection, reservation_id: str, now: datetime) -> bool:
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='PAID', updated_at=? "
            "WHERE id=? AND status='RESERVED'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1


def release_capacity(conn: sqlite3.Connection, reservation_id: str, now: datetime) -> bool:
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
            "WHERE id=? AND status IN ('RESERVED', 'PAID')",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1
