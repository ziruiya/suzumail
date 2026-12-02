"""R1 返工验收（GPT 冻结的 R2 最低新增测试清单，逐项对应 M-01～M-07）。"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from sales_api import capacity, claims, inventory, pricing
from sales_api.availability import OCCUPIED, check_availability
from sales_api.db import connect
from sales_api.inventory import OccupiedEntry
from sales_api.names import normalize_and_validate
from sales_api.pricing import BelowMinimumTerm, PricingVersionConflict, quote
from sales_api.seed_data import seed_all

from conftest import NOW, fresh_empty_sync
from test_capacity import DISK, make_inputs


class ListSource:
    def __init__(self, entries):
        self._entries = entries

    def list_occupied(self):
        return list(self._entries)

    def source_version(self):
        return "v-rework"


# ---- M-01：资金未决保护持久化 ----

def test_funds_unresolved_blocks_sweep_reuse_and_availability(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(
        conn, "fundsname", NOW, ttl_seconds=60, checkout_session_id="sess-f", order_id="SM-F1"
    )
    assert claims.set_funds_unresolved(conn, "fundsname", r.claim["version"], NOW)
    later = NOW + timedelta(seconds=61)
    assert claims.expire_sweep(conn, later) == []
    r2 = claims.create_claim(conn, "fundsname", later, order_id="SM-F2")
    assert not r2.ok and r2.conflict
    assert check_availability(conn, "fundsname", later) == OCCUPIED
    # 显式资金安全裁决后才可释放（且须归属相符）
    ver = claims.get_claim(conn, "fundsname")["version"]
    assert (
        claims.release_claim(conn, "fundsname", ver, later, owner_ref="sess-f")
        is False
    )
    assert (
        claims.release_claim(
            conn, "fundsname", ver, later, owner_ref="sess-f", funds_safe=True
        )
        is True
    )


# ---- M-02：归属与代次 ----

def test_late_operations_cannot_touch_new_owner(conn):
    fresh_empty_sync(conn)
    # A 的预锁到期释放后，B 正式锁定同名
    ra = claims.create_claim(
        conn, "shared-name", NOW, phase="PRE_CHECKOUT",
        checkout_session_id="sess-a", ttl_seconds=60,
    )
    a_version = ra.claim["version"]
    later = NOW + timedelta(seconds=61)
    assert claims.expire_sweep(conn, later) == ["shared-name"]
    fresh_empty_sync(conn, later)
    rb = claims.create_claim(conn, "shared-name", later, order_id="SM-B")
    assert rb.ok
    # A 的迟到付款（旧代次＋旧订单）不得把 B 的锁改成 A 的已付款锁
    assert not claims.mark_paid_provisioning(
        conn, "shared-name", "SM-A", a_version, later
    )
    # A 的迟到释放（旧代次＋冒用 B 的订单号）同样无效
    assert not claims.release_claim(
        conn, "shared-name", a_version, later, owner_ref="SM-B", funds_safe=True
    )
    row = claims.get_claim(conn, "shared-name")
    assert row["claim_type"] == "CHECKOUT" and row["order_id"] == "SM-B"
    # B 本人按当前代次标记已付款则成功，且重复通知幂等
    assert claims.mark_paid_provisioning(
        conn, "shared-name", "SM-B", row["version"], later
    )
    ver = claims.get_claim(conn, "shared-name")["version"]
    assert claims.mark_paid_provisioning(conn, "shared-name", "SM-B", ver, later)


def test_permanent_claim_types_have_no_ttl(conn):
    r = claims.create_system_claim(conn, "admin-owned", "ACCOUNT", NOW, account_id="acc-1")
    assert r.ok and r.claim["expires_at"] is None
    far = NOW + timedelta(days=365)
    assert claims.expire_sweep(conn, far) == []
    with pytest.raises(ValueError):
        claims.create_claim(conn, "sneaky", NOW, claim_type="PAID_PROVISIONING")


# ---- M-03：容量原子准入 ----

def test_admit_and_reserve_atomic(conn):
    res, rid = capacity.admit_and_reserve(
        conn, "atomic-name", 5_000, DISK, make_inputs(), NOW
    )
    assert res.admitted and rid is not None
    assert capacity.active_reserved_quota(conn) == 5_000
    res2, rid2 = capacity.admit_and_reserve(
        conn, "atomic-name-2", 75_000, DISK, make_inputs(), NOW
    )
    assert not res2.admitted and rid2 is None
    assert capacity.active_reserved_quota(conn) == 5_000  # 拒绝不落预留


def test_concurrent_last_capacity_single_winner(tmp_path):
    db_path = tmp_path / "cap-race.db"
    seed_all(db_path, NOW)
    c0 = connect(db_path)
    capacity.set_config(c0, "sales_enabled", "true")
    c0.close()

    class TightDisk:
        def total_bytes(self):
            return 100_000_000

        def used_bytes(self):
            return 55_000_000  # 80% 上限 80M，只容一个 20M 预留

    results: list[bool] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        c = connect(db_path)
        try:
            res, _rid = capacity.admit_and_reserve(
                c, f"buyer-{i}", 20_000_000, TightDisk(), make_inputs(), NOW
            )
            with lock:
                results.append(res.admitted)
        finally:
            c.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for ok in results if ok) == 1


def test_paid_capacity_release_requires_refund_path(conn):
    res, rid = capacity.admit_and_reserve(
        conn, "paidcap", 1_000, DISK, make_inputs(), NOW
    )
    assert res.admitted and rid is not None
    assert capacity.mark_paid_capacity(conn, rid, NOW)
    assert capacity.release_capacity(conn, rid, NOW) is False
    assert (
        capacity.release_paid_capacity(conn, rid, NOW, compensation_approved=False)
        is False
    )
    assert (
        capacity.release_paid_capacity(conn, rid, NOW, compensation_approved=True)
        is True
    )


# ---- M-04：投影并集与防迟到覆盖 ----

def test_internal_tombstone_survives_stalwart_collision(conn):
    inventory.upsert_internal_occupancy(
        conn, "gone", "tombstone", "deleted", "sales:lifecycle", NOW
    )
    inventory.sync_inventory(
        conn, ListSource([OccupiedEntry("gone", "account", "stalwart:account")]), NOW
    )
    assert len(inventory.lookup_all(conn, "gone")) == 2  # 两来源并存
    inventory.sync_inventory(conn, ListSource([]), NOW + timedelta(seconds=60))
    rows = inventory.lookup_all(conn, "gone")
    assert len(rows) == 1 and rows[0]["occupancy_type"] == "tombstone"
    assert check_availability(conn, "gone", NOW + timedelta(seconds=60)) == OCCUPIED


def test_superseded_sync_does_not_overwrite(conn):
    inventory.sync_inventory(
        conn, ListSource([OccupiedEntry("newer", "account", "stalwart:account")]),
        NOW + timedelta(seconds=100),
    )
    stale = inventory.sync_inventory(
        conn,
        ListSource([OccupiedEntry("older", "account", "stalwart:account")]),
        NOW + timedelta(seconds=200),
        started_at=NOW,  # 本轮开始早于已落库的成功同步
    )
    assert not stale.ok and stale.error == "superseded"
    assert inventory.lookup(conn, "newer") is not None
    assert inventory.lookup(conn, "older") is None


# ---- M-05：价表版本不可变、最低租期、快照完整 ----

def test_same_version_price_change_rejected(conn):
    pricing.seed_pricing(conn)  # 与种子一致：幂等无异常
    conn.execute(
        "UPDATE pricing_tiers SET base_monthly_minor=1 "
        "WHERE pricing_version=? AND tier_code='len3'",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    with pytest.raises(PricingVersionConflict):
        pricing.seed_pricing(conn)


def test_below_minimum_term_rejected(conn):
    conn.execute(
        "INSERT INTO premium_inventory (normalized_address, inventory_policy, "
        "manual_monthly_minor, minimum_term_months, display_enabled, updated_at) "
        "VALUES ('longmin', 'PUBLIC', NULL, 6, 0, '2026-12-02T00:00:00+00:00')"
    )
    with pytest.raises(BelowMinimumTerm):
        quote(conn, "longmin", "month", NOW)
    assert quote(conn, "longmin", "half", NOW).quoted_amount_minor > 0


def test_snapshot_binds_plan_currency_quota(conn):
    q = quote(conn, "739", "month", NOW)
    row = conn.execute(
        "SELECT * FROM pricing_quotes WHERE quote_id=?", (q.quote_id,)
    ).fetchone()
    assert row["plan_code"] == "mail20"
    assert row["plan_version"] == 1
    assert row["quota_bytes"] == 20_000_000_000
    assert row["currency"] == "CNY"


# ---- M-06：锁名资格闸门与 Unicode 绕过 ----

def test_reserved_and_unicode_claims_rejected(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(conn, "admin", NOW, order_id="SM-X")
    assert not r.ok and r.reason == claims.REASON_RESERVED
    r2 = claims.create_claim(conn, "postmaster", NOW, order_id="SM-X")
    assert not r2.ok and r2.reason == claims.REASON_RESERVED
    # 开尔文符号 K(U+212A) 先验 ASCII：不得被 lower 成 k 绕过
    assert normalize_and_validate("K") is None
    assert normalize_and_validate("Kelvin") is None


def test_stale_inventory_blocks_formal_claim(conn):
    # 从未同步：正式锁与预锁都被新鲜度闸门拒绝（M-06-R1：两种锁均须新鲜）
    r = claims.create_claim(conn, "unknownname", NOW, order_id="SM-U1")
    assert not r.ok and r.reason == claims.REASON_INVENTORY_STALE
    rp = claims.create_claim(
        conn, "unknownname", NOW, phase="PRE_CHECKOUT", checkout_session_id="s-1"
    )
    assert not rp.ok and rp.reason == claims.REASON_INVENTORY_STALE
    # 新鲜时预锁成功，但投影变旧后转正被闸门拦下
    fresh_empty_sync(conn)
    rp2 = claims.create_claim(
        conn, "unknownname", NOW, phase="PRE_CHECKOUT", checkout_session_id="s-1"
    )
    assert rp2.ok
    stale_at = NOW + timedelta(seconds=121)
    assert not claims.convert_precheckout_to_checkout(
        conn, "unknownname", "s-1", "SM-LATE", rp2.claim["version"], stale_at
    )


def test_inventory_occupied_blocks_claim(conn):
    inventory.sync_inventory(
        conn, ListSource([OccupiedEntry("taken", "account", "stalwart:account")]), NOW
    )
    r = claims.create_claim(conn, "taken", NOW, order_id="SM-TK")
    assert not r.ok and r.reason == claims.REASON_OCCUPIED_INVENTORY


# ---- M-07：容量失败关闭 ----

def test_capacity_missing_inputs_fail_closed(conn):
    r = capacity.admission_check(
        conn, 1_000, DISK, make_inputs(committed_quota_bytes=None), NOW
    )
    assert not r.admitted and r.reason == capacity.REASON_COMMITTED_UNKNOWN
    r = capacity.admission_check(conn, 1_000, DISK, make_inputs(backup_ok=None), NOW)
    assert not r.admitted and r.reason == capacity.REASON_BACKUP_INSUFFICIENT
    r = capacity.admission_check(conn, 1_000, DISK, make_inputs(relay_ok=None), NOW)
    assert not r.admitted and r.reason == capacity.REASON_RELAY_UNCONFIRMED


def test_sales_default_closed_on_fresh_seed(tmp_path):
    db_path = tmp_path / "fresh.db"
    seed_all(db_path, NOW)
    c = connect(db_path)
    try:
        r = capacity.admission_check(c, 1_000, DISK, make_inputs(), NOW)
        assert not r.admitted and r.reason == capacity.REASON_SALES_DISABLED
    finally:
        c.close()
