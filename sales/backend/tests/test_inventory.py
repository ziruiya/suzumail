"""库存投影：同步、替换、新鲜度窗口、失败不推进成功时间、内部行不被冲掉。"""

from __future__ import annotations

from datetime import timedelta

from sales_api import inventory
from sales_api.inventory import OccupiedEntry

from conftest import NOW


class FakeSource:
    def __init__(self, entries: list[OccupiedEntry], version: str = "v1") -> None:
        self._entries = entries
        self._version = version

    def list_occupied(self) -> list[OccupiedEntry]:
        return list(self._entries)

    def source_version(self) -> str:
        return self._version


class FailingSource:
    def list_occupied(self):
        raise RuntimeError("stalwart unreachable")

    def source_version(self) -> str:
        return "vX"


def test_sync_and_lookup(conn):
    src = FakeSource(
        [
            OccupiedEntry("admin", "account", "stalwart:account"),
            OccupiedEntry("boss", "account", "stalwart:account"),
        ]
    )
    result = inventory.sync_inventory(conn, src, NOW)
    assert result.ok and result.count == 2
    assert inventory.lookup(conn, "admin") is not None
    assert inventory.lookup(conn, "nobody") is None


def test_freshness_window(conn):
    inventory.sync_inventory(conn, FakeSource([]), NOW)
    assert inventory.is_fresh(conn, NOW + timedelta(seconds=119))
    assert inventory.is_fresh(conn, NOW + timedelta(seconds=120))
    assert not inventory.is_fresh(conn, NOW + timedelta(seconds=121))


def test_never_synced_not_fresh(conn):
    assert not inventory.is_fresh(conn, NOW)
    assert inventory.last_successful_sync_at(conn) is None


def test_failed_sync_keeps_old_state(conn):
    inventory.sync_inventory(
        conn, FakeSource([OccupiedEntry("admin", "account", "stalwart:account")]), NOW
    )
    result = inventory.sync_inventory(conn, FailingSource(), NOW + timedelta(seconds=30))
    assert not result.ok
    # 成功时间不推进、旧投影保留
    assert inventory.last_successful_sync_at(conn) == NOW
    assert inventory.lookup(conn, "admin") is not None


def test_sync_replaces_stalwart_rows_but_keeps_internal(conn):
    inventory.upsert_internal_occupancy(
        conn, "cooled", "cooldown", "cooling", "sales:lifecycle", NOW
    )
    inventory.sync_inventory(
        conn, FakeSource([OccupiedEntry("boss", "account", "stalwart:account")]), NOW
    )
    inventory.sync_inventory(
        conn, FakeSource([OccupiedEntry("ceo", "account", "stalwart:account")]),
        NOW + timedelta(seconds=60),
    )
    assert inventory.lookup(conn, "boss") is None       # 上轮 stalwart 行被替换
    assert inventory.lookup(conn, "ceo") is not None
    assert inventory.lookup(conn, "cooled") is not None  # 内部行不被冲掉
