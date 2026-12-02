"""可用性决策：四种结论的触发条件，重点验「投影过期不得报可注册」。"""

from __future__ import annotations

from datetime import timedelta

from sales_api import claims, inventory
from sales_api.availability import (
    AVAILABLE,
    INVALID,
    OCCUPIED,
    UNKNOWN_STALE,
    check_availability,
)
from sales_api.inventory import OccupiedEntry

from conftest import NOW


class EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v1"


def test_invalid(conn):
    assert check_availability(conn, "a..b", NOW) == INVALID
    assert check_availability(conn, "坏名字", NOW) == INVALID


def test_reserved_is_occupied_without_sync(conn):
    assert check_availability(conn, "admin", NOW) == OCCUPIED


def test_unknown_before_any_sync(conn):
    assert check_availability(conn, "someone", NOW) == UNKNOWN_STALE


def test_available_after_fresh_empty_sync(conn):
    inventory.sync_inventory(conn, EmptySource(), NOW)
    assert check_availability(conn, "someone", NOW) == AVAILABLE


def test_stale_projection_refuses_available(conn):
    inventory.sync_inventory(conn, EmptySource(), NOW)
    stale_now = NOW + timedelta(seconds=121)
    # 未知地址：投影过期 → UNKNOWN_STALE，绝不 AVAILABLE
    assert check_availability(conn, "someone", stale_now) == UNKNOWN_STALE


def test_occupied_row_stays_occupied_when_stale(conn):
    class OneSource:
        def list_occupied(self):
            return [OccupiedEntry("taken", "account", "stalwart:account")]

        def source_version(self):
            return "v1"

    inventory.sync_inventory(conn, OneSource(), NOW)
    assert check_availability(conn, "taken", NOW) == OCCUPIED
    assert check_availability(conn, "taken", NOW + timedelta(seconds=3600)) == OCCUPIED


def test_active_claim_is_occupied(conn):
    inventory.sync_inventory(conn, EmptySource(), NOW)
    # 预锁到期释放路径（正式锁默认资金保护、到期不自动释放，见 test_rework_r2）
    claims.create_claim(conn, "desirable", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-av")
    assert check_availability(conn, "desirable", NOW) == OCCUPIED
    # 锁过期并 sweep 后恢复可租（投影仍新鲜的窗口内）
    claims.expire_sweep(conn, NOW + timedelta(seconds=901))
    inventory.sync_inventory(conn, EmptySource(), NOW + timedelta(seconds=901))
    assert check_availability(conn, "desirable", NOW + timedelta(seconds=901)) == AVAILABLE
