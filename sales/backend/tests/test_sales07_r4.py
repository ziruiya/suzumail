"""SALES-07 R4 返工（R3 裁决 4 个 P0 子残余）专项验证。

- M02_PREEXISTING_RESTRICTION_PROVENANCE：远端既存限制（非任何
  销售侧来源施加）记入来源台账，来源冒领后解除时不得被减掉；
  外部自行解除且无人需要时台账修剪、不凭台账重禁。
- M05_AUTHORITY_WRITE_FAIL_CLOSED：权威删除账本的追加与初始化
  严格分离——未初始化/被替换/丢失的账本一律 fail-closed，追加
  绝不顺带重建。
- M05_UNPROVEN_PURGE_GATE：verify_restore 的 ok 被未证明清除
  记录（墓碑 purge 时间为 NULL）阻断，局部核验全过也不放行。
- M06_QUOTA_UNCERTAIN_EXECUTION：提额不确定写入进 UNKNOWN 保
  护态（台账保持 PENDING_REMOTE、op 不释放），新提额不得并发
  越过；只能经 reconcile 观察＋resolve 终止证据＋新鲜读回双重
  验证收敛（裁决反例：A 的迟到写落地后 B 才可执行）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from sales_api import (
    abuse, backup, enforcement, lifecycle, ops_admin, orders,
    remote_ops, verification,
)
from sales_api.db import immediate, utc_iso
from sales_api.stalwart_client import StalwartError, StalwartUnavailable

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import FakeDisk, make_inputs


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def _account(stack, name: str):
    conn = stack["conn"]
    pid = stack["emulator"].add_account(name, "b")
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, f"{name}@example.com", NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key=f"r4-{name}", recovery_identity_id=identity["id"],
        now=NOW)
    account_id = f"acct-{name}"
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at, "
            "tier_entered_at, account_kind) VALUES (?, ?, ?, ?, ?, ?, "
            "1000, 1, 'L1', 'ACTIVE', ?, ?, ?, 'COMMERCIAL')",
            (account_id, name, pid, customer, order_no, identity["id"],
             utc_iso(NOW), utc_iso(NOW), utc_iso(NOW)))
    return account_id, pid


def _disabled(stack, pid):
    remote = stack["client"].get_account(pid)
    perms = remote.get("permissions") or {}
    return {k for k, v in (perms.get("disabledPermissions") or {}).items()
            if v}


def _quota_account(conn, emulator, name, quota=1000):
    pid = emulator.add_account(name, "b", quota=quota)
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, f"{name}@example.com", NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=quota,
        idempotency_key=f"r4q-{name}", recovery_identity_id=identity["id"],
        now=NOW)
    account_id = f"acct-{name}"
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at, "
            "tier_entered_at, account_kind) VALUES (?, ?, ?, ?, ?, ?, "
            "?, 1, 'L1', 'ACTIVE', ?, ?, ?, 'COMMERCIAL')",
            (account_id, name, pid, customer, order_no, identity["id"],
             quota, utc_iso(NOW), utc_iso(NOW), utc_iso(NOW)))
    return account_id, pid


def _register_grant(conn, aid, delta):
    return ops_admin.register_quota_grant(
        conn, aid, delta, actor="ops", reason="测试提额", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())


def _grant_row(conn, grant_id):
    return conn.execute(
        "SELECT * FROM quota_grants WHERE id=?", (grant_id,)).fetchone()


def _quota_op(conn, account_id):
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE account_id=? AND "
        "op_kind='QUOTA_GRANT' ORDER BY rowid DESC LIMIT 1",
        (account_id,)).fetchone()


def _termination_record(conn, op, now):
    return remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="executor confirmed exited", recorded_by="ops",
        expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=now)


def _resolve(conn, client, op, terminal, record_id, now):
    return lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": terminal,
                  "termination_record_id": record_id}, now=now)


# ------------------------------------------------------------ M-02

def test_abuse_demand_does_not_claim_preexisting_restriction(stack):
    """R3 反例原文：远端原本已经禁用 emailSend，但不是任何销售
    侧来源施加的限制；ABUSE 随后要求同一限制并记录完整需求——
    案件解除时该权限不许被减掉。"""
    conn = stack["conn"]
    client = stack["client"]
    aid, pid = _account(stack, "pre1")
    # 管理员在 Stalwart 侧独立禁用（不经销售系统、无任何登记）
    client.set_account_permissions(pid, {
        "@type": "Merge",
        "disabledPermissions": {"emailSend": True}})
    assert _disabled(stack, pid) == {"emailSend"}
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r4-m02",
                              "HIGH", "SEND_RESTRICTED", NOW)
    assert abuse.apply_account_state(conn, client, aid, NOW) == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # 来源归属三分：ABUSE 记自己的需求；既存部分归台账、不归 ABUSE
    assert enforcement.load_marks(conn, aid, "ABUSE")["disabled"] == \
        {"emailSend"}
    assert enforcement.load_preexisting(conn, aid) == {"emailSend"}
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE account_id=? AND "
        "op_kind='ENFORCE' ORDER BY rowid DESC LIMIT 1",
        (aid,)).fetchone()
    plan = json.loads(op["detail_json"])["plan"]
    assert plan["preexisting_before"] == []
    assert plan["preexisting_after"] == ["emailSend"]
    # 结案 LIFT：ABUSE 需求撤完，既存限制必须原样保留
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert abuse.apply_account_state(conn, client, aid, NOW) in \
        ("APPLIED", "NOOP")
    assert _disabled(stack, pid) == {"emailSend"}
    assert enforcement.load_marks(conn, aid, "ABUSE")["disabled"] == set()
    assert enforcement.load_preexisting(conn, aid) == {"emailSend"}


def test_preexisting_pruned_after_external_release(stack):
    """既存限制被外部持有者自行解除、且无任一来源现行需要时，
    台账必须修剪——后续无关需求的重算不许凭台账把它重禁。"""
    conn = stack["conn"]
    client = stack["client"]
    aid, pid = _account(stack, "pre2")
    client.set_account_permissions(pid, {
        "@type": "Merge",
        "disabledPermissions": {"emailSend": True}})
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r4-m02b",
                              "HIGH", "SEND_RESTRICTED", NOW)
    assert abuse.apply_account_state(conn, client, aid, NOW) == "APPLIED"
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert abuse.apply_account_state(conn, client, aid, NOW) in \
        ("APPLIED", "NOOP")
    assert _disabled(stack, pid) == {"emailSend"}
    assert enforcement.load_preexisting(conn, aid) == {"emailSend"}
    # 外部持有者自行解除
    client.set_account_permissions(pid, {
        "@type": "Merge", "disabledPermissions": {}})
    assert _disabled(stack, pid) == set()
    # 无关来源的新需求触发重算：台账修剪，emailSend 不被重禁
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (aid,)).fetchone())
    out = enforcement.apply_source_restrictions(
        conn, client, account, "TIER", {"emailReceive"}, False, NOW,
        executor="ops")
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailReceive"}
    assert enforcement.load_preexisting(conn, aid) == set()


# ------------------------------------------------- M-05 写入 fail-closed

def _record(path, account_id):
    return backup.record_authoritative_deletion(
        path, account_id=account_id, normalized_address="victim",
        principal_id="p-victim", ownership_epoch=1,
        deleted_at=utc_iso(NOW), actor="ops", deletion_case_id="case-1")


def test_record_append_never_creates_ledger(tmp_path):
    """未初始化路径：追加抛 FileNotFoundError 且绝不顺带建账本
    ——初始化与日常追加严格分离。"""
    missing = tmp_path / "authority.db"
    with pytest.raises(FileNotFoundError):
        _record(missing, "a1")
    assert not missing.exists()


def test_record_append_replaced_file_fails_closed(tmp_path):
    """账本文件被替换（无权威表的 SQLite）：追加抛 ValueError，
    不许靠建表把替换文件冒充成账本。"""
    replaced = tmp_path / "authority.db"
    raw = sqlite3.connect(replaced)
    raw.execute("CREATE TABLE something_else (x INTEGER)")
    raw.commit()
    raw.close()
    with pytest.raises(ValueError):
        _record(replaced, "a1")


def test_record_append_after_init_and_ledger_loss(tmp_path):
    """显式初始化后追加与幂等照旧；账本丢失后追加 fail-closed，
    绝不重建只含新记录的残缺账本冒充完整权威。"""
    path = tmp_path / "authority.db"
    backup.initialize_authority(path)
    assert _record(path, "a1") is True
    assert _record(path, "a1") is False  # 重复登记幂等保留
    path.unlink()
    with pytest.raises(FileNotFoundError):
        _record(path, "a2")
    assert not path.exists()


# ------------------------------------------------- M-05 未证明清除硬门

def test_verify_restore_blocked_by_unproven_purge(conn, tmp_path):
    """恢复过滤中和出的墓碑远端清除未证明：复活/账本/权威局部
    核验全过，verify_restore 的 ok 仍必须被硬门阻断并逐条列
    出；清除证明落账后才放行。"""
    authority = tmp_path / "authority.db"
    backup.initialize_authority(authority)
    victim = "acct-gate"
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at, "
            "tier_entered_at, account_kind) VALUES (?, 'gate1', "
            "'pid-gate', 'cust', 'ord', 'ident', 1000, 3, 'L1', "
            "'ACTIVE', ?, ?, ?, 'COMMERCIAL')",
            (victim, utc_iso(NOW), utc_iso(NOW), utc_iso(NOW)))
    backup.record_authoritative_deletion(
        authority, account_id=victim, normalized_address="gate1",
        principal_id="pid-gate", ownership_epoch=3,
        deleted_at=utc_iso(NOW), deletion_case_id="case-gate",
        actor="ops")
    handled = backup.apply_restore_filter(conn, authority, NOW)
    assert len(handled) == 1 and handled[0]["purge_proven"] is False
    result = backup.verify_restore(conn, authority_path=authority)
    assert result["resurrections"] == []
    assert result["authority_error"] is None
    assert not result["ok"], result
    assert [p["account_id"] for p in result["unproven_purges"]] == \
        [victim]
    # 清除证明落账（SALES-08 演练取证的落点）后才放行
    with immediate(conn):
        conn.execute(
            "UPDATE tombstones SET purged_at=?, purge_verified_at=? "
            "WHERE former_account_id=?",
            (utc_iso(NOW), utc_iso(NOW), victim))
    result = backup.verify_restore(conn, authority_path=authority)
    assert result["unproven_purges"] == []
    assert result["ok"], result


# ------------------------------------------------------------ M-06

def test_quota_uncertain_write_holds_until_resolved_applied(stack):
    """R3 反例原文：提额 A 发出写入后网络超时（写实际迟到落
    地）——A 不许 FAILED＋op DONE 释放保护；B 不许越过未决的
    A 并发执行；A 只能经 reconcile 观察＋终止证据＋新鲜读回
    裁决为 APPLIED 收敛，其后 B 才可执行且不被旧写覆盖。"""
    conn = stack["conn"]
    client = stack["client"]
    aid, pid = _quota_account(conn, stack["emulator"], name="qunc")
    grant_a = _register_grant(conn, aid, 500)
    assert grant_a["status"] == "PENDING_REMOTE"
    real_set = client.set_disk_quota

    def late_write(principal_id, quota):
        real_set(principal_id, quota)          # 写实际落地
        raise StalwartUnavailable("timeout")   # 执行方等不到确认

    client.set_disk_quota = late_write
    try:
        out = ops_admin.apply_quota_grant(
            conn, client, grant_a["grant_id"], NOW)
    finally:
        client.set_disk_quota = real_set
    assert out["status"] == "UNKNOWN", out
    # 台账不冒判失败、op 不释放：保护保持
    assert _grant_row(conn, grant_a["grant_id"])["status"] == \
        "PENDING_REMOTE"
    op = _quota_op(conn, aid)
    assert op["state"] == "UNKNOWN"
    plan = json.loads(op["detail_json"])["plan"]
    assert plan["quota_before"] == 1000
    assert plan["quota_after"] == 1500
    # 迟到写已落地，但未决期间 B 不许并发越过
    assert client.disk_quota_of(client.get_account(pid)) == 1500
    grant_b = _register_grant(conn, aid, 500)
    out_b = ops_admin.apply_quota_grant(
        conn, client, grant_b["grant_id"], NOW)
    assert out_b["status"] == "PENDING_REMOTE"
    assert out_b["reason"] == "REMOTE_OP_IN_FLIGHT"
    # reconcile：达标只记观察停 MANUAL，不自动收敛
    out = lifecycle.reconcile_remote_ops(
        conn, client, remote_ops.get_op(conn, op["id"]),
        NOW + timedelta(minutes=6))
    assert out == "MANUAL"
    op = remote_ops.get_op(conn, op["id"])
    assert op["state"] == "MANUAL"
    # 无终止记录的裁决被证据门拒绝，台账不动
    res = _resolve(conn, client, op, "APPLIED", "missing-record",
                   NOW + timedelta(minutes=7))
    assert not res["ok"]
    assert _grant_row(conn, grant_a["grant_id"])["status"] == \
        "PENDING_REMOTE"
    # 终止记录＋新鲜读回双重验证 → APPLIED 同事务收敛
    record_id = _termination_record(conn, op, NOW + timedelta(minutes=7))
    res = _resolve(conn, client, op, "APPLIED", record_id,
                   NOW + timedelta(minutes=8))
    assert res["ok"] and res["state"] == "DONE", res
    assert _grant_row(conn, grant_a["grant_id"])["status"] == "APPLIED"
    assert remote_ops.get_op(conn, op["id"])["state"] == "DONE"
    # 保护解除后 B 才可执行，最终配额以 B 的新目标为准
    out_b = ops_admin.apply_quota_grant(
        conn, client, grant_b["grant_id"], NOW + timedelta(minutes=9))
    assert out_b["status"] == "APPLIED", out_b
    assert client.disk_quota_of(client.get_account(pid)) == 2000


def test_quota_write_never_landed_resolves_not_applied(stack):
    """写根本未落地的不确定写入：reconcile 保持 UNKNOWN（不回
    INTENT 让新执行者与旧写交错），裁决 NOT_APPLIED 后 op 收
    敛 FAILED、台账仍 PENDING_REMOTE 可安全重跑并成功。"""
    conn = stack["conn"]
    client = stack["client"]
    aid, pid = _quota_account(conn, stack["emulator"], name="qnl")
    grant = _register_grant(conn, aid, 500)
    real_set = client.set_disk_quota

    def dead_write(principal_id, quota):
        raise StalwartUnavailable("connection reset")

    client.set_disk_quota = dead_write
    try:
        out = ops_admin.apply_quota_grant(
            conn, client, grant["grant_id"], NOW)
    finally:
        client.set_disk_quota = real_set
    assert out["status"] == "UNKNOWN", out
    assert client.disk_quota_of(client.get_account(pid)) == 1000
    op = _quota_op(conn, aid)
    assert op["state"] == "UNKNOWN"
    out = lifecycle.reconcile_remote_ops(
        conn, client, remote_ops.get_op(conn, op["id"]),
        NOW + timedelta(minutes=6))
    assert out == "WAIT"
    assert remote_ops.get_op(conn, op["id"])["state"] == "UNKNOWN"
    record_id = _termination_record(conn, op, NOW + timedelta(minutes=7))
    res = _resolve(conn, client, op, "NOT_APPLIED", record_id,
                   NOW + timedelta(minutes=8))
    assert res["ok"] and res["state"] == "FAILED", res
    assert _grant_row(conn, grant["grant_id"])["status"] == \
        "PENDING_REMOTE"
    out = ops_admin.apply_quota_grant(
        conn, client, grant["grant_id"], NOW + timedelta(minutes=9))
    assert out["status"] == "APPLIED", out
    assert client.disk_quota_of(client.get_account(pid)) == 1500


def test_quota_prewrite_failure_still_failed(stack):
    """写前失败（主体核验在 plan 提交前失败、无写发出）维持既
    有口径：FAILED＋op DONE，结果确定、保护可释放——UNKNOWN
    只留给写已发出或 plan 已提交后的不确定。"""
    conn = stack["conn"]
    client = stack["client"]
    aid, pid = _quota_account(conn, stack["emulator"], name="qpre")
    grant = _register_grant(conn, aid, 500)
    real_get = client.get_account

    def boom(principal_id):
        raise StalwartError("read failed before any write")

    client.get_account = boom
    try:
        out = ops_admin.apply_quota_grant(
            conn, client, grant["grant_id"], NOW)
    finally:
        client.get_account = real_get
    assert out["status"] == "FAILED", out
    assert _grant_row(conn, grant["grant_id"])["status"] == "FAILED"
    assert _quota_op(conn, aid)["state"] == "DONE"
