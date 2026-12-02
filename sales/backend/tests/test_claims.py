"""锁名：冲突、过期、转正、已付款不释放、同名并发只成一单。"""

from __future__ import annotations

import threading
from datetime import timedelta

from sales_api import claims
from sales_api.db import connect, migrate

from conftest import NOW


def test_create_and_conflict(conn):
    r1 = claims.create_claim(conn, "desirable", NOW)
    assert r1.ok and not r1.conflict
    r2 = claims.create_claim(conn, "desirable", NOW)
    assert not r2.ok and r2.conflict
    r3 = claims.create_claim(conn, "other-name", NOW)
    assert r3.ok


def test_expire_and_reclaim(conn):
    claims.create_claim(conn, "shortlived", NOW, ttl_seconds=60)
    later = NOW + timedelta(seconds=61)
    released = claims.expire_sweep(conn, later)
    assert released == ["shortlived"]
    r = claims.create_claim(conn, "shortlived", later)
    assert r.ok


def test_expire_sweep_protected(conn):
    claims.create_claim(conn, "protectedname", NOW, ttl_seconds=60)
    later = NOW + timedelta(seconds=61)
    released = claims.expire_sweep(conn, later, protected={"protectedname"})
    assert released == []
    assert claims.get_claim(conn, "protectedname")["claim_status"] == "ACTIVE"


def test_paid_never_released(conn):
    claims.create_claim(conn, "paidname", NOW, ttl_seconds=60)
    assert claims.mark_paid_provisioning(conn, "paidname", "SM-ORDER-1", NOW)
    far = NOW + timedelta(days=365)
    assert claims.expire_sweep(conn, far) == []
    assert claims.release_claim(conn, "paidname", far) is False
    assert claims.get_claim(conn, "paidname")["claim_status"] == "ACTIVE"


def test_release_and_reclaim(conn):
    claims.create_claim(conn, "relname", NOW)
    assert claims.release_claim(conn, "relname", NOW) is True
    assert claims.create_claim(conn, "relname", NOW).ok


def test_convert_precheckout(conn):
    claims.create_claim(
        conn, "cardname", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-1"
    )
    assert claims.convert_precheckout_to_checkout(
        conn, "cardname", "sess-1", "SM-ORDER-2", NOW
    )
    row = claims.get_claim(conn, "cardname")
    assert row["claim_phase"] == "CHECKOUT"
    assert row["order_id"] == "SM-ORDER-2"
    # 会话不符不得转正
    claims.create_claim(
        conn, "cardname2", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-9"
    )
    assert not claims.convert_precheckout_to_checkout(
        conn, "cardname2", "sess-OTHER", None, NOW
    )


def test_concurrent_same_name_single_winner(tmp_path):
    db_path = tmp_path / "race.db"
    c0 = connect(db_path)
    migrate(c0)
    c0.close()
    n_threads = 16
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        c = connect(db_path)
        try:
            r = claims.create_claim(c, "race-name", NOW)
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
