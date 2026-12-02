"""测试公共夹具：临时文件库＋迁移＋全量种子，固定时钟。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sales_api import capacity, pricing, reserved
from sales_api.db import connect, migrate

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "sales-test.db")
    migrate(c)
    pricing.seed_pricing(c)
    reserved.seed_reserved(c, NOW)
    capacity.seed_plan(c)
    capacity.seed_capacity_config(c)
    yield c
    c.close()
