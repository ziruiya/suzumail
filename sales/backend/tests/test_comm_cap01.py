"""COMM-CAP-01 永久路径验收（Dot §2.5 场景 1–7、10＋§4.8 原子性）。

构造基线与 test_sales06_lifecycle 同款：真实开通 Saga 落账户与
HANDED_OVER 预留，删除走应用正规生命周期全程驱动。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sales_api import (backup, capacity, claims, committed, credentials,
                       lifecycle, orders, provisioning, verification)
from sales_api.db import immediate, parse_iso, utc_iso

from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, PASSWORD, FakeDisk, make_inputs, make_paid_order

START = datetime(2027, 1, 31, 3, tzinfo=timezone.utc)
QUOTA = 20_000_000_000
BASELINE = 0


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.now = START
    client = make_client(emulator)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    backup.initialize_authority(Path(db_path).parent / "deletion-authority.db")
    return emulator, client


def _provision(conn, client, address):
    fx = make_paid_order(conn, address=address, now=START)
    assert provisioning.run_job(
        conn, client, fx["job_id"], "cap01", START, DOMAIN) == "SUCCEEDED"
    account_id = orders.get_order(conn, fx["order_no"])["account_id"]
    return dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone())


def _advance_all(conn, client, accounts):
    sub = conn.execute(
        "SELECT expires_at FROM subscriptions WHERE account_id=?",
        (accounts[0]["id"],)).fetchone()
    now = parse_iso(sub["expires_at"]) + timedelta(days=31)
    lifecycle.run_lifecycle(conn, client, now, DOMAIN)
    return now


def _delete(conn, client, account, now):
    case, = [c for c in lifecycle.list_deletion_cases(conn, "PENDING")
             if c["account_id"] == account["id"]]
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    result = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert result["ok"], result
    return case


def _reservation_of(conn, account_id):
    return conn.execute(
        "SELECT * FROM capacity_reservations WHERE handover_account_id=?",
        (account_id,)).fetchone()


def _release_audits(conn):
    return conn.execute(
        "SELECT * FROM audit_events WHERE event_type=?",
        (capacity.RELEASE_EVENT_TYPE,)).fetchall()


def _direct_release(conn, account, now, case_id, source="DELETION_CONFIRM"):
    """R4 受控入口形态的原语调用：漏斗守卫＋immediate 事务内执行
    （CAP-D01-R1 起原语不再接受独立调用）。"""
    guard = capacity.deletion_confirm_guard(
        conn, account_id=account["id"],
        normalized_address=account["normalized_address"],
        principal_id=account["stalwart_principal_id"],
        ownership_epoch=int(account["ownership_epoch"]),
        deletion_case_id=case_id)
    with immediate(conn):
        return capacity.release_handed_over_for_deleted_account(
            conn, account["id"], now, actor="admin",
            deletion_case_id=case_id, source=source,
            authority_guard=guard)


def _three(conn, client):
    return [_provision(conn, client, f"cap{i:02d}") for i in (1, 2, 3)]


# 场景 1：删除全部已交接账户 -------------------------------------------

def test_scenario1_delete_all_releases_all(conn, stack):
    emulator, client = stack
    accounts = _three(conn, client)
    now = _advance_all(conn, client, accounts)
    for account in accounts:
        _delete(conn, client, account, now)
    for account in accounts:
        assert _reservation_of(conn, account["id"])["status"] == "RELEASED"
    snap = committed.committed_snapshot(conn, BASELINE, now)
    assert snap.committed_quota_bytes == BASELINE
    assert snap.committed_generation == 0
    assert capacity.active_reserved_quota(conn, snap.committed_generation) == 0
    assert committed.snapshot_violations(conn, snap) == []
    audits = _release_audits(conn)
    assert len(audits) == 3
    assert {a["subject_ref"] for a in audits} == {
        _reservation_of(conn, a["id"])["id"] for a in accounts}


# 场景 2：仅删除最高代次账户 -------------------------------------------

def test_scenario2_delete_highest_generation_only(conn, stack):
    emulator, client = stack
    accounts = _three(conn, client)
    now = _advance_all(conn, client, accounts)
    top = max(accounts, key=lambda a: a["capacity_generation"])
    assert top["capacity_generation"] == 3
    _delete(conn, client, top, now)
    assert _reservation_of(conn, top["id"])["status"] == "RELEASED"
    snap = committed.committed_snapshot(conn, BASELINE, now)
    assert snap.committed_generation == 2
    assert snap.committed_quota_bytes == BASELINE + 2 * QUOTA
    assert capacity.active_reserved_quota(conn, snap.committed_generation) == 0
    for account in accounts:
        if account["id"] != top["id"]:
            assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"


# 场景 3：部分账户仍在册 ------------------------------------------------

def test_scenario3_partial_accounts_remain(conn, stack):
    emulator, client = stack
    accounts = _three(conn, client)
    # 额外 PAID（未交接）与 RESERVED 预留各一行
    fresh_empty_sync(conn, START)
    _, paid_rid = capacity.admit_and_reserve(
        conn, "cap-paid", QUOTA, FakeDisk(), make_inputs(START), START)
    assert capacity.mark_paid_capacity(conn, paid_rid, START)
    _, res_rid = capacity.admit_and_reserve(
        conn, "cap-res", QUOTA, FakeDisk(), make_inputs(START), START)
    now = _advance_all(conn, client, accounts)
    _delete(conn, client, accounts[0], now)
    snap = committed.committed_snapshot(conn, BASELINE, now)
    assert snap.committed_quota_bytes == BASELINE + 2 * QUOTA
    assert _reservation_of(conn, accounts[0]["id"])["status"] == "RELEASED"
    for account in accounts[1:]:
        assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"
    # PAID + RESERVED 原样计入预留侧；已交接两行被快照代次覆盖不重计
    assert capacity.active_reserved_quota(
        conn, snap.committed_generation) == 2 * QUOTA


# 场景 4：UNKNOWN / 待批准禁止提前释放 ---------------------------------

def test_scenario4_unconfirmed_deletion_never_releases(conn, stack):
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    rid = _reservation_of(conn, account["id"])["id"]
    # (a) 账户未删除：原语硬门拒绝（伪造 CONFIRMED 案件也不放行，
    #     因为墓碑/principal 等绑定同时缺失）
    fake_case = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO deletion_cases (id, account_id, normalized_address, "
        "stalwart_principal_id, status, blocked_reason, created_at, "
        "decided_by, decided_at, executed_at, purge_verified_at, "
        "execution_state) VALUES (?, ?, ?, ?, 'EXECUTED', NULL, ?, "
        "'admin', ?, ?, ?, 'CONFIRMED')",
        (fake_case, account["id"], account["normalized_address"],
         account["stalwart_principal_id"], utc_iso(START), utc_iso(START),
         utc_iso(START), utc_iso(START)))
    with pytest.raises(capacity.HandoverReleaseError):
        _direct_release(conn, account, START, fake_case)
    assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"
    # (b) UNKNOWN 案件：案件未 CONFIRMED，硬门拒绝
    conn.execute(
        "UPDATE deletion_cases SET status='EXECUTING', "
        "execution_state='UNKNOWN' WHERE id=?", (fake_case,))
    conn.execute(
        "UPDATE mail_accounts SET status='DELETED' WHERE id=?",
        (account["id"],))
    with pytest.raises(capacity.HandoverReleaseError):
        _direct_release(conn, account, START, fake_case)
    assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"
    assert capacity.active_reserved_quota(conn, None) >= QUOTA
    assert rid


# 场景 5：原地址重新售卖（含未来时间戳不污染） --------------------------

def test_scenario5_resale_not_affected_by_old_deletion(conn, stack):
    emulator, client = stack
    old = _provision(conn, client, "capre")
    now = _advance_all(conn, client, [old])
    _delete(conn, client, old, now)
    old_rid = _reservation_of(conn, old["id"])["id"]
    assert _reservation_of(conn, old["id"])["status"] == "RELEASED"
    # 同地址重新开通：新账户 ID、新预留（开通 Saga 内部完成交接与
    # 代次回写）；步骤同 make_paid_order、仅幂等键换新（旧单已履约）。
    # 旧账户删除时点为 2027 年形态时间戳，不得污染新账户生命周期判断。
    fresh_empty_sync(conn, START)
    customer = verification.create_customer(conn, START)
    identity = verification.get_or_create_identity(
        conn, customer, "buyer@example.com", START)
    token = verification.start_verification(conn, identity["id"], START)
    assert verification.confirm_verification(conn, token, START) == identity["id"]
    result, rid = capacity.admit_and_reserve(
        conn, "capre", QUOTA, FakeDisk(), make_inputs(START), START)
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address="capre",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key="prov-capre-resale", recovery_identity_id=identity["id"],
        capacity_reservation_id=rid, now=START)
    claim_res = claims.create_claim(conn, "capre", START, order_id=order_no)
    assert claim_res.ok, claim_res.reason
    assert capacity.mark_paid_capacity(conn, rid, START)
    claim = claims.get_claim(conn, "capre")
    assert claims.mark_paid_provisioning(
        conn, "capre", order_no, claim["version"], START)
    credentials.store_preset(
        conn, order_no, credentials.hash_password(PASSWORD), START)
    assert orders.mark_paid(conn, order_no, START)
    job_id = provisioning.enqueue_provisioning(conn, order_no, START)
    assert provisioning.run_job(
        conn, client, job_id, "cap01", START, DOMAIN) == "SUCCEEDED"
    new_id = orders.get_order(conn, order_no)["account_id"]
    new = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (new_id,)).fetchone())
    assert new["id"] != old["id"]
    assert new["status"] == "ACTIVE"
    new_res = _reservation_of(conn, new["id"])
    assert new_res["status"] == "HANDED_OVER"
    assert new_res["id"] != old_rid
    snap = committed.committed_snapshot(conn, BASELINE, now)
    assert snap.committed_quota_bytes == BASELINE + QUOTA  # 恰好一份
    assert capacity.active_reserved_quota(
        conn, snap.committed_generation) == 0
    # 旧删除事实重跑历史修复编排：新账户预留不受影响
    report = lifecycle.repair_handed_over_releases(
        conn, now, operator="cap01-test", dry_run=False)
    assert report["status"] in ("COMPLETE", "PARTIAL")
    assert _reservation_of(conn, new["id"])["status"] == "HANDED_OVER"
    assert len(_release_audits(conn)) == 1  # 只有旧账户的一条释放审计


# 场景 6（永久路径侧）：重复收敛幂等 ------------------------------------

def test_scenario6_repeated_convergence_idempotent(conn, stack):
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    now = _advance_all(conn, client, [account])
    case = _delete(conn, client, account, now)
    assert len(_release_audits(conn)) == 1
    # settle 对已 CONFIRMED 案件重复收敛：ok、无新释放审计
    result = lifecycle.settle_deletion(conn, client, case["id"], now)
    assert result["ok"]
    # 原语直接重跑：空列表、无新审计
    again = _direct_release(conn, account, now, case["id"])
    assert again == []
    assert len(_release_audits(conn)) == 1
    assert _reservation_of(conn, account["id"])["status"] == "RELEASED"


# 场景 7：RESERVED / PAID 原保护语义 ------------------------------------

def test_scenario7_reserved_paid_protections_unchanged(conn, stack):
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    handed_rid = _reservation_of(conn, account["id"])["id"]
    fresh_empty_sync(conn, START)
    _, paid_rid = capacity.admit_and_reserve(
        conn, "cap-paid", QUOTA, FakeDisk(), make_inputs(START), START)
    assert capacity.mark_paid_capacity(conn, paid_rid, START)
    _, res_rid = capacity.admit_and_reserve(
        conn, "cap-res", QUOTA, FakeDisk(), make_inputs(START), START)
    # release_capacity 只放行 RESERVED
    assert not capacity.release_capacity(conn, paid_rid, START)
    assert not capacity.release_capacity(conn, handed_rid, START)
    assert capacity.release_capacity(conn, res_rid, START)
    # release_paid_capacity：无裁决拒绝；有裁决只放行 PAID
    assert not capacity.release_paid_capacity(
        conn, paid_rid, START, compensation_approved=False)
    assert not capacity.release_paid_capacity(
        conn, handed_rid, START, compensation_approved=True)
    assert capacity.release_paid_capacity(
        conn, paid_rid, START, compensation_approved=True)
    # 新原语只命中已确认删除账户的 HANDED_OVER：未删账户一律拒绝
    with pytest.raises(capacity.HandoverReleaseError):
        _direct_release(conn, account, START, "no-such-case",
                        source="HISTORICAL_REPAIR")
    assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"


# 场景 10：资金事实完整保留 ---------------------------------------------

def test_scenario10_financial_facts_preserved(conn, stack):
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    before = backup.ledger_digest(conn)
    ent_before = conn.execute(
        "SELECT COUNT(*) AS n FROM entitlement_ledger").fetchone()["n"]
    order_id = _reservation_of(conn, account["id"])["order_id"]
    now = _advance_all(conn, client, [account])
    _delete(conn, client, account, now)
    after = backup.ledger_digest(conn)
    for table in ("orders", "refunds", "payment_events"):
        assert after[table] == before[table], table
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM entitlement_ledger"
    ).fetchone()["n"] == ent_before
    res = _reservation_of(conn, account["id"])
    assert res["status"] == "RELEASED"
    assert res["order_id"] == order_id  # 订单关联原样保留


# §4.8 原子性边界 --------------------------------------------------------

def test_atomicity_authority_write_failure_rolls_back(conn, stack):
    """权威账本写入失败 → 本地预留不得变 RELEASED、删除不落定。"""
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    now = _advance_all(conn, client, [account])
    case, = [c for c in lifecycle.list_deletion_cases(conn, "PENDING")
             if c["account_id"] == account["id"]]
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    authority = Path(conn.execute("PRAGMA database_list").fetchone()[2]
                     ).parent / "deletion-authority.db"
    authority.rename(authority.with_suffix(".db.gone"))
    with pytest.raises(Exception):
        lifecycle.execute_deletion(conn, client, case["id"], now)
    assert _reservation_of(conn, account["id"])["status"] == "HANDED_OVER"
    acct = conn.execute("SELECT status FROM mail_accounts WHERE id=?",
                        (account["id"],)).fetchone()
    assert acct["status"] != "DELETED"
    assert _release_audits(conn) == []


def test_atomicity_authority_prerecorded_retry_converges(conn, stack):
    """账本已登记但本地未提交（模拟）→ 重试安全收敛、账本不重复登记。"""
    emulator, client = stack
    account = _provision(conn, client, "cap01")
    now = _advance_all(conn, client, [account])
    case, = [c for c in lifecycle.list_deletion_cases(conn, "PENDING")
             if c["account_id"] == account["id"]]
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    authority = Path(conn.execute("PRAGMA database_list").fetchone()[2]
                     ).parent / "deletion-authority.db"
    # 模拟上一尝试：账本登记成功、本地事务未提交
    assert backup.record_authoritative_deletion(
        authority, account_id=account["id"],
        normalized_address=account["normalized_address"],
        principal_id=account["stalwart_principal_id"],
        ownership_epoch=account["ownership_epoch"],
        deleted_at=utc_iso(now), actor="admin",
        deletion_case_id=case["id"])
    result = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert result["ok"], result
    records = backup.load_authoritative_deletions(authority)
    assert [r["account_id"] for r in records] == [account["id"]]  # 不重复
    assert _reservation_of(conn, account["id"])["status"] == "RELEASED"
    assert len(_release_audits(conn)) == 1
