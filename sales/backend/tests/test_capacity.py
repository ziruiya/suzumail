"""容量准入：阈值、预留记账、开关与主机状态。"""

from __future__ import annotations

from sales_api import capacity

from conftest import NOW


class FakeDisk:
    def __init__(self, total: int, used: int) -> None:
        self._total = total
        self._used = used

    def total_bytes(self) -> int:
        return self._total

    def used_bytes(self) -> int:
        return self._used


DISK = FakeDisk(total=100_000, used=10_000)  # 80% 阈值 = 80_000


def test_admit_under_threshold(conn):
    r = capacity.admission_check(conn, 5_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert r.admitted and r.reason == capacity.REASON_OK
    assert r.limit_bytes == 80_000


def test_reject_over_threshold(conn):
    r = capacity.admission_check(conn, 75_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert not r.admitted and r.reason == capacity.REASON_DISK_THRESHOLD


def test_boundary_exactly_at_limit_admitted(conn):
    r = capacity.admission_check(conn, 70_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert r.projected_used_bytes == 80_000
    assert r.admitted


def test_committed_quota_counts(conn):
    r = capacity.admission_check(conn, 5_000, DISK, committed_quota_bytes=66_000, host_ok=True)
    assert not r.admitted and r.reason == capacity.REASON_DISK_THRESHOLD


def test_reservations_count_and_release(conn):
    rid = capacity.reserve_capacity(conn, "bigbuyer", 60_000, NOW)
    r = capacity.admission_check(conn, 15_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert not r.admitted  # 10k used + 60k reserved + 15k new = 85k > 80k
    assert capacity.release_capacity(conn, rid, NOW)
    r2 = capacity.admission_check(conn, 15_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert r2.admitted


def test_paid_reservation_still_counts(conn):
    rid = capacity.reserve_capacity(conn, "paidbuyer", 60_000, NOW)
    assert capacity.mark_paid_capacity(conn, rid, NOW)
    r = capacity.admission_check(conn, 15_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert not r.admitted


def test_sales_disabled_and_host_not_ok(conn):
    capacity.set_config(conn, "sales_enabled", "false")
    r = capacity.admission_check(conn, 1_000, DISK, committed_quota_bytes=0, host_ok=True)
    assert not r.admitted and r.reason == capacity.REASON_SALES_DISABLED
    capacity.set_config(conn, "sales_enabled", "true")
    r2 = capacity.admission_check(conn, 1_000, DISK, committed_quota_bytes=0, host_ok=False)
    assert not r2.admitted and r2.reason == capacity.REASON_HOST_NOT_OK


def test_plan_seed(conn):
    row = conn.execute(
        "SELECT quota_bytes FROM plans WHERE code='mail20' AND version=1"
    ).fetchone()
    assert row["quota_bytes"] == 20_000_000_000
