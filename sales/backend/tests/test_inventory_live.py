"""库存投影活体同步（SALES-02 义务 1）：真实客户端字段映射全覆盖、
同步失败毒化新鲜度、来源版本随内容变化。"""

from __future__ import annotations

from sales_api import inventory

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client


def _source(emu: JmapEmulator) -> inventory.StalwartInventorySource:
    return inventory.StalwartInventorySource(client=make_client(emu), domain="p0.local")


def test_sync_covers_all_occupancy_kinds(conn):
    emu = JmapEmulator()
    emu.add_account("alice", aliases=["alice2"])
    emu.add_account("bob")
    emu.add_list("team", aliases=["team2"])
    source = _source(emu)
    result = inventory.sync_inventory(conn, source, NOW)
    assert result.ok
    for name in ("alice", "alice2", "bob", "team", "team2"):
        assert inventory.lookup(conn, name) is not None, name
    assert inventory.is_fresh(conn, NOW)


def test_sync_failure_poisons_freshness_and_keeps_projection(conn):
    emu = JmapEmulator()
    emu.add_account("alice")
    source = _source(emu)
    assert inventory.sync_inventory(conn, source, NOW).ok
    emu.method_error_methods.add("x:Account/query")
    failed = inventory.sync_inventory(conn, source, NOW)
    assert not failed.ok
    # 失败后立即不新鲜（不许拿旧成功时间报可注册），旧投影保留
    assert not inventory.is_fresh(conn, NOW)
    assert inventory.lookup(conn, "alice") is not None


def test_source_version_tracks_content(conn):
    emu = JmapEmulator()
    emu.add_account("alice")
    source = _source(emu)
    inventory.sync_inventory(conn, source, NOW)
    v1 = source.source_version()
    inventory.sync_inventory(conn, source, NOW)
    assert source.source_version() == v1  # 内容不变版本不变
    emu.add_account("carol")
    inventory.sync_inventory(conn, source, NOW)
    assert source.source_version() != v1
