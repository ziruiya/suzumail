"""committed 真实绑定（SALES-01 R4 义务）：字节与代次同源、防漏计、
防贴标签审计、与准入闸门的接线。"""

from __future__ import annotations

from sales_api import capacity, committed, provisioning

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, FakeDisk, make_paid_order

QUOTA = 20_000_000_000
BASELINE = 123_456_789


def _provision_one(conn, address="buyer01"):
    emu = JmapEmulator()
    fx = make_paid_order(conn, address=address)
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    )
    assert status == "SUCCEEDED"
    return fx


def test_empty_snapshot(conn):
    snap = committed.committed_snapshot(conn, BASELINE, NOW)
    assert snap.committed_quota_bytes == BASELINE
    assert snap.sales_quota_bytes == 0
    assert snap.committed_generation == 0
    assert snap.account_count == 0
    assert committed.snapshot_violations(conn, snap) == []


def test_snapshot_after_provisioning(conn):
    fx = _provision_one(conn)
    snap = committed.committed_snapshot(conn, BASELINE, NOW)
    assert snap.sales_quota_bytes == QUOTA
    assert snap.committed_quota_bytes == BASELINE + QUOTA
    assert snap.account_count == 1
    mail = conn.execute("SELECT * FROM mail_accounts").fetchone()
    # 代次来自被求和的行本身，与该行交接代次一致
    assert snap.committed_generation == mail["capacity_generation"]
    assert snap.committed_generation >= 1
    assert committed.snapshot_violations(conn, snap) == []
    # 快照代次已覆盖交接：预留侧停止计数（不双计）
    assert capacity.active_reserved_quota(conn, snap.committed_generation) == 0
    # 旧代次快照（交接前）：预留侧继续计数（不漏计）
    assert (
        capacity.active_reserved_quota(conn, snap.committed_generation - 1)
        == QUOTA
    )
    assert fx["reservation_id"]


def test_admission_wiring_uses_snapshot(conn):
    _provision_one(conn)
    snap = committed.committed_snapshot(conn, BASELINE, NOW)
    inputs = committed.admission_inputs(
        snap, host_ok=True, backup_ok=True, relay_ok=True
    )
    assert inputs.committed_quota_bytes == BASELINE + QUOTA
    assert inputs.committed_generation == snap.committed_generation
    # 再准入一单：projected 只含一份已开通配额（committed 侧），不双计
    result = capacity.admission_check(conn, QUOTA, FakeDisk(), inputs, NOW)
    assert result.admitted
    expected = (
        FakeDisk().used_bytes() + BASELINE + QUOTA + 0 + QUOTA
    )
    assert result.projected_used_bytes == expected


def test_phantom_handover_caught_by_audit(conn):
    """伪造「已交接但账户行缺失」的状态必须被审计查出（防贴标签）。"""
    _provision_one(conn)
    snap = committed.committed_snapshot(conn, BASELINE, NOW)
    conn.execute(
        "INSERT INTO capacity_reservations (id, normalized_address, order_id, "
        "quota_bytes, status, handover_account_id, handover_generation, "
        "created_at, updated_at) VALUES ('phantom', 'ghost', NULL, ?, "
        "'HANDED_OVER', 'no-such-account', ?, ?, ?)",
        (QUOTA, snap.committed_generation, NOW.isoformat(), NOW.isoformat()),
    )
    violations = committed.snapshot_violations(conn, snap)
    assert len(violations) == 1
    assert "phantom" in violations[0]
