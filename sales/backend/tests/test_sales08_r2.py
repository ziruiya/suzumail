"""SALES-08 R2 (D-1) 销售侧专项验证：档位标记远端同步。

- tier_permissions_after 纯函数：只动两个档位标记，disabledPermissions
  （ABUSE/生命周期/管理员限制）与豁免标记逐字保全。
- sync_account_tier：晋级真落远端标记（M-03）；已达目标 NOOP；降档
  摘除标记；INTERNAL 跳过（豁免由运维授予，本同步永不写）。
- 失败分类：plan 落盘后写失败＝UNKNOWN（不许 FAILED 释放）；对账
  读到目标态只记证据停 MANUAL，不自证收敛（同 ENFORCE 纪律）。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from sales_api import orders, remote_ops, sending_tier, verification
from sales_api.db import immediate, utc_iso
from sales_api.stalwart_client import StalwartError

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def _account(stack, name: str, *, tier: str = "L1", age_days: int = 0,
             kind: str = "COMMERCIAL"):
    conn = stack["conn"]
    pid = stack["emulator"].add_account(name, "b")
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, f"{name}@example.com", NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key=f"r2-{name}", recovery_identity_id=identity["id"],
        now=NOW)
    created = NOW - timedelta(days=age_days)
    account_id = f"acct-{name}"
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at, "
            "tier_entered_at, account_kind) VALUES (?, ?, ?, ?, ?, ?, "
            "1000, 1, ?, 'ACTIVE', ?, ?, ?, ?)",
            (account_id, name, pid, customer, order_no, identity["id"],
             tier, utc_iso(created), utc_iso(created), utc_iso(created),
             kind))
    row = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
    return account_id, pid, row


def _remote_perms(stack, pid):
    remote = stack["client"].get_account(pid)
    return remote.get("permissions") or {}


def _set_remote_perms(stack, pid, perms):
    stack["emulator"].accounts[pid]["permissions"] = perms


def _tier_ops(conn, account_id):
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE account_id=? AND "
        "op_kind='TIER_SYNC' ORDER BY rowid", (account_id,)).fetchall()


# ---------------------------------------------------------- 纯函数

def test_permissions_after_only_touches_tier_markers():
    before = {
        "@type": "Merge",
        "enabledPermissions": {"suzuTierExempt": True, "calendar": True},
        "disabledPermissions": {"emailSend": True},
    }
    after = sending_tier.tier_permissions_after(before, "L2")
    assert after["enabledPermissions"] == {
        "suzuTierExempt": True, "calendar": True, "suzuTierL2": True}
    assert after["disabledPermissions"] == {"emailSend": True}
    # 降回 L1：两个档位标记全摘，豁免与禁用不动
    back = sending_tier.tier_permissions_after(after, "L1")
    assert back["enabledPermissions"] == {
        "suzuTierExempt": True, "calendar": True}
    assert back["disabledPermissions"] == {"emailSend": True}
    # L2 -> L3 只换标记
    up = sending_tier.tier_permissions_after(after, "L3")
    assert up["enabledPermissions"]["suzuTierL3"] is True
    assert "suzuTierL2" not in up["enabledPermissions"]


def test_tier_of_permissions_resolution():
    assert sending_tier.tier_of_permissions({}) == "L1"
    assert sending_tier.tier_of_permissions(
        {"enabledPermissions": {"suzuTierL2": True}}) == "L2"
    assert sending_tier.tier_of_permissions(
        {"enabledPermissions": {"suzuTierL2": True,
                                "suzuTierL3": True}}) == "L3"
    assert sending_tier.tier_of_permissions(
        {"enabledPermissions": {"suzuTierL2": False}}) == "L1"


# ---------------------------------------------------------- 同步

def test_sync_promotion_writes_marker(stack):
    aid, pid, row = _account(stack, "promo", tier="L2")
    out = sending_tier.sync_account_tier(
        stack["conn"], stack["client"], row, NOW)
    assert out == "APPLIED"
    perms = _remote_perms(stack, pid)
    assert perms["enabledPermissions"]["suzuTierL2"] is True
    ops = _tier_ops(stack["conn"], aid)
    assert ops and ops[-1]["state"] == "DONE"


def test_sync_noop_when_marker_present(stack):
    aid, pid, row = _account(stack, "alset", tier="L3")
    _set_remote_perms(stack, pid, {
        "@type": "Merge", "enabledPermissions": {"suzuTierL3": True},
        "disabledPermissions": {}})
    out = sending_tier.sync_account_tier(
        stack["conn"], stack["client"], row, NOW)
    assert out == "NOOP"


def test_sync_preserves_abuse_block(stack):
    """M-03：账户带 ABUSE 的 emailSend 禁用时晋级——标记照落，
    禁用集逐字不变（晋级不解除既有限制）。"""
    aid, pid, row = _account(stack, "blocked", tier="L2")
    _set_remote_perms(stack, pid, {
        "@type": "Merge", "enabledPermissions": {},
        "disabledPermissions": {"emailSend": True}})
    out = sending_tier.sync_account_tier(
        stack["conn"], stack["client"], row, NOW)
    assert out == "APPLIED"
    perms = _remote_perms(stack, pid)
    assert perms["enabledPermissions"]["suzuTierL2"] is True
    assert perms["disabledPermissions"] == {"emailSend": True}


def test_sync_demotion_removes_marker(stack):
    aid, pid, row = _account(stack, "demo", tier="L1")
    _set_remote_perms(stack, pid, {
        "@type": "Merge", "enabledPermissions": {"suzuTierL3": True},
        "disabledPermissions": {}})
    out = sending_tier.sync_account_tier(
        stack["conn"], stack["client"], row, NOW)
    assert out == "APPLIED"
    perms = _remote_perms(stack, pid)
    assert "suzuTierL3" not in (perms.get("enabledPermissions") or {})


def test_sync_internal_skipped(stack):
    aid, pid, row = _account(stack, "inner", tier="L1", kind="INTERNAL")
    out = sending_tier.sync_account_tier(
        stack["conn"], stack["client"], row, NOW)
    assert out == "SKIPPED"
    assert _remote_perms(stack, pid) == {}
    assert _tier_ops(stack["conn"], aid) == []


def test_sync_write_failure_unknown_then_reconcile(stack):
    """plan 落盘后远端写抛错：分类 UNKNOWN 不释放；远端随后被观测
    到目标态时对账只记证据停 MANUAL（不自证收敛）。"""
    conn = stack["conn"]
    aid, pid, row = _account(stack, "flaky", tier="L2")
    client = stack["client"]
    original = client.set_account_permissions

    def boom(principal_id, permissions):
        raise StalwartError("write boom")

    client.set_account_permissions = boom
    try:
        out = sending_tier.sync_account_tier(conn, client, row, NOW)
    finally:
        client.set_account_permissions = original
    assert out == "UNKNOWN"
    op = _tier_ops(conn, aid)[-1]
    assert op["state"] == "UNKNOWN"
    # 远端未变 + 租约过期：对账保持 UNKNOWN/WAIT，不回 INTENT
    with immediate(conn):
        conn.execute(
            "UPDATE account_remote_ops SET "
            "lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (op["id"],))
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    assert sending_tier.reconcile_tier_op(conn, client, op, NOW) == "WAIT"
    # 远端实际已达目标（写其实落地了）：记证据、停 MANUAL
    _set_remote_perms(stack, pid, {
        "@type": "Merge", "enabledPermissions": {"suzuTierL2": True},
        "disabledPermissions": {}})
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    assert sending_tier.reconcile_tier_op(conn, client, op, NOW) == "MANUAL"
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    assert op["state"] == "MANUAL"
    detail = json.loads(op["detail_json"])
    assert detail["plan"]["target_observed_at"]


def test_evaluate_then_sync_end_to_end(stack):
    """账龄 8 天 ACTIVE 账户：台账晋级 L2 后同步把标记落到远端。"""
    conn = stack["conn"]
    aid, pid, row = _account(stack, "aged", tier="L1", age_days=8)
    outcome = sending_tier.evaluate_account(conn, aid, NOW)
    assert outcome == "promoted"
    row = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (aid,)).fetchone()
    assert row["sending_tier"] == "L2"
    out = sending_tier.sync_account_tier(conn, stack["client"], row, NOW)
    assert out == "APPLIED"
    perms = _remote_perms(stack, pid)
    assert perms["enabledPermissions"]["suzuTierL2"] is True
