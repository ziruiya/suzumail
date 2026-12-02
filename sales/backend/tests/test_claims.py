"""锁名：冲突、过期、转正、已付款不释放、同名并发只成一单。

R1 返工后：正式锁名入口带资格闸门（须先有新鲜库存投影）与代次条件，
本文件的成功锁名用例先经 fresh_empty_sync 把投影置为新鲜空集。
"""

from __future__ import annotations

import threading
from datetime import timedelta

from sales_api import claims, inventory, pricing, reserved
from sales_api.db import connect, migrate

from conftest import NOW, fresh_empty_sync


def test_create_and_conflict(conn):
    fresh_empty_sync(conn)
    r1 = claims.create_claim(conn, "desirable", NOW, order_id="SM-T1")
    assert r1.ok and not r1.conflict
    r2 = claims.create_claim(conn, "desirable", NOW, order_id="SM-T1")
    assert not r2.ok and r2.conflict and r2.reason == claims.REASON_CONFLICT
    r3 = claims.create_claim(conn, "other-name", NOW, order_id="SM-T3")
    assert r3.ok


def test_expire_and_reclaim(conn):
    # 预锁（不涉资金）到期可正常过期释放——正式锁的默认保护见 test_rework_r2
    fresh_empty_sync(conn)
    claims.create_claim(conn, "shortlived", NOW, phase="PRE_CHECKOUT", ttl_seconds=60, checkout_session_id="sess-s")
    later = NOW + timedelta(seconds=61)
    released = claims.expire_sweep(conn, later)
    assert released == ["shortlived"]
    fresh_empty_sync(conn, later)
    r = claims.create_claim(conn, "shortlived", later, order_id="SM-T2")
    assert r.ok


def test_expire_sweep_protected(conn):
    fresh_empty_sync(conn)
    claims.create_claim(
        conn, "protectedname", NOW, phase="PRE_CHECKOUT", ttl_seconds=60, checkout_session_id="sess-p"
    )
    later = NOW + timedelta(seconds=61)
    released = claims.expire_sweep(conn, later, protected={"protectedname"})
    assert released == []
    assert claims.get_claim(conn, "protectedname")["claim_status"] == "ACTIVE"


def test_paid_never_released(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(conn, "paidname", NOW, ttl_seconds=60, order_id="SM-ORDER-1")
    assert claims.mark_paid_provisioning(
        conn, "paidname", "SM-ORDER-1", r.claim["version"], NOW
    )
    far = NOW + timedelta(days=365)
    assert claims.expire_sweep(conn, far) == []
    ver = claims.get_claim(conn, "paidname")["version"]
    assert (
        claims.release_claim(conn, "paidname", ver, far, owner_ref="SM-ORDER-1")
        is False
    )
    assert claims.get_claim(conn, "paidname")["claim_status"] == "ACTIVE"


def test_release_and_reclaim(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(conn, "relname", NOW, checkout_session_id="sess-r", order_id="SM-R1")
    # 正式锁默认资金保护：无资金安全裁决不得释放
    assert (
        claims.release_claim(
            conn, "relname", r.claim["version"], NOW, owner_ref="sess-r"
        )
        is False
    )
    # 归属不符不得释放
    assert (
        claims.release_claim(
            conn, "relname", r.claim["version"], NOW,
            owner_ref="sess-other", funds_safe=True,
        )
        is False
    )
    assert (
        claims.release_claim(
            conn, "relname", r.claim["version"], NOW,
            owner_ref="sess-r", funds_safe=True,
        )
        is True
    )
    assert claims.create_claim(conn, "relname", NOW, order_id="SM-R2").ok


def test_convert_precheckout(conn):
    fresh_empty_sync(conn)
    r = claims.create_claim(
        conn, "cardname", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-1"
    )
    assert claims.convert_precheckout_to_checkout(
        conn, "cardname", "sess-1", "SM-ORDER-2", r.claim["version"], NOW
    )
    row = claims.get_claim(conn, "cardname")
    assert row["claim_phase"] == "CHECKOUT"
    assert row["order_id"] == "SM-ORDER-2"
    # 会话不符不得转正
    r2 = claims.create_claim(
        conn, "cardname2", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-9"
    )
    assert not claims.convert_precheckout_to_checkout(
        conn, "cardname2", "sess-OTHER", "SM-OTHER", r2.claim["version"], NOW
    )
    # 代次不符不得转正
    assert not claims.convert_precheckout_to_checkout(
        conn, "cardname2", "sess-9", "SM-ORDER-9", r2.claim["version"] + 99, NOW
    )


def test_concurrent_same_name_single_winner(tmp_path):
    db_path = tmp_path / "race.db"
    c0 = connect(db_path)
    migrate(c0)
    pricing.seed_pricing(c0)
    reserved.seed_reserved(c0, NOW)
    fresh_empty_sync(c0)
    c0.close()
    n_threads = 20
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        c = connect(db_path)
        try:
            r = claims.create_claim(c, "race-name", NOW, order_id="SM-RACE")
            with lock:
                results.append(r.ok)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == n_threads
    assert sum(1 for ok in results if ok) == 1
