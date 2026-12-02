"""库存投影 address_inventory（契约 §B）。

只存「已知占用」行，无行＝未知。Stalwart 侧经同步全量替换 stalwart:* 来源行；
Sales 内部来源行（source_ref 非 stalwart: 前缀）由内部事务维护，同步不动。
新鲜度：距 last_successful_sync_at 超过 120 秒即 stale——stale 时未知地址
不得报可注册（见 availability.py）。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import httpx

from .db import immediate, utc_iso

FRESH_WINDOW_SECONDS = 120
STALWART_SOURCE_PREFIX = "stalwart:"


@dataclass(frozen=True)
class OccupiedEntry:
    address: str  # 已规范化的本地名（不含域名）
    occupancy_type: str  # account / alias / list
    source_ref: str  # 如 stalwart:account


class InventorySource(Protocol):
    def list_occupied(self) -> list[OccupiedEntry]: ...

    def source_version(self) -> str: ...


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    count: int
    error: str | None


def _ensure_state_row(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO inventory_sync_state (id) VALUES (1)"
    )


def sync_inventory(
    conn: sqlite3.Connection,
    source: InventorySource,
    now: datetime,
    started_at: datetime | None = None,
) -> SyncResult:
    """全量同步 Stalwart 占用到投影。

    失败处理（M-04-R1）：真实同步失败记 last_attempt（时间＋ok=0）并毒化
    新鲜度——is_fresh 立即转假，未知地址回落 UNKNOWN_STALE，不再按旧成功
    时间报新鲜；旧投影保留。superseded（迟到作废）不记 attempt，不毒化
    已落库的新快照。
    防迟到覆盖（M-04）：若在本轮同步开始（started_at，默认 now）之后已有
    更新的成功同步落库，本轮结果作废（superseded），不覆盖新快照。
    占用记录按（地址＋来源）复合主键并存，同步只替换 stalwart:* 来源行，
    内部来源（墓碑/冷却等）不被冲掉，查询取并集。
    """
    _ensure_state_row(conn)
    ts = utc_iso(now)
    started = started_at or now
    try:
        entries = source.list_occupied()
        version = source.source_version()
    except Exception as exc:  # 来源不可用：保留旧投影，记录失败尝试并毒化新鲜度
        with immediate(conn):
            conn.execute(
                "UPDATE inventory_sync_state SET last_error=?, last_attempt_at=?, "
                "last_attempt_ok=0 WHERE id=1",
                (f"{type(exc).__name__}: {exc}", ts),
            )
        return SyncResult(ok=False, count=0, error=str(exc))
    with immediate(conn):
        last = last_successful_sync_at(conn)
        if last is not None and last > started:
            conn.execute(
                "UPDATE inventory_sync_state SET last_error=? WHERE id=1",
                ("superseded by newer sync",),
            )
            return SyncResult(ok=False, count=0, error="superseded")
        conn.execute(
            "DELETE FROM address_inventory WHERE source_ref LIKE ?",
            (STALWART_SOURCE_PREFIX + "%",),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO address_inventory "
            "(normalized_address, occupancy_type, occupancy_status, source_ref, "
            " source_version, synced_at, updated_at) "
            "VALUES (?, ?, 'occupied', ?, ?, ?, ?)",
            [
                (e.address, e.occupancy_type, e.source_ref, version, ts, ts)
                for e in entries
            ],
        )
        conn.execute(
            "UPDATE inventory_sync_state SET last_successful_sync_at=?, "
            "last_source_version=?, last_error=NULL, last_attempt_at=?, "
            "last_attempt_ok=1 WHERE id=1",
            (ts, version, ts),
        )
    return SyncResult(ok=True, count=len(entries), error=None)


def upsert_internal_occupancy(
    conn: sqlite3.Connection,
    address: str,
    occupancy_type: str,
    occupancy_status: str,
    source_ref: str,
    now: datetime,
) -> None:
    """Sales 内部来源（如生命周期/墓碑）在内部事务里维护投影行。"""
    ts = utc_iso(now)
    conn.execute(
        "INSERT OR REPLACE INTO address_inventory "
        "(normalized_address, occupancy_type, occupancy_status, source_ref, "
        " source_version, synced_at, updated_at) VALUES (?, ?, ?, ?, NULL, ?, ?)",
        (address, occupancy_type, occupancy_status, source_ref, ts, ts),
    )


def lookup(conn: sqlite3.Connection, normalized_address: str) -> sqlite3.Row | None:
    """任一来源的占用行（并集语义）：有行即占用。"""
    return conn.execute(
        "SELECT * FROM address_inventory WHERE normalized_address=? LIMIT 1",
        (normalized_address,),
    ).fetchone()


def lookup_all(conn: sqlite3.Connection, normalized_address: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM address_inventory WHERE normalized_address=?",
        (normalized_address,),
    ).fetchall()


def last_successful_sync_at(conn: sqlite3.Connection) -> datetime | None:
    _ensure_state_row(conn)
    row = conn.execute(
        "SELECT last_successful_sync_at FROM inventory_sync_state WHERE id=1"
    ).fetchone()
    if row is None or row["last_successful_sync_at"] is None:
        return None
    from .db import parse_iso

    return parse_iso(row["last_successful_sync_at"])


def is_fresh(
    conn: sqlite3.Connection, now: datetime, window_seconds: int = FRESH_WINDOW_SECONDS
) -> bool:
    """新鲜 = 最近一次同步尝试成功且成功时间在窗口内（M-04-R1）。

    最近一次尝试失败（last_attempt_ok=0）即不新鲜，哪怕旧成功时间还在
    窗口内；attempt 字段为空（旧版数据）同样按不新鲜处理（失败关闭）。
    """
    _ensure_state_row(conn)
    row = conn.execute(
        "SELECT last_successful_sync_at, last_attempt_ok "
        "FROM inventory_sync_state WHERE id=1"
    ).fetchone()
    if row is None or row["last_successful_sync_at"] is None:
        return False
    if row["last_attempt_ok"] != 1:
        return False
    from .db import parse_iso

    last = parse_iso(row["last_successful_sync_at"])
    return (now - last).total_seconds() <= window_seconds


class StalwartInventorySource:
    """经 Stalwart 管理（JMAP）API 列账户/别名占用。

    基址与令牌从环境变量读（SALES_STALWART_API_URL / SALES_STALWART_API_TOKEN）。
    字段映射按 x:Account 对象的 name 与 aliases 防御性提取；确切字段形态
    待 SALES-02 在 p0 测试栈实证后收紧（见 README 的 TODO）。
    """

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        domain: str = "nopei.com",
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("SALES_STALWART_API_URL", "")).rstrip("/")
        self.token = token or os.environ.get("SALES_STALWART_API_TOKEN", "")
        self.domain = domain
        self.timeout = timeout
        self._version = "unknown"

    def _local_part(self, value: str) -> str | None:
        value = value.strip().lower()
        suffix = "@" + self.domain
        if value.endswith(suffix):
            return value[: -len(suffix)]
        return None

    def list_occupied(self) -> list[OccupiedEntry]:
        if not self.base_url:
            raise RuntimeError("SALES_STALWART_API_URL 未配置")
        payload = {
            "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
            "methodCalls": [
                ["x:Account/query", {"limit": None}, "q"],
                [
                    "x:Account/get",
                    {
                        "#ids": {
                            "resultOf": "q",
                            "name": "x:Account/query",
                            "path": "/ids",
                        }
                    },
                    "g",
                ],
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        resp = httpx.post(
            f"{self.base_url}/jmap", json=payload, headers=headers, timeout=self.timeout
        )
        resp.raise_for_status()
        data = resp.json()
        entries: list[OccupiedEntry] = []
        for call in data.get("methodResponses", []):
            if call[0] != "x:Account/get":
                continue
            for obj in call[1].get("list", []):
                name = obj.get("name") or obj.get("email") or ""
                local = self._local_part(str(name))
                if local:
                    entries.append(
                        OccupiedEntry(local, "account", "stalwart:account")
                    )
                for alias in obj.get("aliases", []) or []:
                    if isinstance(alias, dict):
                        alias = alias.get("name") or alias.get("email") or ""
                    local = self._local_part(str(alias))
                    if local:
                        entries.append(
                            OccupiedEntry(local, "alias", "stalwart:alias")
                        )
        self._version = data.get("sessionState", "unknown")
        return entries

    def source_version(self) -> str:
        return str(self._version)
