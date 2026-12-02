"""容量准入闸门（契约 §E 的 U-07；R1 返工 M-03/M-07）。

失败关闭（M-07）：销售开关缺失/非 true、既有承诺未知、备份不足、中继
不可确认、宿主不健康——任一成立即拒绝准入。首次初始化销售默认关闭，
须运营显式开启。
原子准入（M-03）：admit_and_reserve 在同一 BEGIN IMMEDIATE 事务内重算并
写入预留，杜绝「先查后订」的并发超售；admission_check 仅作只读预览。
已付容量（PAID）不得经普通释放接口释放，须走退款批准路径。
quota_bytes 按字节精确记账，必须为正整数。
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
REASON_COMMITTED_UNKNOWN = "COMMITTED_UNKNOWN"
REASON_BACKUP_INSUFFICIENT = "BACKUP_INSUFFICIENT"
REASON_RELAY_UNCONFIRMED = "RELAY_UNCONFIRMED"
REASON_INVALID_QUOTA = "INVALID_QUOTA"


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
        # M-07：首次初始化销售默认关闭，运营核完容量/备份/中继后显式开启
        [("sales_enabled", "false"), ("disk_stop_percent", "80")],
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


def _decide(
    conn: sqlite3.Connection,
    new_quota_bytes: int,
    disk: DiskProbe,
    committed_quota_bytes: int | None,
    host_ok: bool,
    backup_ok: bool | None,
    relay_ok: bool | None,
) -> AdmissionResult:
    """准入判定本体（预览与原子入口共用）。任一必要输入缺失/未知即拒绝。"""
    total = disk.total_bytes()
    stop_percent = int(get_config(conn, "disk_stop_percent") or "80")
    limit = total * stop_percent // 100
    committed = committed_quota_bytes if committed_quota_bytes is not None else 0
    projected = (
        disk.used_bytes() + committed + active_reserved_quota(conn) + new_quota_bytes
    )
    if not isinstance(new_quota_bytes, int) or new_quota_bytes <= 0:
        return AdmissionResult(False, REASON_INVALID_QUOTA, projected, limit)
    if get_config(conn, "sales_enabled") != "true":
        return AdmissionResult(False, REASON_SALES_DISABLED, projected, limit)
    if not host_ok:
        return AdmissionResult(False, REASON_HOST_NOT_OK, projected, limit)
    if committed_quota_bytes is None or committed_quota_bytes < 0:
        return AdmissionResult(False, REASON_COMMITTED_UNKNOWN, projected, limit)
    if backup_ok is not True:
        return AdmissionResult(False, REASON_BACKUP_INSUFFICIENT, projected, limit)
    if relay_ok is not True:
        return AdmissionResult(False, REASON_RELAY_UNCONFIRMED, projected, limit)
    if projected > limit:
        return AdmissionResult(False, REASON_DISK_THRESHOLD, projected, limit)
    return AdmissionResult(True, REASON_OK, projected, limit)


def admission_check(
    conn: sqlite3.Connection,
    new_quota_bytes: int,
    disk: DiskProbe,
    committed_quota_bytes: int | None,
    host_ok: bool,
    backup_ok: bool | None = None,
    relay_ok: bool | None = None,
) -> AdmissionResult:
    """只读预览（不落预留）。正式下单必须走 admit_and_reserve 原子入口。"""
    return _decide(
        conn, new_quota_bytes, disk, committed_quota_bytes, host_ok, backup_ok, relay_ok
    )


def admit_and_reserve(
    conn: sqlite3.Connection,
    normalized_address: str,
    quota_bytes: int,
    disk: DiskProbe,
    committed_quota_bytes: int | None,
    host_ok: bool,
    backup_ok: bool | None,
    relay_ok: bool | None,
    now: datetime,
    order_id: str | None = None,
) -> tuple[AdmissionResult, str | None]:
    """原子准入＋预留：同一写事务内重算容量并写入 capacity_reservations。

    并发请求被写锁串行化，后到者看到先到者的预留，杜绝超售（M-03）。
    返回 (判定, 预留 id 或 None)。
    """
    ts = utc_iso(now)
    with immediate(conn):
        result = _decide(
            conn, quota_bytes, disk, committed_quota_bytes, host_ok, backup_ok, relay_ok
        )
        if not result.admitted:
            return result, None
        rid = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO capacity_reservations (id, normalized_address, order_id, "
            "quota_bytes, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'RESERVED', ?, ?)",
            (rid, normalized_address, order_id, quota_bytes, ts, ts),
        )
    return result, rid


def reserve_capacity(
    conn: sqlite3.Connection,
    normalized_address: str,
    quota_bytes: int,
    now: datetime,
    order_id: str | None = None,
) -> str:
    """低层预留写入（不做准入判定）。正式入口是 admit_and_reserve；
    本函数保留给已完成准入判定的内部流程与测试使用。"""
    if not isinstance(quota_bytes, int) or quota_bytes <= 0:
        raise ValueError("quota_bytes 必须为正整数")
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
    """普通释放：只许 RESERVED；PAID 拒绝（须走 release_paid_capacity 退款路径）。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
            "WHERE id=? AND status='RESERVED'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1


def release_paid_capacity(
    conn: sqlite3.Connection,
    reservation_id: str,
    now: datetime,
    refund_approved: bool,
) -> bool:
    """已付容量释放：必须退款已批准（refund_approved=True）才放行。"""
    if not refund_approved:
        return False
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
            "WHERE id=? AND status='PAID'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1
