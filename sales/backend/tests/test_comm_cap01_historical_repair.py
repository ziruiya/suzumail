"""COMM-CAP-01 历史修复验收（Dot §2.5 场景 6、8、9＋CAP-D02/D03 反例
＋§4.8 恢复旧快照不得凭本地 DELETED 提前释放）。

隔离库内按清理实证 §6 复刻生产终态：3 账户 DELETED、tombstone 3、
案件 EXECUTED/CONFIRMED、权威账本 3 条、3 预留 HANDED_OVER
（代次 1/2/3、各 20GB）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from sales_api import backup, capacity, committed, lifecycle, orders, verification
from sales_api.db import utc_iso

from conftest import NOW
from test_provisioning import FakeDisk

QUOTA = 20_000_000_000
TS = utc_iso(NOW)


def _authority_path(conn):
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    return Path(db_path).parent / "deletion-authority.db"


def _make_deleted(conn, address, generation, *, tomb_purge=True,
                  authority=True, case_id=None):
    """直接构造一个已确认删除账户＋HANDED_OVER 预留，返回全绑定 ID 集。"""
    customer = verification.create_customer(conn, NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=address,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key=f"hist-{address}-{uuid.uuid4().hex[:8]}", now=NOW)
    account_id = uuid.uuid4().hex
    principal = f"p-{address}"
    conn.execute(
        "INSERT INTO mail_accounts (id, normalized_address, "
        "stalwart_principal_id, customer_id, order_id, quota_bytes, "
        "capacity_generation, ownership_epoch, sending_tier, status, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'L1', "
        "'DELETED', ?, ?)",
        (account_id, address, principal, customer, order_no, QUOTA,
         generation, TS, TS))
    case_id = case_id or uuid.uuid4().hex
    conn.execute(
        "INSERT INTO deletion_cases (id, account_id, normalized_address, "
        "stalwart_principal_id, status, blocked_reason, created_at, "
        "decided_by, decided_at, executed_at, purge_verified_at, "
        "execution_state) VALUES (?, ?, ?, ?, 'EXECUTED', NULL, ?, "
        "'admin', ?, ?, ?, 'CONFIRMED')",
        (case_id, account_id, address, principal, TS, TS, TS, TS))
    conn.execute(
        "INSERT INTO tombstones (id, normalized_address, former_account_id, "
        "former_principal_id, ownership_epoch, deleted_at, reason_code, "
        "reuse_allowed, purged_at, purge_verified_at, release_approved_at, "
        "deletion_case_id, operator) VALUES (?, ?, ?, ?, 1, ?, "
        "'EXPIRED_UNRENEWED', 1, ?, ?, ?, ?, 'admin')",
        (uuid.uuid4().hex, address, account_id, principal, TS,
         TS if tomb_purge else None, TS if tomb_purge else None, TS,
         case_id))
    if authority:
        backup.record_authoritative_deletion(
            _authority_path(conn), account_id=account_id,
            normalized_address=address, principal_id=principal,
            ownership_epoch=1, deleted_at=TS, actor="admin",
            deletion_case_id=case_id)
    rid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO capacity_reservations (id, normalized_address, "
        "order_id, quota_bytes, status, handover_account_id, "
        "handover_generation, created_at, updated_at) VALUES (?, ?, ?, "
        "?, 'HANDED_OVER', ?, ?, ?, ?)",
        (rid, address, order_no, QUOTA, account_id, generation, TS, TS))
    return {"reservation_id": rid, "account_id": account_id,
            "handover_generation": generation, "quota_bytes": QUOTA,
            "deletion_case_id": case_id, "order_id": order_no,
            "principal_id": principal}


def _fixture3(conn):
    backup.initialize_authority(_authority_path(conn))
    targets = [_make_deleted(conn, f"hist{i}", i) for i in (1, 2, 3)]
    capacity.set_config(conn, "handover_generation", "3")
    return targets


def _status(conn, rid):
    return conn.execute(
        "SELECT status FROM capacity_reservations WHERE id=?",
        (rid,)).fetchone()["status"]


def _release_audits(conn):
    return conn.execute(
        "SELECT * FROM audit_events WHERE event_type=?",
        (capacity.RELEASE_EVENT_TYPE,)).fetchall()


# 场景 8：三个历史账户预留修复 ------------------------------------------

def test_scenario8_dry_run_then_apply(conn):
    targets = _fixture3(conn)
    allowlist = targets
    dry = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="comm-cap01-repair-test", dry_run=True,
        allowlist=allowlist)
    assert dry["status"] == "DRY_RUN"
    assert [e["result"] for e in dry["entries"]] == ["WOULD_RELEASE"] * 3
    for t in targets:  # dry-run 零写入
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []

    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="comm-cap01-repair-test", dry_run=False,
        allowlist=allowlist)
    assert report["status"] == "COMPLETE", report
    assert sorted(report["released_reservation_ids"]) == sorted(
        t["reservation_id"] for t in targets)
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "RELEASED"
    snap = committed.committed_snapshot(conn, 0, NOW)
    assert capacity.active_reserved_quota(
        conn, snap.committed_generation) == 0  # 60GB 重计消除
    audits = _release_audits(conn)
    assert len(audits) == 3
    assert {a["subject_ref"] for a in audits} == {
        t["reservation_id"] for t in targets}
    import json
    for a in audits:
        detail = json.loads(a["detail_json"])
        assert detail["source"] == "HISTORICAL_REPAIR"
        assert detail["reason_code"] == "ACCOUNT_DELETION_CONFIRMED"
    summary = conn.execute(
        "SELECT * FROM audit_events WHERE event_type="
        "'CAPACITY_HISTORICAL_REPAIR_APPLIED'").fetchall()
    assert len(summary) == 1


def test_scenario8_missing_authority_record_skips_one(conn):
    # R4 / CAP-D03-R2 语义修正（旧断言作废）：旧期望「抽掉一条权威
    # 记录 → 该行 SKIPPED、其余两条照常释放、整批 PARTIAL」与冻结
    # 执行契约冲突——apply 前全批预检任一目标不符即整批零写入。
    # 新期望：第二条预检不符 → 全批 ABORTED、三条全保持
    # HANDED_OVER、零释放审计。
    targets = _fixture3(conn)
    auth = backup._authority_connect(_authority_path(conn), create=False)
    auth.execute("DELETE FROM authoritative_deletions WHERE account_id=?",
                 (targets[1]["account_id"],))
    auth.commit()
    auth.close()
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)
    assert report["status"] == "ABORTED", report
    assert report["phase"] == "PRECHECK"
    by_rid = {e["reservation_id"]: e["result"] for e in report["entries"]}
    assert by_rid[targets[1]["reservation_id"]] == "SKIPPED_AUTHORITY_RECORD_MISSING"
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


# CAP-D02 反例：恢复过滤产生的未清除验证墓碑不得作为释放依据 -----------

def test_cap_d02_restore_filter_tombstone_rejected(conn):
    backup.initialize_authority(_authority_path(conn))
    target = _make_deleted(conn, "histrf", 1, tomb_purge=False)
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=[target])
    # R4 / CAP-D03-R2：单目标预检不符＝整批零写入，状态 ABORTED
    # （旧断言 PARTIAL 系批次语义修正前的期望，一并改）。
    assert report["status"] == "ABORTED", report
    assert report["entries"][0]["result"] == "SKIPPED_EVIDENCE_BINDING_MISMATCH"
    assert _status(conn, target["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


def test_cap_d02_principal_mismatch_rejected(conn):
    backup.initialize_authority(_authority_path(conn))
    target = _make_deleted(conn, "histpm", 1)
    auth = backup._authority_connect(_authority_path(conn), create=False)
    auth.execute(
        "UPDATE authoritative_deletions SET principal_id='someone-else' "
        "WHERE account_id=?", (target["account_id"],))
    auth.commit()
    auth.close()
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=[target])
    assert report["entries"][0]["result"] == "SKIPPED_AUTHORITY_PRINCIPAL_MISMATCH"
    assert _status(conn, target["reservation_id"]) == "HANDED_OVER"


# CAP-D03 反例：清单外候选 / 清单字段不符 → 整批 ABORTED 零写入 ---------

def test_cap_d03_extra_candidate_aborts(conn):
    targets = _fixture3(conn)
    _make_deleted(conn, "histx", 4)  # 清单外第 4 行
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)
    assert report["status"] == "ABORTED", report
    assert any(p.startswith("EXTRA_CANDIDATE") for p in report["problems"])
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


def test_cap_d03_target_field_mismatch_aborts(conn):
    targets = _fixture3(conn)
    bad = [dict(t) for t in targets]
    bad[0]["quota_bytes"] = 1
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=bad)
    assert report["status"] == "ABORTED", report
    assert any(p.startswith("TARGET_FIELD_MISMATCH") for p in report["problems"])
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"


# 场景 6（历史侧）：重复 apply 幂等 ---------------------------------------

def test_scenario6_repair_idempotent(conn):
    targets = _fixture3(conn)
    first = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)
    assert first["status"] == "COMPLETE"
    assert len(_release_audits(conn)) == 3
    second = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)
    assert second["status"] == "COMPLETE", second
    assert {e["result"] for e in second["entries"]} == {"ALREADY_RELEASED"}
    assert len(_release_audits(conn)) == 3  # 审计总数不变


# 场景 9：应用原子准入 ----------------------------------------------------

def test_scenario9_atomic_admission_after_repair(conn):
    targets = _fixture3(conn)
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)
    assert report["status"] == "COMPLETE"

    class ProdDisk:
        def total_bytes(self):
            return 105_556_480_000

        def used_bytes(self):
            return 11_213_848_576

    snap = committed.committed_snapshot(conn, 0, NOW)
    inputs = committed.admission_inputs(
        snap, host_ok=True, backup_ok=True, relay_ok=True)
    admitted = 0
    for i in range(4):
        result, rid = capacity.admit_and_reserve(
            conn, f"new{i}", QUOTA, ProdDisk(), inputs, NOW)
        if i < 3:
            assert result.admitted, result
            admitted += 1
            snap = committed.committed_snapshot(conn, 0, NOW)
            inputs = committed.admission_inputs(
                snap, host_ok=True, backup_ok=True, relay_ok=True)
        else:
            assert not result.admitted
            assert result.reason == capacity.REASON_DISK_THRESHOLD
    assert admitted == 3


# §4.8：恢复旧快照不得仅凭本地 DELETED 提前释放 --------------------------

def test_restore_filter_state_never_releases(conn, tmp_path):
    """旧快照恢复＋恢复过滤中和出的 DELETED＋未验证墓碑：修复编排
    必须拒绝释放（权威记录在位也不能单独构成释放依据）。"""
    backup.initialize_authority(_authority_path(conn))
    target = _make_deleted(conn, "histrs", 1)
    # 模拟恢复过滤：把墓碑改成 apply_restore_filter 的产物形态
    conn.execute(
        "UPDATE tombstones SET reason_code='RESTORE_FILTER_AUTHORITY', "
        "reuse_allowed=0, purged_at=NULL, purge_verified_at=NULL "
        "WHERE former_account_id=?", (target["account_id"],))
    report = lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=[target])
    assert report["entries"][0]["result"] == "SKIPPED_EVIDENCE_BINDING_MISMATCH"
    assert _status(conn, target["reservation_id"]) == "HANDED_OVER"
