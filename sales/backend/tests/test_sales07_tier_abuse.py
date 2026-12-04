"""SALES-07-B/C：发信冷启动台账＋封停状态机。

覆盖：档位边界、升档闸门（阻断/人工冻结/内部账户）、风险阻断的
远端同步、封停四档限制与冻结、裁决解除、TIER 与 ABUSE 在同一
权限（emailSend）上的来源隔离、TERMINATE 流转、lifecycle 挂接。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from sales_api import abuse, enforcement, lifecycle, orders, sending_tier, verification
from sales_api.db import immediate, utc_iso

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator, "client": make_client(emulator)}


def _account(stack, name: str, *, age_days: int = 0, kind: str = "COMMERCIAL"):
    conn = stack["conn"]
    pid = stack["emulator"].add_account(name, "b")
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, f"{name}@example.com", NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key=f"ta-{name}", recovery_identity_id=identity["id"],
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
            "1000, 1, 'L1', 'ACTIVE', ?, ?, ?, ?)",
            (account_id, name, pid, customer, order_no, identity["id"],
             utc_iso(created), utc_iso(created), utc_iso(created), kind))
    return account_id, pid


def _row(conn, account_id):
    return conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()


def _disabled(stack, pid):
    remote = stack["client"].get_account(pid)
    perms = remote.get("permissions") or {}
    return {k for k, v in (perms.get("disabledPermissions") or {}).items() if v}


# ------------------------------------------------------------ 档位

def test_tier_boundaries():
    assert sending_tier.tier_for_age(timedelta(days=6)) == "L1"
    assert sending_tier.tier_for_age(timedelta(days=7)) == "L2"
    assert sending_tier.tier_for_age(timedelta(days=29)) == "L2"
    assert sending_tier.tier_for_age(timedelta(days=30)) == "L3"
    assert sending_tier.TIERS["L1"]["daily"] == 50
    assert sending_tier.TIERS["L2"]["daily"] == 200
    assert sending_tier.TIERS["L3"]["daily"] == 500
    assert sending_tier.TIERS["L3"]["hourly"] == 100


def test_promotion_at_day8_and_day31(stack):
    conn = stack["conn"]
    aid, _ = _account(stack, "promo8", age_days=8)
    assert sending_tier.evaluate_account(conn, aid, NOW) == "promoted"
    row = _row(conn, aid)
    assert row["sending_tier"] == "L2"
    assert row["tier_entered_at"] == utc_iso(NOW)
    assert row["tier_change_reason"] == "AGE_7D"
    assert row["next_eligible_at"] is not None
    aid3, _ = _account(stack, "promo31", age_days=31)
    assert sending_tier.evaluate_account(conn, aid3, NOW) == "promoted"
    assert _row(conn, aid3)["sending_tier"] == "L3"
    assert _row(conn, aid3)["next_eligible_at"] is None


def test_promotion_blocked_by_risk_and_hold_and_internal(stack):
    conn = stack["conn"]
    aid, _ = _account(stack, "blocked1", age_days=10)
    sending_tier.record_risk_event(conn, aid, "RELAY_WARNING", NOW)
    assert sending_tier.evaluate_account(conn, aid, NOW) == "blocked"
    assert _row(conn, aid)["sending_tier"] == "L1"  # 阻断不降档、只停升
    sending_tier.clear_risk_block(conn, aid, actor="ops", reason="OK", now=NOW)
    assert sending_tier.evaluate_account(conn, aid, NOW) == "promoted"

    aid2, _ = _account(stack, "held1", age_days=10)
    sending_tier.set_manual_hold(conn, aid2, True, actor="ops",
                                  reason="REVIEW", now=NOW)
    assert sending_tier.evaluate_account(conn, aid2, NOW) == "blocked"

    aid3, _ = _account(stack, "internal1", age_days=40, kind="INTERNAL")
    assert sending_tier.evaluate_account(conn, aid3, NOW) == "skipped"
    assert _row(conn, aid3)["sending_tier"] == "L1"


def test_tier_block_syncs_email_send(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "sync1", age_days=1)
    account = _row(conn, aid)
    assert sending_tier.sync_account_block(conn, stack["client"], account, NOW) == "NOOP"
    sending_tier.record_risk_event(conn, aid, "BOUNCE_SPIKE", NOW)
    account = _row(conn, aid)
    out = sending_tier.sync_account_block(conn, stack["client"], account, NOW)
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # 重复同步无操作
    assert sending_tier.sync_account_block(conn, stack["client"], account, NOW) == "NOOP"
    sending_tier.clear_risk_block(conn, aid, actor="ops", reason="OK", now=NOW)
    account = _row(conn, aid)
    assert sending_tier.sync_account_block(conn, stack["client"], account, NOW) == "APPLIED"
    assert _disabled(stack, pid) == set()


def test_lifecycle_run_promotes(stack):
    conn = stack["conn"]
    aid, _ = _account(stack, "lchook", age_days=9)
    counts = lifecycle.run_lifecycle(conn, stack["client"], NOW)
    assert counts["tier"]["promoted"] == 1
    assert _row(conn, aid)["sending_tier"] == "L2"


# ------------------------------------------------------------ 封停

def test_send_restricted_case(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "case1", age_days=3)
    case_id = abuse.open_case(
        conn, aid, "BOUNCE_COMPLAINT", "report-1", "MEDIUM",
        "SEND_RESTRICTED", NOW)
    case = abuse.list_cases(conn, account_id=aid)[0]
    assert case["case_id"] == case_id
    assert case["review_deadline"] == utc_iso(NOW + timedelta(hours=24))
    assert _row(conn, aid)["abuse_status"] == "SEND_RESTRICTED"
    assert _row(conn, aid)["risk_status"] == "BLOCKED"  # 升档闸门联动
    out = abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}


def test_security_locked_freezes_main_credential(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "case2", age_days=3)
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-9", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    out = abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert out == "APPLIED"
    assert _disabled(stack, pid) == set(lifecycle.SUSPENDED_PERMISSIONS)
    remote = stack["client"].get_account(pid)
    cred = remote["credentials"]["0"]
    assert cred.get("expiresAt") is not None
    # 裁决解除 → 限制全解、凭据恢复（原本无过期 → 清除）
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="误报", now=NOW)
    out = abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert out == "APPLIED"
    assert _disabled(stack, pid) == set()
    remote = stack["client"].get_account(pid)
    assert remote["credentials"]["0"].get("expiresAt") is None
    assert _row(conn, aid)["abuse_status"] == "ACTIVE"
    assert _row(conn, aid)["risk_status"] == "OK"


def test_tier_and_abuse_share_permission_without_fighting(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "case3", age_days=3)
    # TIER 先落 emailSend
    sending_tier.record_risk_event(conn, aid, "RELAY_WARNING", NOW)
    assert sending_tier.sync_account_block(
        conn, stack["client"], _row(conn, aid), NOW) == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # ABUSE 同权限案件：远端集合不变（APPLIED/NOOP 均可），ABUSE 标记自记
    abuse.open_case(conn, aid, "ABUSE_REPORT", "r-2", "HIGH",
                    "SEND_RESTRICTED", NOW)
    abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert _disabled(stack, pid) == {"emailSend"}
    # 解除 ABUSE：emailSend 仍被 TIER 来源持有 → 必须仍禁用
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert _disabled(stack, pid) == {"emailSend"}
    # 再清 TIER 才真正恢复
    sending_tier.clear_risk_block(conn, aid, actor="ops", reason="OK", now=NOW)
    assert sending_tier.sync_account_block(
        conn, stack["client"], _row(conn, aid), NOW) == "APPLIED"
    assert _disabled(stack, pid) == set()


def test_terminate_flow(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "case4", age_days=3)
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r-3", "HIGH",
                              "ABUSE_SUSPENDED", NOW)
    abuse.decide_case(conn, case_id, "TERMINATE", decided_by="ops",
                      reason="证据确凿", now=NOW)
    assert _row(conn, aid)["abuse_status"] == "TERMINATION_PENDING"
    assert abuse.effective_scope(conn, aid) == "TERMINATION_PENDING"
    out = abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert out == "APPLIED"
    remote = stack["client"].get_account(pid)
    assert remote["credentials"]["0"].get("expiresAt") is not None
    abuse.mark_terminated(conn, aid, actor="ops", now=NOW)
    assert _row(conn, aid)["abuse_status"] == "TERMINATED"
    assert abuse.effective_scope(conn, aid) == "TERMINATED"


def test_internal_account_rejected_and_validation(stack):
    conn = stack["conn"]
    aid, _ = _account(stack, "case5", age_days=3, kind="INTERNAL")
    with pytest.raises(ValueError):
        abuse.open_case(conn, aid, "MANUAL", "x", "LOW", "SEND_RESTRICTED", NOW)
    aid2, _ = _account(stack, "case6", age_days=3)
    with pytest.raises(ValueError):
        abuse.open_case(conn, aid2, "NOPE", "x", "LOW", "SEND_RESTRICTED", NOW)
    with pytest.raises(ValueError):
        abuse.open_case(conn, aid2, "MANUAL", "x", "LOW", "NOPE", NOW)
