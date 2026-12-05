"""SALES-08 R3 (M-03) 专项验证：TIER_SYNC 的人工裁定收敛与真实租约时钟。

R2 裁决指出两处缺口，本文件逐项关闭：
- resolve_remote_op 此前没有 TIER_SYNC 的已生效/未生效分支（落入
  生命周期限制校验与 permissions+expiry 通用支、收敛落入
  RENEWAL_APPLY 支）——本文件以专用分支的三结果取证：
  ①写已落地但应答丢失 → 对账 MANUAL → 裁定 APPLIED 收敛 DONE；
  ②写未落地 → 裁定 NOT_APPLIED 收敛 FAILED；
  ③远端既非 before 亦非 target → 两种裁定都必须拒绝且不消耗证据。
- sync_account_tier 的租约校验此前用调用方固定 tick，判断不了
  远端调用期间租约过期——以真实墙钟校验后：调用期间过期 →
  执行权丢失（WAIT、op 不落 DONE），其后对账＋裁定收敛。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from sales_api import lifecycle, remote_ops, sending_tier
from sales_api.db import immediate
from sales_api.stalwart_client import StalwartError, StalwartUnavailable

from conftest import NOW
from test_sales08_r2 import _account, _set_remote_perms, _tier_ops


@pytest.fixture()
def stack(conn):
    from jmap_emulator import JmapEmulator, make_client

    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def _expire_lease(conn, op):
    with immediate(conn):
        conn.execute(
            "UPDATE account_remote_ops SET "
            "lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (op["id"],))
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()


def _resolve(conn, client, op, terminal):
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="executor verified stopped (R3 test)",
        recorded_by="ops-r3",
        expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=NOW)
    return lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-r3",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": terminal,
                  "termination_record_id": record_id},
        now=NOW), record_id


def _op_state(conn, op_id):
    return conn.execute(
        "SELECT state FROM account_remote_ops WHERE id=?",
        (op_id,)).fetchone()["state"]


# ---------------------------------------------------------- 结果①
def test_tier_sync_response_lost_resolves_applied(stack):
    """写已落地但应答丢失：sync UNKNOWN → 对账 MANUAL →
    人工裁定 APPLIED（专用分支双重验证）→ DONE＋TIER_SYNCED 审计。"""
    conn, client = stack["conn"], stack["client"]
    aid, pid, row = _account(stack, "lost1", tier="L2")
    original = client.set_account_permissions

    def apply_then_lose(principal_id, permissions):
        original(principal_id, permissions)
        raise StalwartUnavailable("response lost after write")

    client.set_account_permissions = apply_then_lose
    try:
        out = sending_tier.sync_account_tier(conn, client, row, NOW)
    finally:
        client.set_account_permissions = original
    assert out == "UNKNOWN"
    op = _expire_lease(conn, _tier_ops(conn, aid)[-1])
    assert sending_tier.reconcile_tier_op(conn, client, op, NOW) == "MANUAL"
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    result, record_id = _resolve(conn, client, op, "APPLIED")
    assert result["ok"] is True and result["state"] == "DONE"
    assert _op_state(conn, op["id"]) == "DONE"
    audits = conn.execute(
        "SELECT * FROM audit_events WHERE event_type='TIER_SYNCED' "
        "AND subject_ref=?", (aid,)).fetchall()
    assert audits and json.loads(
        audits[-1]["detail_json"])["via"] == "REMOTE_OP_RESOLUTION"
    # 证据一次性：op 已终态，同一记录不得再放行任何裁定
    again = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-r3",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED",
                  "termination_record_id": record_id}, now=NOW)
    assert again["ok"] is False


# ---------------------------------------------------------- 结果②
def test_tier_sync_write_never_landed_resolves_not_applied(stack):
    """写未落地：sync UNKNOWN（远端未变）→ 裁定 NOT_APPLIED
    （专用分支以远端全等 before 取证）→ FAILED。"""
    conn, client = stack["conn"], stack["client"]
    aid, pid, row = _account(stack, "lost2", tier="L2")
    original = client.set_account_permissions

    def boom(principal_id, permissions):
        raise StalwartError("write refused before applying")

    client.set_account_permissions = boom
    try:
        out = sending_tier.sync_account_tier(conn, client, row, NOW)
    finally:
        client.set_account_permissions = original
    assert out == "UNKNOWN"
    op = _expire_lease(conn, _tier_ops(conn, aid)[-1])
    # 远端未变：对账保持 UNKNOWN（不回 INTENT、不自证）
    assert sending_tier.reconcile_tier_op(conn, client, op, NOW) == "WAIT"
    assert _op_state(conn, op["id"]) == "UNKNOWN"
    result, _ = _resolve(conn, client, op, "NOT_APPLIED")
    assert result["ok"] is True and result["state"] == "FAILED"
    assert _op_state(conn, op["id"]) == "FAILED"


# ---------------------------------------------------------- 结果③
def test_tier_sync_indeterminate_remote_rejects_both_terminals(stack):
    """远端既非 before 亦非 target：APPLIED 与 NOT_APPLIED 都必须
    拒绝（REMOTE_RESULT_MISMATCH），证据不消耗、op 保持 MANUAL。"""
    conn, client = stack["conn"], stack["client"]
    aid, pid, row = _account(stack, "lost3", tier="L2")
    original = client.set_account_permissions

    def boom(principal_id, permissions):
        raise StalwartError("write boom")

    client.set_account_permissions = boom
    try:
        out = sending_tier.sync_account_tier(conn, client, row, NOW)
    finally:
        client.set_account_permissions = original
    assert out == "UNKNOWN"
    # 第三方把远端改到既非 before（无标记）亦非 target（L2）的 L3
    _set_remote_perms(stack, pid, {
        "@type": "Merge", "enabledPermissions": {"suzuTierL3": True},
        "disabledPermissions": {}})
    op = _expire_lease(conn, _tier_ops(conn, aid)[-1])
    assert sending_tier.reconcile_tier_op(conn, client, op, NOW) == "MANUAL"
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    record_id = remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED", detail="verified stopped",
        recorded_by="ops-r3", expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=NOW)
    for terminal in ("APPLIED", "NOT_APPLIED"):
        result = lifecycle.resolve_remote_op(
            conn, client, op["id"], operator="ops-r3",
            executor=op["executor"],
            execution_epoch=op["execution_epoch"],
            evidence={"terminal_state": terminal,
                      "termination_record_id": record_id}, now=NOW)
        assert result["ok"] is False
        assert result["blocked_reason"] == "REMOTE_RESULT_MISMATCH"
    assert _op_state(conn, op["id"]) == "MANUAL"
    record = remote_ops.find_op_termination_record(conn, record_id)
    assert record["consumed_at"] is None


# ------------------------------------------------- 执行权中途丢失
def test_tier_sync_lease_expires_during_remote_call(stack, monkeypatch):
    """远端调用期间租约过期：固定 tick 校验看不见（旧行为会读回后
    落 DONE），真实墙钟校验必须判执行权丢失——sync 返回 WAIT、
    op 不落 DONE；其后对账停 MANUAL、裁定 APPLIED 收敛 DONE。"""
    conn, client = stack["conn"], stack["client"]
    aid, pid, row = _account(stack, "slow1", tier="L2")
    monkeypatch.setattr(remote_ops, "LEASE_SECONDS", 1)
    original = client.set_account_permissions

    def slow_write(principal_id, permissions):
        time.sleep(1.3)
        return original(principal_id, permissions)

    client.set_account_permissions = slow_write
    real_now = datetime.now(timezone.utc)
    try:
        out = sending_tier.sync_account_tier(conn, client, row, real_now)
    finally:
        client.set_account_permissions = original
    assert out == "WAIT"  # 执行权在调用期间丢失，不得自证完成
    op = _tier_ops(conn, aid)[-1]
    assert op["state"] == "RUNNING"  # 写已落地但 op 未被旧执行者关闭
    # 写其实落地了：对账观测目标态 → MANUAL → 裁定收敛
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    assert sending_tier.reconcile_tier_op(
        conn, client, op, datetime.now(timezone.utc)) == "MANUAL"
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    result, _ = _resolve(conn, client, op, "APPLIED")
    assert result["ok"] is True and result["state"] == "DONE"
