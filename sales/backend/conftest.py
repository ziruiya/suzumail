"""测试公共夹具：临时文件库＋迁移＋全量种子，固定时钟。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sales_api import capacity, inventory, pricing, reserved

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)


class EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v-test"


def fresh_empty_sync(conn, when: datetime = NOW) -> None:
    """把库存投影同步到新鲜空集（正式锁名入口的新鲜度闸门需要）。"""
    result = inventory.sync_inventory(conn, EmptySource(), when)
    assert result.ok


@pytest.fixture()
def conn(tmp_path):
    from sales_api.db import connect, migrate

    c = connect(tmp_path / "sales-test.db")
    migrate(c)
    pricing.seed_pricing(c)
    reserved.seed_reserved(c, NOW)
    capacity.seed_plan(c)
    capacity.seed_capacity_config(c)
    # 种子默认销售关闭（M-07）；测试夹具模拟运营已显式开启
    capacity.set_config(c, "sales_enabled", "true")
    yield c
    c.close()
