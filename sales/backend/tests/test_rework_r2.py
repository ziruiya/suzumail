"""R2 返工验收（GPT R2 裁决的残余 -R1 项定向反例，逐项对应）。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from sales_api import capacity, claims, inventory, pricing
from sales_api.availability import AVAILABLE, UNKNOWN_STALE, check_availability
from sales_api.db import MIGRATIONS_DIR, connect, immediate, migrate
from sales_api.inventory import OccupiedEntry
from sales_api.pricing import BelowMinimumTerm, quote

from conftest import NOW, fresh_empty_sync
from test_capacity import DISK, make_inputs
from test_rework import ListSource


class FailingSource:
    def list_occupied(self):
        raise RuntimeError("source down")

    def source_version(self):
        return "v-fail"


# ---- M-01-R1：正式锁默认受保护，到期不释放不复用 ----

def test_checkout_claim_protected_by_default(conn):
    fresh_empty_sync(conn)
    claims.create_claim(conn, "defname", NOW, ttl_seconds=60, order_id="SM-D1")
    later = NOW + timedelta(seconds=61)
    # 未调用任何 set_funds_unresolved：默认保护下 sweep 不释放
    assert claims.expire_sweep(conn, later) == []
    r = claims.create_claim(conn, "defname", later, order_id="SM-OTHER")
    assert not r.ok and r.conflict
    from sales_api.availability import OCCUPIED

    assert check_availability(conn, "defname", later) == OCCUPIED


# ---- M-02-R1：归属联合约束 ----

def test_release_and_paid_require_exact_ownership(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(
        conn, "ownname", NOW, order_id="SM-1", checkout_session_id="sess-1"
    )
    v = r.claim["version"]
    # 错误订单/无归属释放全拒
    assert not claims.release_claim(
        conn, "ownname", v, NOW, owner_ref="SM-WRONG", funds_safe=True
    )
    assert not claims.release_claim(conn, "ownname", v, NOW, funds_safe=True)
    # 错误订单标记已付款被拒
    assert not claims.mark_paid_provisioning(conn, "ownname", "SM-WRONG", v, NOW)
    # 无订单正式锁在创建入口即被拒绝（M-02-R1-R1 阶段归属不变量）：
    # 不存在可被任何订单认领的无主锁
    with pytest.raises(ValueError):
        claims.create_claim(conn, "noorder", NOW)
    # 行政归属（ACCOUNT）不得经销售释放路径释放
    rs = claims.create_system_claim(conn, "sysname", "ACCOUNT", NOW, account_id="a-1")
    assert not claims.release_claim(
        conn, "sysname", rs.claim["version"], NOW, owner_ref="a-1", funds_safe=True
    )
    # 转正必须带订单
    rp = claims.create_claim(
        conn, "convname", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-9"
    )
    with pytest.raises(ValueError):
        claims.convert_precheckout_to_checkout(
            conn, "convname", "sess-9", None, rp.claim["version"], NOW
        )


# ---- M-03-R1：无公开无准入预留入口；共同事务可统一回滚 ----

def test_no_public_ungated_reserve_and_joint_transaction(conn):
    assert not hasattr(capacity, "reserve_capacity")
    fresh_empty_sync(conn)
    # 共同事务中途失败：锁名与容量预留一起回滚
    with pytest.raises(RuntimeError):
        with immediate(conn):
            r = claims.create_claim(conn, "jointname", NOW, order_id="SM-J1")
            assert r.ok
            res, rid = capacity.admit_and_reserve(
                conn, "jointname", 5_000, DISK, make_inputs(), NOW, order_id="SM-J1"
            )
            assert res.admitted and rid is not None
            raise RuntimeError("downstream failure")
    assert claims.get_claim(conn, "jointname") is None
    assert capacity.active_reserved_quota(conn) == 0
    # 共同事务成功：两者一起落库
    with immediate(conn):
        assert claims.create_claim(conn, "jointname", NOW, order_id="SM-J1").ok
        res, rid = capacity.admit_and_reserve(
            conn, "jointname", 5_000, DISK, make_inputs(), NOW, order_id="SM-J1"
        )
        assert res.admitted and rid is not None
    assert claims.get_claim(conn, "jointname") is not None
    assert capacity.active_reserved_quota(conn) == 5_000


# ---- M-04-R1：同步失败毒化新鲜度；superseded 不误伤 ----

def test_failed_sync_poisons_freshness(conn):
    inventory.sync_inventory(conn, ListSource([]), NOW)
    assert check_availability(conn, "never-seen", NOW) == AVAILABLE
    inventory.sync_inventory(conn, FailingSource(), NOW + timedelta(seconds=60))
    assert check_availability(conn, "never-seen", NOW + timedelta(seconds=61)) == (
        UNKNOWN_STALE
    )
    # 下一次成功同步恢复新鲜
    inventory.sync_inventory(conn, ListSource([]), NOW + timedelta(seconds=62))
    assert check_availability(conn, "never-seen", NOW + timedelta(seconds=62)) == (
        AVAILABLE
    )


def test_superseded_sync_does_not_poison(conn):
    inventory.sync_inventory(
        conn, ListSource([OccupiedEntry("x1", "account", "stalwart:account")]),
        NOW + timedelta(seconds=100),
    )
    inventory.sync_inventory(
        conn, ListSource([]), NOW + timedelta(seconds=200), started_at=NOW
    )
    assert inventory.is_fresh(conn, NOW + timedelta(seconds=150))
    assert check_availability(conn, "never-seen", NOW + timedelta(seconds=150)) == (
        AVAILABLE
    )


# ---- M-05-R1：普通档位最低租期；旧库升级兼容 ----

def test_tier_level_minimum_term_enforced(conn):
    conn.execute(
        "UPDATE pricing_tier_policies SET minimum_term_months=3 "
        "WHERE pricing_version=? AND tier_code='len5plus'",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    with pytest.raises(BelowMinimumTerm):
        quote(conn, "plainname", "month", NOW)
    assert quote(conn, "plainname", "quarter", NOW).quoted_amount_minor > 0


def _build_legacy_db(path):
    """0001+0002 时代的库：旧式种子（无 rules/policies）、销售开着。"""
    conn = connect(path)
    for stem in ("0001_init", "0002_rework"):
        sql = (MIGRATIONS_DIR / f"{stem}.sql").read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (stem, "2026-12-02T00:00:00+00:00"),
        )
    v = pricing.CURRENT_PRICING_VERSION
    conn.executemany(
        "INSERT INTO pricing_tiers (pricing_version, tier_code, base_monthly_minor) "
        "VALUES (?, ?, ?)",
        [(v, c, m) for c, m in pricing.TIER_BASE_MINOR.items()],
    )
    conn.executemany(
        "INSERT INTO pricing_features (pricing_version, kind, value, multiplier_bps) "
        "VALUES (?, 'dictionary', ?, ?)",
        [(v, w, pricing.MULT_DICTIONARY_BPS) for w in pricing.DICTIONARY_WORDS],
    )
    conn.executemany(
        "INSERT INTO pricing_features (pricing_version, kind, value, multiplier_bps) "
        "VALUES (?, 'lucky', ?, ?)",
        [(v, w, pricing.MULT_LUCKY_BPS) for w in pricing.LUCKY_COMBOS],
    )
    conn.executemany(
        "INSERT INTO term_discounts (pricing_version, term_code, months, discount_bps) "
        "VALUES (?, ?, ?, ?)",
        [(v, c, mo, bps) for c, (mo, bps) in pricing.TERM_DATA.items()],
    )
    conn.executemany(
        "INSERT INTO capacity_config (key, value) VALUES (?, ?)",
        [("sales_enabled", "true"), ("disk_stop_percent", "80")],
    )
    conn.execute(
        "INSERT INTO plans (code, version, quota_bytes, enabled) "
        "VALUES ('mail20', 1, 20000000000, 1)"
    )
    return conn


def test_legacy_upgrade_backfills_and_recloses_sales(tmp_path):
    conn = _build_legacy_db(tmp_path / "legacy.db")
    try:
        applied = migrate(conn)
        assert "0003_rework_r2" in applied
        # 旧库 sales_enabled=true 被升级强制重关（M-07-R1）
        assert capacity.get_config(conn, "sales_enabled") == "false"
        # rules/policies 缺失被兼容回填，不抛版本冲突（M-05-R1）
        pricing.seed_pricing(conn)
        rules = conn.execute(
            "SELECT COUNT(*) AS n FROM pricing_rules WHERE pricing_version=?",
            (pricing.CURRENT_PRICING_VERSION,),
        ).fetchone()["n"]
        policies = conn.execute(
            "SELECT COUNT(*) AS n FROM pricing_tier_policies WHERE pricing_version=?",
            (pricing.CURRENT_PRICING_VERSION,),
        ).fetchone()["n"]
        assert rules == 3 and policies == len(pricing.TIER_BASE_MINOR)
        assert quote(conn, "739", "month", NOW).quoted_amount_minor == 4350
    finally:
        conn.close()


# ---- M-06-R1：直调 create_claim 的入口自验 ----

def test_create_claim_self_validates(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(conn, "Kelvin", NOW, order_id="SM-V")
    assert not r.ok and r.reason == claims.REASON_INVALID
    r = claims.create_claim(conn, "ADMIN", NOW, order_id="SM-V")
    assert not r.ok and r.reason == claims.REASON_INVALID
    r = claims.create_claim(conn, "bad name!", NOW, order_id="SM-V")
    assert not r.ok and r.reason == claims.REASON_INVALID
    with pytest.raises(ValueError):
        claims.create_claim(conn, "goodname", NOW, phase="WHATEVER")


# ---- M-07-R1：输入有效期、80% 硬顶、容量交接 ----

def test_inputs_stale_rejected(conn):
    r = capacity.admission_check(
        conn, 1_000, DISK, make_inputs(observed_at=None), NOW
    )
    assert not r.admitted and r.reason == capacity.REASON_INPUTS_STALE
    old = NOW - timedelta(seconds=capacity.INPUTS_MAX_AGE_SECONDS + 1)
    r = capacity.admission_check(conn, 1_000, DISK, make_inputs(observed_at=old), NOW)
    assert not r.admitted and r.reason == capacity.REASON_INPUTS_STALE


def test_disk_stop_percent_hard_capped(conn):
    capacity.set_config(conn, "disk_stop_percent", "95")
    r = capacity.admission_check(conn, 70_000, DISK, make_inputs(), NOW)
    assert r.limit_bytes == 80_000  # 仍按 80% 冻结上限
    assert r.admitted
    r2 = capacity.admission_check(conn, 70_001, DISK, make_inputs(), NOW)
    assert not r2.admitted and r2.reason == capacity.REASON_DISK_THRESHOLD


def test_handover_moves_quota_to_committed_side(conn):
    res, rid = capacity.admit_and_reserve(
        conn, "handname", 60_000, DISK, make_inputs(), NOW
    )
    assert res.admitted and rid is not None
    # 未付款不得交接
    assert not capacity.handover_paid_reservation(conn, rid, "acc-9", NOW)
    assert capacity.mark_paid_capacity(conn, rid, NOW)
    assert capacity.active_reserved_quota(conn) == 60_000
    assert capacity.handover_paid_reservation(conn, rid, "acc-9", NOW)
    # M-07-R1-R1：交接代次未被 committed 快照确认前，预留侧继续计数（防漏计）
    assert capacity.active_reserved_quota(conn) == 60_000
    assert capacity.active_reserved_quota(conn, committed_generation=0) == 60_000
    # 快照代次覆盖交接代次后，改由 committed 侧记账（不双计）
    assert capacity.active_reserved_quota(conn, committed_generation=1) == 0
    r = capacity.admission_check(
        conn, 15_000, DISK,
        make_inputs(committed_quota_bytes=60_000, committed_generation=1), NOW,
    )
    assert not r.admitted  # 10k used + 60k committed + 15k > 80k
