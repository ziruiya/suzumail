"""COMM-CAP-01 R4 反例组（Dot R3 裁决 §六需补四组＋§三五项必修残余）。

- CAP-D01-R1：原语独立调用（无受控事务/无权威守卫）拒绝；权威账本
  缺失/未初始化不得提交 RELEASED。
- CAP-D02-R1：写事务内完整证据再验证——预检后、写事务前/中本地
  证据或权威记录变化 → 不释放。
- CAP-D03-R1：冻结清单约束实际释放集合——事务内额外行/字段变化
  不得释放变化目标。
- CAP-D03-R2：全批预检零写入、执行中段 PARTIAL 停止、ALREADY_
  RELEASED 须重验冻结身份＋既有释放审计。
- CAP-AUTH-R1：权威预登记冲突（principal/epoch/案件）拒绝本地
  释放事务提交，原记录保持原样。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from sales_api import backup, capacity, lifecycle
from sales_api.db import utc_iso

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_comm_cap01 import START, _advance_all, _provision, _reservation_of
from test_comm_cap01_historical_repair import (
    _authority_path, _fixture3, _make_deleted, _release_audits, _status)

QUOTA = 20_000_000_000
TS = utc_iso(NOW)


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.now = START
    client = make_client(emulator)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    backup.initialize_authority(Path(db_path).parent / "deletion-authority.db")
    return emulator, client


def _repair(conn, targets):
    return lifecycle.repair_handed_over_releases(
        conn, NOW, operator="op", dry_run=False, allowlist=targets)


# CAP-D01-R1：独立调用与权威事实边界 ------------------------------------

def test_d01_r1_standalone_call_rejected(conn):
    backup.initialize_authority(_authority_path(conn))
    target = _make_deleted(conn, "r4solo", 1)
    # (a) 无守卫、无事务：直接调用原语 → 拒绝
    with pytest.raises(capacity.HandoverReleaseError):
        capacity.release_handed_over_for_deleted_account(
            conn, target["account_id"], NOW, actor="op",
            deletion_case_id=target["deletion_case_id"],
            source="HISTORICAL_REPAIR", authority_guard=None)
    # (b) 有合法历史守卫但不在受控事务内 → 仍拒绝（原语不得自开
    #     事务独立提交）
    record = backup.load_authoritative_deletions(_authority_path(conn))[0]
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?",
        (target["account_id"],)).fetchone()
    guard = capacity.historical_repair_guard(
        account_id=target["account_id"],
        normalized_address=account["normalized_address"],
        principal_id=account["stalwart_principal_id"], ownership_epoch=1,
        deletion_case_id=target["deletion_case_id"],
        authority_record=record)
    with pytest.raises(capacity.HandoverReleaseError):
        capacity.release_handed_over_for_deleted_account(
            conn, target["account_id"], NOW, actor="op",
            deletion_case_id=target["deletion_case_id"],
            source="HISTORICAL_REPAIR", authority_guard=guard)
    assert _status(conn, target["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


def test_d01_r1_missing_ledger_never_releases(conn):
    targets = _fixture3(conn)
    _authority_path(conn).unlink()  # 权威账本缺失
    with pytest.raises(Exception):
        _repair(conn, targets)
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


def test_d01_r1_uninitialized_ledger_never_releases(conn):
    targets = _fixture3(conn)
    _authority_path(conn).write_bytes(b"")  # 未初始化：无权威表
    with pytest.raises(Exception):
        _repair(conn, targets)
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


# CAP-D02-R1：写事务内完整证据再验证 -------------------------------------

def _spy_evidence(monkeypatch, on_in_txn_call):
    """包装证据门：前 3 次调用（全批预检）原样放行，第 4 次调用
    （第一笔写事务内再验证）在求值前先执行 on_in_txn_call 篡改。"""
    orig = lifecycle._historical_release_evidence
    calls = {"n": 0}

    def spy(c, reservation, by_id):
        calls["n"] += 1
        if calls["n"] == 4:
            on_in_txn_call(c)
        return orig(c, reservation, by_id)

    monkeypatch.setattr(lifecycle, "_historical_release_evidence", spy)


def test_d02_r1_local_evidence_change_inside_txn_stops(conn, monkeypatch):
    targets = _fixture3(conn)

    def tamper(c):
        c.execute(
            "UPDATE tombstones SET purge_verified_at=NULL "
            "WHERE former_account_id=?", (targets[0]["account_id"],))

    _spy_evidence(monkeypatch, tamper)
    report = _repair(conn, targets)
    assert report["status"] == "ABORTED", report
    by_rid = {e["reservation_id"]: e["result"] for e in report["entries"]}
    assert by_rid[targets[0]["reservation_id"]] == "FAILED_STOP"
    assert by_rid[targets[1]["reservation_id"]] == "NOT_EXECUTED"
    assert by_rid[targets[2]["reservation_id"]] == "NOT_EXECUTED"
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


def test_d02_r1_authority_change_inside_txn_stops(conn, monkeypatch):
    targets = _fixture3(conn)
    orig_load = backup.load_authoritative_deletions
    calls = {"n": 0}

    def spy_load(path):
        calls["n"] += 1
        records = orig_load(path)
        if calls["n"] >= 2:  # 写事务内重新加载时记录已被篡改
            for r in records:
                if r["account_id"] == targets[0]["account_id"]:
                    r["principal_id"] = "tampered-principal"
        return records

    monkeypatch.setattr(backup, "load_authoritative_deletions", spy_load)
    report = _repair(conn, targets)
    assert report["status"] == "ABORTED", report
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []


# CAP-D03-R1：冻结集合约束实际释放集合 -----------------------------------

def test_d03_r1_extra_row_inside_txn_not_released(conn, monkeypatch):
    targets = _fixture3(conn)

    def tamper(c):
        c.execute(
            "INSERT INTO capacity_reservations (id, normalized_address, "
            "order_id, quota_bytes, status, handover_account_id, "
            "handover_generation, created_at, updated_at) VALUES "
            "(?, 'hist1', ?, ?, 'HANDED_OVER', ?, 1, ?, ?)",
            (uuid.uuid4().hex, targets[0]["order_id"], QUOTA,
             targets[0]["account_id"], TS, TS))

    _spy_evidence(monkeypatch, tamper)
    report = _repair(conn, targets)
    assert report["status"] == "ABORTED", report
    for t in targets:
        assert _status(conn, t["reservation_id"]) == "HANDED_OVER"
    assert _release_audits(conn) == []
    # 额外行随失败事务回滚，不得被释放（库内仍恰 3 行 HANDED_OVER）
    n = conn.execute(
        "SELECT COUNT(*) AS n FROM capacity_reservations "
        "WHERE status='HANDED_OVER'").fetchone()["n"]
    assert n == 3


# CAP-D03-R2：执行中段变化 → PARTIAL、停止新增写入 ------------------------

def test_d03_r2_partial_after_first_commit(conn, monkeypatch):
    targets = _fixture3(conn)

    def tamper(c):
        # 第一笔写事务内改掉第二条目标的配额（随第一笔事务提交）
        c.execute(
            "UPDATE capacity_reservations SET quota_bytes=999 WHERE id=?",
            (targets[1]["reservation_id"],))

    _spy_evidence(monkeypatch, tamper)
    report = _repair(conn, targets)
    assert report["status"] == "PARTIAL", report
    assert report["released_reservation_ids"] == [targets[0]["reservation_id"]]
    assert report["rejected_reservation_ids"] == [targets[1]["reservation_id"]]
    assert report["not_executed_reservation_ids"] == [targets[2]["reservation_id"]]
    assert _status(conn, targets[0]["reservation_id"]) == "RELEASED"
    assert _status(conn, targets[1]["reservation_id"]) == "HANDED_OVER"
    assert _status(conn, targets[2]["reservation_id"]) == "HANDED_OVER"
    assert len(_release_audits(conn)) == 1


# CAP-D03-R2：ALREADY_RELEASED 幂等复核 ----------------------------------

def test_d03_r2_already_released_without_audit_not_success(conn):
    targets = _fixture3(conn)
    assert _repair(conn, targets)["status"] == "COMPLETE"
    # 抹掉既有释放审计：仅凭状态字段不得再报成功
    conn.execute(
        "DELETE FROM audit_events WHERE event_type=?",
        (capacity.RELEASE_EVENT_TYPE,))
    report = _repair(conn, targets)
    assert report["status"] == "ABORTED", report
    by_rid = {e["reservation_id"]: e["result"] for e in report["entries"]}
    for t in targets:
        assert by_rid[t["reservation_id"]] == \
            "REJECTED_ALREADY_RELEASED_UNVERIFIED"
    assert _release_audits(conn) == []  # 无重复审计写入


def test_d03_r2_already_released_identity_mismatch_not_success(conn):
    targets = _fixture3(conn)
    assert _repair(conn, targets)["status"] == "COMPLETE"
    conn.execute(
        "UPDATE capacity_reservations SET quota_bytes=1 WHERE id=?",
        (targets[0]["reservation_id"],))
    report = _repair(conn, targets)
    assert report["status"] == "ABORTED", report
    by_rid = {e["reservation_id"]: e["result"] for e in report["entries"]}
    assert by_rid[targets[0]["reservation_id"]] == \
        "REJECTED_ALREADY_RELEASED_UNVERIFIED"
    assert len(_release_audits(conn)) == 3  # 审计总数不变


# CAP-AUTH-R1：权威预登记冲突拒绝本地释放 --------------------------------

@pytest.mark.parametrize("variant", ["principal", "epoch", "case"])
def test_auth_r1_conflicting_prerecord_rejected(conn, stack, variant):
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    now = _advance_all(conn, client, [account])
    case, = [c for c in lifecycle.list_deletion_cases(conn, "PENDING")
             if c["account_id"] == account["id"]]
    fields = {
        "account_id": account["id"],
        "normalized_address": account["normalized_address"],
        "principal_id": account["stalwart_principal_id"],
        "ownership_epoch": int(account["ownership_epoch"]),
        "deleted_at": utc_iso(now), "actor": "admin",
        "deletion_case_id": case["id"],
    }
    if variant == "principal":
        fields["principal_id"] = "someone-else"
    elif variant == "epoch":
        fields["ownership_epoch"] = 99
    else:
        fields["deletion_case_id"] = "bogus-case-id"
    backup.record_authoritative_deletion(_authority_path(conn), **fields)
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    with pytest.raises(capacity.HandoverReleaseError):
        lifecycle.execute_deletion(conn, client, case["id"], now)
    # 本地释放事务整体回滚：账户未落 DELETED、预留仍 HANDED_OVER
    status = conn.execute(
        "SELECT status FROM mail_accounts WHERE id=?",
        (account["id"],)).fetchone()["status"]
    assert status != "DELETED"
    assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"
    assert _release_audits(conn) == []
    # 冲突权威记录保持原样
    records = backup.load_authoritative_deletions(_authority_path(conn))
    assert len(records) == 1
    assert records[0]["principal_id"] == fields["principal_id"]
    assert int(records[0]["ownership_epoch"]) == fields["ownership_epoch"]
    assert records[0]["deletion_case_id"] == fields["deletion_case_id"]
