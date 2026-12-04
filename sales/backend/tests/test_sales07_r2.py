"""SALES-07 R2 返工（R1 裁决 M-01～M-07＋D5/D6）专项验证。

- M-01：ENFORCE 复用 SALES-06 纪律——plan 持久化、双写中途失败
  进 UNKNOWN 不释放、reconcile 达标只停 MANUAL、resolve 以终止
  记录＋新鲜读回双重验证收敛、假证据拒绝。
- M-02：限制来源独立需求并集——TIER/ABUSE 同权限任意顺序解除、
  双来源冻结（ABUSE×lifecycle）任意顺序解除不误解冻。
- M-03：同事务硬顶（真实并发，D5）、恢复邮箱计入未付款订单、
  幂等重提不耗频率且达上限后仍返回原单。
- M-04：UPHOLD 不被 effective_scope 收敛；风险来源独立保存、
  逐来源清除；开案与风险登记同事务落账。
- M-05：独立权威删除记录——旧备份恢复被权威对账拦下、权威
  缺失 fail-closed、恢复过滤中和、删除完成漏斗登记权威。
- M-06：提额台账三同步＋远端写读回；人工退款绑定/核对/防重。
- M-07：E3 覆盖开通 Saga 与续租失败入口；E4 逐笔退款身份。
"""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from sales_api import (
    abuse, backup, capacity, enforcement, lifecycle, ops_admin,
    orders, payments, provisioning, remote_ops, risk, sending_tier,
    storefront, telegram_notify, verification,
)
from sales_api.db import connect, immediate, migrate, parse_iso, utc_iso
from sales_api.stalwart_client import StalwartUnavailable

from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client
from payment_fixtures import make_unpaid_order
from test_provisioning import DOMAIN, FakeDisk, make_inputs, make_paid_order


@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def _account(stack, name: str, *, age_days: int = 0):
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
            "1000, 1, 'L1', 'ACTIVE', ?, ?, ?, 'COMMERCIAL')",
            (account_id, name, pid, customer, order_no, identity["id"],
             utc_iso(created), utc_iso(created), utc_iso(created)))
    return account_id, pid


def _row(conn, account_id):
    return conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()


def _disabled(stack, pid):
    remote = stack["client"].get_account(pid)
    perms = remote.get("permissions") or {}
    return {k for k, v in (perms.get("disabledPermissions") or {}).items()
            if v}


def _enforce_ops(conn, account_id):
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE account_id=? AND "
        "op_kind='ENFORCE' ORDER BY rowid", (account_id,)).fetchall()


def _resolve(conn, client, op, terminal, record_id, now):
    return lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": terminal,
                  "termination_record_id": record_id}, now=now)


def _termination_record(conn, op, now):
    return remote_ops.record_op_termination(
        conn, op["id"], kind="TERMINATED",
        detail="executor confirmed exited", recorded_by="ops",
        expected_executor=op["executor"],
        expected_epoch=op["execution_epoch"], now=now)


def _outbox(conn, event):
    rows = conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='OPS_TELEGRAM' "
        "ORDER BY rowid").fetchall()
    return [json.loads(r["payload_json"]) for r in rows
            if json.loads(r["payload_json"]).get("event") == event]


# ------------------------------------------------------------ M-01

def test_enforce_plan_persisted_before_remote_writes(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "plan1")
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-1", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    assert abuse.apply_account_state(conn, stack["client"], aid, NOW) \
        == "APPLIED"
    op = _enforce_ops(conn, aid)[-1]
    assert op["state"] == "DONE"
    detail = json.loads(op["detail_json"])
    plan = detail["plan"]
    # plan 在远端写之前落盘：写前/目标权限集、冻结写、marks 前后态
    assert plan["permissions_before"].get("disabledPermissions") in (
        None, {})
    assert set(plan["desired_total"]) == \
        set(lifecycle.SUSPENDED_PERMISSIONS)
    assert plan["freeze_write"] is not None
    assert plan["marks_before"]["disabled"] == []
    assert set(plan["marks_after"]["disabled"]) == \
        set(lifecycle.SUSPENDED_PERMISSIONS)
    assert plan["marks_after"]["freeze_applied"] is True
    assert detail["pid"] == pid


def test_enforce_second_write_failure_goes_unknown_not_released(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "plan2")
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-2", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    client = stack["client"]
    original = client.set_credentials_expiry_map

    def boom(principal_id, mapping):
        raise StalwartUnavailable("connection reset")

    client.set_credentials_expiry_map = boom
    try:
        out = abuse.apply_account_state(conn, client, aid, NOW)
    finally:
        client.set_credentials_expiry_map = original
    # 第一写（冻结）异常且属不可用类 → UNKNOWN，绝不 FAILED 释放
    assert out == "UNKNOWN"
    op = _enforce_ops(conn, aid)[-1]
    assert op["state"] == "UNKNOWN"
    # marks 未收敛：ABUSE 来源没有把未完成的冻结冒认为已生效
    marks = enforcement.load_marks(conn, aid, "ABUSE")
    assert marks["freeze_applied"] is False
    assert marks["disabled"] == set()
    # 远端补齐到目标后 reconcile 只停 MANUAL（等人凭终止证据确认）
    plan = json.loads(op["detail_json"])["plan"]
    client.set_account_permissions(pid, {
        "@type": "Merge",
        "disabledPermissions": {
            name: True for name in lifecycle.SUSPENDED_PERMISSIONS},
    })
    client.set_credentials_expiry_map(
        pid, {plan["password_key"]: parse_iso(plan["freeze_write"][1])})
    out = lifecycle.reconcile_remote_ops(
        conn, client, _enforce_ops(conn, aid)[-1],
        NOW + timedelta(minutes=6))
    assert out == "MANUAL"
    op = _enforce_ops(conn, aid)[-1]
    assert op["state"] == "MANUAL"
    plan = json.loads(op["detail_json"])["plan"]
    assert plan["target_observed_at"]
    # resolve：终止记录＋新鲜读回双重验证 → DONE 且 marks 同事务收敛
    record_id = _termination_record(conn, op, NOW + timedelta(minutes=7))
    out = _resolve(conn, client, op, "APPLIED", record_id,
                   NOW + timedelta(minutes=8))
    assert out["ok"] and out["state"] == "DONE"
    marks = enforcement.load_marks(conn, aid, "ABUSE")
    assert marks["freeze_applied"] is True
    assert marks["disabled"] == set(lifecycle.SUSPENDED_PERMISSIONS)
    holds = conn.execute(
        "SELECT * FROM account_freeze_holds WHERE account_id=?",
        (aid,)).fetchall()
    assert [h["source"] for h in holds] == ["ABUSE"]


def test_enforce_resolve_rejects_missing_or_false_evidence(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "plan3")
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-3", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    client = stack["client"]
    original = client.set_credentials_expiry_map

    def boom(principal_id, mapping):
        raise StalwartUnavailable("down")

    client.set_credentials_expiry_map = boom
    try:
        assert abuse.apply_account_state(conn, client, aid, NOW) == "UNKNOWN"
    finally:
        client.set_credentials_expiry_map = original
    op = _enforce_ops(conn, aid)[-1]
    # 无终止记录 → 拒绝裁决（不消费、不收敛）
    out = _resolve(conn, client, op, "APPLIED", "missing-record", NOW)
    assert not out["ok"]
    assert out["blocked_reason"] == "TERMINATION_RECORD_NOT_FOUND"
    # 有终止记录但远端未达目标（冻结未补）→ 双重验证拒绝，marks 不动
    record_id = _termination_record(conn, op, NOW)
    out = _resolve(conn, client, op, "APPLIED", record_id,
                   NOW + timedelta(minutes=1))
    assert not out["ok"]
    assert out["blocked_reason"] == "REMOTE_RESULT_MISMATCH"
    marks = enforcement.load_marks(conn, aid, "ABUSE")
    assert marks["freeze_applied"] is False


# ------------------------------------------------------------ M-02

def test_tier_cleared_first_abuse_restriction_survives(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "duo1", age_days=3)
    # TIER 先禁 emailSend 并同步
    sending_tier.record_risk_event(conn, aid, "RELAY_WARNING", NOW)
    assert sending_tier.sync_account_block(
        conn, stack["client"], _row(conn, aid), NOW) == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # ABUSE 同权限案件
    abuse.open_case(conn, aid, "ABUSE_REPORT", "r-9", "HIGH",
                    "SEND_RESTRICTED", NOW)
    abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert _disabled(stack, pid) == {"emailSend"}
    # 先只清 TIER 侧来源（中继警告）：ABUSE 限制必须原样保留
    # （R1 的增量所有权在此误解）
    sending_tier.clear_risk_block(
        conn, aid, actor="ops", reason="TIER_OK", now=NOW,
        source_key="RELAY_WARNING")
    assert _row(conn, aid)["risk_status"] == "BLOCKED"
    assert sending_tier.sync_account_block(
        conn, stack["client"], _row(conn, aid), NOW) in ("APPLIED", "NOOP")
    assert _disabled(stack, pid) == {"emailSend"}
    # 再 LIFT 案件才真正恢复
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert _row(conn, aid)["risk_status"] == "OK"
    abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert _disabled(stack, pid) == set()


@pytest.fixture()
def active(conn):
    """真实开通账户（make_paid_order＋开通任务），供冻结双来源用例。

    自带 emulator（域名图与 stack 同为 nopei.com，使 abuse 的默认
    域名与开通/生命周期调用全链一致）。"""
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    emulator.now = NOW
    client = make_client(emulator)
    fx = make_paid_order(conn, now=NOW)
    assert provisioning.run_job(
        conn, client, fx["job_id"], "r2", NOW, "nopei.com") == "SUCCEEDED"
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?",
        (orders.get_order(conn, fx["order_no"])["account_id"],)
    ).fetchone())
    return {"account": account, "emulator": emulator, "client": client,
            "conn": conn}


def _advance_to_suspended(conn, client, account, emulator):
    expires = conn.execute(
        "SELECT expires_at FROM subscriptions WHERE order_id=?",
        (account["order_id"],)).fetchone()["expires_at"]
    now = parse_iso(expires) + timedelta(days=8)  # 宽限 7 天已过
    emulator.now = now
    counts = lifecycle.run_lifecycle(conn, client, now, "nopei.com")
    assert counts["suspended"] == 1
    return now


def _renew_and_run(conn, client, account, now, emulator):
    order_no = orders.create_order(
        conn, customer_id=account["customer_id"],
        normalized_address=account["normalized_address"],
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=20_000_000_000,
        idempotency_key=f"r2-renew-{now.isoformat()}", now=now,
        order_type="RENEWAL")
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?",
                 (account["id"], order_no))
    assert orders.mark_paid(conn, order_no, now)
    job = lifecycle.enqueue_renewal(conn, order_no, now)
    assert job
    emulator.now = now
    assert lifecycle.run_due_renewals(conn, client, "r2", now, "nopei.com") == 1
    return order_no


def _cred_expiry(client, pid):
    remote = client.get_account(pid)
    return (remote.get("credentials") or {}).get("0", {}).get("expiresAt")


def test_abuse_freeze_then_lifecycle_cycle_keeps_freeze_until_lift(
        active):
    conn = active["conn"]
    client = active["client"]
    emulator = active["emulator"]
    account = active["account"]
    aid, pid = account["id"], account["stalwart_principal_id"]
    # ① ABUSE 先冻结（共享原始值＝无过期）
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-x", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    assert abuse.apply_account_state(conn, client, aid, NOW) == "APPLIED"
    assert _cred_expiry(client, pid) is not None
    # ② lifecycle 到期停用：采纳共享原始值，不另立分叉快照
    now = _advance_to_suspended(conn, client, account, emulator)
    assert _row(conn, aid)["status"] == "SUSPENDED"
    # ③ 续租恢复 ACTIVE：外部冻结未解除 → 主凭据不许被 lifecycle 解冻
    _renew_and_run(conn, client, account, now + timedelta(hours=1),
                   emulator)
    assert _row(conn, aid)["status"] == "ACTIVE"
    assert _cred_expiry(client, pid) is not None
    # ④ LIFT 后才恢复原始（无过期）
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="误报", now=now + timedelta(hours=2))
    assert abuse.apply_account_state(
        conn, client, aid, now + timedelta(hours=2)) == "APPLIED"
    assert _cred_expiry(client, pid) is None


def test_lifecycle_freeze_then_abuse_lift_keeps_lifecycle_freeze(
        active):
    conn = active["conn"]
    client = active["client"]
    emulator = active["emulator"]
    account = active["account"]
    aid, pid = account["id"], account["stalwart_principal_id"]
    # ① lifecycle 先停用冻结
    now = _advance_to_suspended(conn, client, account, emulator)
    assert _cred_expiry(client, pid) is not None
    # ② ABUSE 冻结：采纳 lifecycle 的原始快照（不覆盖）
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-y", "CRITICAL",
                    "SECURITY_LOCKED", now)
    assert abuse.apply_account_state(conn, client, aid, now) == "APPLIED"
    # ③ LIFT ABUSE：lifecycle 仍停用 → 凭据必须仍冻结
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=now + timedelta(hours=1))
    assert abuse.apply_account_state(
        conn, client, aid, now + timedelta(hours=1)) == "APPLIED"
    assert _cred_expiry(client, pid) is not None
    # ④ 续租恢复 ACTIVE 后 lifecycle 才解冻（原始＝无过期）
    _renew_and_run(conn, client, account, now + timedelta(hours=2),
                   emulator)
    assert _row(conn, aid)["status"] == "ACTIVE"
    assert _cred_expiry(client, pid) is None


# ------------------------------------------------------------ M-04

def test_uphold_case_keeps_effective_scope(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "uphold1", age_days=3)
    case_id = abuse.open_case(conn, aid, "BOUNCE_COMPLAINT", "rep-1",
                              "MEDIUM", "SEND_RESTRICTED", NOW)
    abuse.decide_case(conn, case_id, "UPHOLD", decided_by="ops",
                      reason="证据成立", now=NOW)
    # R1：案件 DECIDED 后 effective_scope 只读 OPEN → UPHOLD 被收敛
    assert abuse.effective_scope(conn, aid) == "SEND_RESTRICTED"
    out = abuse.apply_account_state(conn, stack["client"], aid, NOW)
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    assert _row(conn, aid)["abuse_status"] == "SEND_RESTRICTED"


def test_risk_sources_are_independent_per_source(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "src1", age_days=3)
    sending_tier.record_risk_event(conn, aid, "RELAY_WARNING", NOW)
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r-11", "HIGH",
                              "SEND_RESTRICTED", NOW)
    # 开案与风险登记同事务落账：来源行与案件同时可见
    sources = sending_tier.active_risk_sources(conn, aid)
    assert set(sources) == {"RELAY_WARNING", f"ABUSE_CASE:{case_id}"}
    assert _row(conn, aid)["risk_status"] == "BLOCKED"
    # LIFT 只清本案来源：中继警告来源仍在 → 仍 BLOCKED
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert _row(conn, aid)["risk_status"] == "BLOCKED"
    assert sending_tier.active_risk_sources(conn, aid) == ["RELAY_WARNING"]
    # 全部来源清完才恢复 OK
    sending_tier.clear_risk_block(conn, aid, actor="ops", reason="OK",
                                  now=NOW, source_key="RELAY_WARNING")
    assert _row(conn, aid)["risk_status"] == "OK"
    assert sending_tier.active_risk_sources(conn, aid) == []


# ------------------------------------------------------------ M-03

def test_recovery_cap_counts_unpaid_orders(conn):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "unpaid@example.com", NOW)
    # 3 张未付款（未过期）订单即触顶 5 的一部分：与 2 个已开通账户并计
    for i in range(2):
        order_no = orders.create_order(
            conn, customer_id=customer, normalized_address=f"uacc{i}",
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key=f"uacc-{i}",
            recovery_identity_id=identity["id"], now=NOW)
        with immediate(conn):
            conn.execute(
                "UPDATE orders SET payment_status='PAID', "
                "fulfillment_status='COMPLETED' WHERE order_no=?",
                (order_no,))
            conn.execute(
                "INSERT INTO mail_accounts (id, normalized_address, "
                "stalwart_principal_id, customer_id, order_id, "
                "recovery_identity_id, quota_bytes, ownership_epoch, "
                "sending_tier, status, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
                (f"acct-uacc-{i}", f"uacc{i}", f"p-uacc-{i}", customer,
                 order_no, identity["id"], utc_iso(NOW), utc_iso(NOW)))
    for i in range(3):
        orders.create_order(
            conn, customer_id=customer, normalized_address=f"uunp{i}",
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key=f"uunp-{i}",
            recovery_identity_id=identity["id"], now=NOW)
    # 2 账户 + 3 未付款 = 5 → 触顶（R1 只数已开通＋已付款待开通 = 2）
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=identity["id"], now=NOW)
    assert not out.allowed and out.reason == "RECOVERY_ACCOUNT_LIMIT"
    # 未付款订单付款窗过期后不再计入
    with immediate(conn):
        conn.execute(
            "UPDATE orders SET payment_deadline=? WHERE "
            "normalized_address LIKE 'uunp%'",
            (utc_iso(NOW - timedelta(minutes=1)),))
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=identity["id"], now=NOW)
    assert out.allowed


def _cap_admission(conn, now):
    from sales_api.committed import admission_inputs, committed_snapshot

    snapshot = committed_snapshot(conn, 0, now)
    inputs = admission_inputs(snapshot, host_ok=True, backup_ok=True,
                              relay_ok=True)
    return FakeDisk(), inputs


def _purchase_setup(db_path, count, *, cap=3):
    """并发购买夹具：主线程先把库存/配置/身份备好，返回每线程参数。"""
    conn = connect(db_path)
    try:
        migrate(conn)
        from sales_api import pricing, reserved

        pricing.seed_pricing(conn)
        reserved.seed_reserved(conn, NOW)
        capacity.seed_plan(conn)
        capacity.seed_capacity_config(conn)
        capacity.set_config(conn, "sales_enabled", "true")
        capacity.set_config(conn, "risk_purchase_per_ip_24h", str(cap))
        fresh_empty_sync(conn, NOW)
        buyers = []
        for i in range(count):
            customer = verification.create_customer(conn, NOW)
            identity = verification.get_or_create_identity(
                conn, customer, f"capbuyer{i}@example.com", NOW)
            token = verification.start_verification(
                conn, identity["id"], NOW)
            assert verification.confirm_verification(conn, token, NOW) \
                == identity["id"]
            buyers.append({
                "name": f"capbuy{i}", "identity_id": identity["id"],
                "session": {"_id": f"sess-cap-{i}",
                            "recovery_identity_id": identity["id"]},
                "key": f"capkey-{i}",
            })
        return buyers
    finally:
        conn.close()


def test_concurrent_purchase_hard_cap(tmp_path):
    """D5 真实并发硬顶：8 线程同 IP 抢 3 个名额（文件库多连接，
    写事务串行化后在同一事务内复核）——恰 3 单落账、5 单被硬顶
    拒绝，不许超卖。"""
    db_path = tmp_path / "conc.db"
    buyers = _purchase_setup(db_path, 8, cap=3)
    results = {}
    lock = threading.Lock()

    def buy(buyer):
        conn = connect(db_path)
        try:
            out = storefront.create_purchase_order(
                conn, buyer["session"], raw_name=buyer["name"],
                term_code="month", password="Str0ng!Passw0rd",
                password_confirm="Str0ng!Passw0rd",
                recovery_identity_id=buyer["identity_id"],
                idempotency_key=buyer["key"], terms_accepted=True,
                admission=_cap_admission(conn, NOW), now=NOW,
                client_ip="203.0.113.99")
            with lock:
                results[buyer["name"]] = ("OK", out["order_no"])
        except storefront.StorefrontError as exc:
            with lock:
                results[buyer["name"]] = ("ERR", exc.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=buy, args=(b,)) for b in buyers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == 8
    oks = [v for v in results.values() if v[0] == "OK"]
    errs = [v for v in results.values() if v[0] == "ERR"]
    assert len(oks) == 3, results
    assert len(errs) == 5
    assert all(code == storefront.ERR_RATE_LIMITED for _, code in errs)
    conn = connect(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE order_type='PURCHASE'"
        ).fetchone()["c"]
        assert count == 3
    finally:
        conn.close()


def test_idempotent_resubmit_bypasses_caps_at_storefront(tmp_path):
    """幂等重提在达上限后仍返回原单（同事务硬顶在幂等返回之后）。"""
    db_path = tmp_path / "idem.db"
    buyers = _purchase_setup(db_path, 2, cap=1)
    conn = connect(db_path)
    try:
        first = buyers[0]
        out = storefront.create_purchase_order(
            conn, first["session"], raw_name=first["name"],
            term_code="month", password="Str0ng!Passw0rd",
            password_confirm="Str0ng!Passw0rd",
            recovery_identity_id=first["identity_id"],
            idempotency_key=first["key"], terms_accepted=True,
            admission=_cap_admission(conn, NOW), now=NOW,
            client_ip="203.0.113.98")
        # 已达上限：异名新单被硬顶拒绝
        second = buyers[1]
        with pytest.raises(storefront.StorefrontError) as excinfo:
            storefront.create_purchase_order(
                conn, second["session"], raw_name=second["name"],
                term_code="month", password="Str0ng!Passw0rd",
                password_confirm="Str0ng!Passw0rd",
                recovery_identity_id=second["identity_id"],
                idempotency_key=second["key"], terms_accepted=True,
                admission=_cap_admission(conn, NOW), now=NOW,
                client_ip="203.0.113.98")
        assert excinfo.value.code == storefront.ERR_RATE_LIMITED
        # 同键重提：返回原单，不被硬顶误伤
        again = storefront.create_purchase_order(
            conn, first["session"], raw_name=first["name"],
            term_code="month", password="Str0ng!Passw0rd",
            password_confirm="Str0ng!Passw0rd",
            recovery_identity_id=first["identity_id"],
            idempotency_key=first["key"], terms_accepted=True,
            admission=_cap_admission(conn, NOW), now=NOW,
            client_ip="203.0.113.98")
        assert again["order_no"] == out["order_no"]
    finally:
        conn.close()


# ------------------------------------------------------------ M-05

def _authority(tmp_path):
    return tmp_path / "authority.db"


def test_authority_record_catches_pre_deletion_backup(conn, tmp_path):
    """T1 备份（删除前）→ T2 删除登记权威 → T3 恢复 T1：副本自身
    没有墓碑，R1 必漏检；权威对账必须拦下并可过滤中和。"""
    from sales_api import verification

    customer = verification.create_customer(conn, NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address="victim",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="victim-1", now=NOW)
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, quota_bytes, "
            "ownership_epoch, sending_tier, status, created_at, "
            "updated_at) VALUES ('acct-victim', 'victim', 'p-victim', "
            "?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
            (customer, order_no, utc_iso(NOW), utc_iso(NOW)))
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    snap = tmp_path / "t1.db"
    backup.create_snapshot(db_path, snap)
    authority = _authority(tmp_path)
    # R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED：追加前必须显式初始化
    # （部署动作），record 不再顺带建账本。
    backup.initialize_authority(authority)
    assert backup.record_authoritative_deletion(
        authority, account_id="acct-victim",
        normalized_address="victim", principal_id="p-victim",
        ownership_epoch=1, deleted_at=utc_iso(NOW), actor="ops",
        deletion_case_id="case-1")
    # 重复登记幂等
    assert not backup.record_authoritative_deletion(
        authority, account_id="acct-victim",
        normalized_address="victim", principal_id="p-victim",
        ownership_epoch=1, deleted_at=utc_iso(NOW), actor="ops")
    restored = backup.connect(str(snap))
    try:
        result = backup.verify_restore(restored, authority_path=authority)
        assert not result["ok"]
        kinds = {v["kind"] for v in result["resurrections"]}
        assert "AUTHORITY_DELETED_ACCOUNT_ACTIVE" in kinds
        handled = backup.apply_restore_filter(restored, authority, NOW)
        assert [h["account_id"] for h in handled] == ["acct-victim"]
        row = restored.execute(
            "SELECT status FROM mail_accounts WHERE id='acct-victim'"
        ).fetchone()
        assert row["status"] == "DELETED"
        tomb = restored.execute(
            "SELECT * FROM tombstones WHERE former_account_id="
            "'acct-victim'").fetchone()
        assert tomb is not None and tomb["reuse_allowed"] == 0
        result = backup.verify_restore(restored, authority_path=authority)
        # R4 / M05_UNPROVEN_PURGE_GATE 口径改写（原断言 ok=True）：
        # 复活已中和（resurrections 空），但过滤墓碑的远端清除未
        # 证明（purged_at/purge_verified_at 为 NULL）——未证明清
        # 除是上线硬门，ok 必须为 False 并逐条列出，待 SALES-08
        # 演练取证后才可能放行。
        assert result["resurrections"] == []
        assert not result["ok"], result
        assert [p["account_id"] for p in result["unproven_purges"]] == \
            ["acct-victim"]
    finally:
        restored.close()


def test_verify_restore_missing_authority_fails_closed(conn, tmp_path):
    result = backup.verify_restore(
        conn, authority_path=tmp_path / "does-not-exist.db")
    assert not result["ok"]
    assert result["authority_error"]
    # R3 / M-05-R1：权威核验无条件必查——不传路径不再跳过（R2
    # 的「未要求权威时保持 R1 行为」后门已封闭）：默认路径（库
    # 同目录 deletion-authority.db）不存在 → fail-closed；部署
    # 初始化过的合法空账本才放行。
    result = backup.verify_restore(conn)
    assert not result["ok"]
    assert result["authority_error"]
    backup.initialize_authority(tmp_path / "deletion-authority.db")
    result = backup.verify_restore(conn)
    assert result["ok"], result
    assert result["authority_records"] == 0


def test_deletion_completion_registers_authority(active, tmp_path,
                                                 monkeypatch):
    authority = _authority(tmp_path)
    # R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED：账本由部署显式初始化，
    # 删除漏斗只追加——未初始化时删除确认 fail-closed（专项见
    # test_sales07_r4）。
    backup.initialize_authority(authority)
    monkeypatch.setenv(backup.AUTHORITY_ENV, str(authority))
    conn = active["conn"]
    client = active["client"]
    emulator = active["emulator"]
    account = active["account"]
    expires = conn.execute(
        "SELECT expires_at FROM subscriptions WHERE order_id=?",
        (account["order_id"],)).fetchone()["expires_at"]
    now = parse_iso(expires) + timedelta(days=31)
    emulator.now = now
    counts = lifecycle.run_lifecycle(conn, client, now, "nopei.com")
    assert counts["deletion_pending"] == 1
    case, = lifecycle.list_deletion_cases(conn, "PENDING")
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    out = lifecycle.execute_deletion(conn, client, case["id"], now)
    assert out["ok"]
    records = backup.load_authoritative_deletions(authority)
    assert len(records) == 1
    assert records[0]["account_id"] == account["id"]
    assert records[0]["ownership_epoch"] == account["ownership_epoch"]


# ------------------------------------------------------------ M-06

def _quota_account(conn):
    customer = verification.create_customer(conn, NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address="quota-r2",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="quota-r2", now=NOW)
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, quota_bytes, "
            "ownership_epoch, sending_tier, status, created_at, "
            "updated_at) VALUES ('acct-quota', 'quota-r2', 'p-quota', "
            "?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
            (customer, order_no, utc_iso(NOW), utc_iso(NOW)))
        conn.execute(
            "INSERT INTO subscriptions (id, order_id, account_id, "
            "plan_code, plan_version, starts_at, expires_at, "
            "quota_bytes, status, lifecycle_status, created_at) "
            "VALUES ('sub-quota', ?, 'acct-quota', 'mail20', 1, ?, ?, "
            "1000, 'ACTIVE', 'ACTIVE', ?)",
            (order_no, utc_iso(NOW), utc_iso(NOW + timedelta(days=30)),
             utc_iso(NOW)))
    return "acct-quota", order_no


def test_quota_grant_ledger_and_remote_apply(stack):
    conn = stack["conn"]
    aid, _ = _quota_account(conn)
    pid = "p-quota"
    stack["emulator"].add_account("quota-r2", "b")
    # 无 client：只登记 PENDING_REMOTE，账户/订阅已同步但不冒称完成
    # （R3 / M-06-R1：正提额登记须带容量准入输入过硬门）
    out = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="补偿", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())
    assert out["status"] == "PENDING_REMOTE"
    assert _row(conn, aid)["quota_bytes"] == 1500
    sub = conn.execute(
        "SELECT quota_bytes FROM subscriptions WHERE id='sub-quota'"
    ).fetchone()
    assert sub["quota_bytes"] == 1500
    # 远端应用：写入＋读回核验后才 APPLIED（R3 / M-06-R1：apply
    # 含主体身份验证，远端主体地址须与账户一致——用上方已建的
    # 同名主体 quota-r2，不再另建异名主体）
    emulator_pid = stack["emulator"].add_account("quota-r2", "b")
    with immediate(conn):
        conn.execute(
            "UPDATE mail_accounts SET stalwart_principal_id=? "
            "WHERE id=?", (emulator_pid, aid))
    out = ops_admin.apply_quota_grant(
        conn, stack["client"], out["grant_id"], NOW)
    assert out["status"] == "APPLIED"
    remote = stack["client"].get_account(emulator_pid)
    assert stack["client"].disk_quota_of(remote) == 1500
    # 带 client 登记即应用
    out = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="再补", now=NOW,
        client=stack["client"], disk=FakeDisk(), inputs=make_inputs())
    assert out["status"] == "APPLIED"
    remote = stack["client"].get_account(emulator_pid)
    assert stack["client"].disk_quota_of(remote) == 2000


def _manual_review_refund(conn, order_no, amount, category="SERVICE_FAULT"):
    with immediate(conn):
        return payments._create_refund_row(
            conn, order=orders.get_order(conn, order_no),
            kind="ENTITLEMENT", reason_category=category,
            amount_minor=amount, requested_by="ops", now=NOW,
            status="MANUAL_REVIEW", decision_reason="待人工登记")


def test_manual_refund_binding_and_voucher_reuse(conn):
    _order, order_no = None, make_unpaid_order(conn, address="bind1")
    from payment_fixtures import KEY, PID, signed_notify
    from sales_api.payments import PaymentConfig, handle_notify

    body, outcome = handle_notify(
        conn, PaymentConfig(pid=PID, key=KEY),
        signed_notify(order_no, trade_no="20261202bind1", money="9.90"),
        NOW)
    assert body == "success"
    refund_id = _manual_review_refund(conn, order_no, 990)
    # 金额不一致 → 拒绝绑定
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order_no, actor="ops", external_ref="v-1",
            amount_minor=500, reason_category="SERVICE_FAULT", now=NOW,
            refund_id=refund_id)
    # 类别不一致 → 拒绝绑定
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order_no, actor="ops", external_ref="v-1",
            amount_minor=990, reason_category="PAYMENT_ERROR", now=NOW,
            refund_id=refund_id)
    # 正确绑定 → 收敛成功
    out = ops_admin.register_manual_refund(
        conn, order_no, actor="ops", external_ref="v-1",
        amount_minor=990, reason_category="SERVICE_FAULT", now=NOW,
        refund_id=refund_id)
    assert out["id"] == refund_id
    assert out["refund_status"] == "SUCCEEDED"
    # 同一凭证再登记（另一订单）→ 防重拒绝
    _o2, order2 = None, make_unpaid_order(conn, address="bind2")
    body, outcome = handle_notify(
        conn, PaymentConfig(pid=PID, key=KEY),
        signed_notify(order2, trade_no="20261202bind2", money="9.90"),
        NOW)
    assert body == "success"
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order2, actor="ops", external_ref="v-1",
            amount_minor=990, reason_category="SERVICE_FAULT", now=NOW)


def test_manual_refund_ambiguous_multiple_pending_rejected(conn):
    _o, order_no = None, make_unpaid_order(conn, address="bind3")
    from payment_fixtures import KEY, PID, signed_notify
    from sales_api.payments import PaymentConfig, handle_notify

    body, outcome = handle_notify(
        conn, PaymentConfig(pid=PID, key=KEY),
        signed_notify(order_no, trade_no="20261202bind3", money="9.90"),
        NOW)
    assert body == "success"
    _manual_review_refund(conn, order_no, 400)
    _manual_review_refund(conn, order_no, 590)
    # 两条待裁决单且未指定 refund_id → 拒绝含糊绑定（R1 取最早一条）
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order_no, actor="ops", external_ref="v-9",
            amount_minor=400, reason_category="SERVICE_FAULT", now=NOW)


# ------------------------------------------------------------ M-07

def test_e3_enqueued_on_provisioning_terminal_failure(conn):
    # 地址已被他人账户占用 → 开通进 MANUAL_REVIEW 终态（正式入口）
    emulator = JmapEmulator()
    emulator.add_account(
        "e3fail", secret="<redacted>", description="someone else")
    client = make_client(emulator)
    fx = make_paid_order(conn, address="e3fail", now=NOW)
    out = provisioning.run_job(conn, client, fx["job_id"], "r2", NOW, DOMAIN)
    assert out == "MANUAL_REVIEW"
    events = _outbox(conn, telegram_notify.EVENT_MANUAL_REVIEW)
    mine = [e for e in events if e["order_no"] == fx["order_no"]]
    assert len(mine) == 1
    assert "ADDRESS_OWNED_BY_OTHER" in (mine[0]["reason"] or "")


def test_e4_per_refund_identity_and_final_not_swallowed(conn):
    _o, order_no = None, make_unpaid_order(conn, address="e4multi")
    from payment_fixtures import KEY, PID, signed_notify
    from sales_api.payments import PaymentConfig, handle_notify

    body, outcome = handle_notify(
        conn, PaymentConfig(pid=PID, key=KEY),
        signed_notify(order_no, trade_no="20261202e4multi",
                      money="9.90"), NOW)
    assert body == "success"
    # 两笔部分退款（400＋590＝990 全额）：逐笔各一条 E4
    r1 = _manual_review_refund(conn, order_no, 400)
    ops_admin.register_manual_refund(
        conn, order_no, actor="ops", external_ref="e4-v1",
        amount_minor=400, reason_category="SERVICE_FAULT", now=NOW,
        refund_id=r1)
    events = _outbox(conn, telegram_notify.EVENT_REFUNDED)
    mine = [e for e in events if e["order_no"] == order_no]
    assert len(mine) == 1
    assert mine[0]["amount_minor"] == 400 and mine[0]["partial"] is True
    assert mine[0]["event_ref"] == r1
    r2 = _manual_review_refund(conn, order_no, 590)
    ops_admin.register_manual_refund(
        conn, order_no, actor="ops", external_ref="e4-v2",
        amount_minor=590, reason_category="SERVICE_FAULT", now=NOW,
        refund_id=r2)
    mine = [e for e in _outbox(conn, telegram_notify.EVENT_REFUNDED)
            if e["order_no"] == order_no]
    assert len(mine) == 2
    final = [e for e in mine if e["event_ref"] == r2]
    assert len(final) == 1
    assert final[0]["amount_minor"] == 590
    assert final[0]["partial"] is False  # 最终笔不许被首笔通知吞掉
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "REFUNDED"


def test_e3_enqueued_on_renewal_manual_review(active):
    conn = active["conn"]
    client = active["client"]
    emulator = active["emulator"]
    account = active["account"]
    # R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED：删除确认要求权威账本
    # 已由部署显式初始化（追加不再顺带建账）——本测试的删除前置
    # 按部署口径先初始化默认账本。
    _db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    backup.initialize_authority(
        Path(_db_path).parent / "deletion-authority.db")
    # 先把账户真实删除（删除案件批准＋执行）
    expires = conn.execute(
        "SELECT expires_at FROM subscriptions WHERE order_id=?",
        (account["order_id"],)).fetchone()["expires_at"]
    now = parse_iso(expires) + timedelta(days=31)
    emulator.now = now
    assert lifecycle.run_lifecycle(conn, client, now, "nopei.com")[
        "deletion_pending"] == 1
    case, = lifecycle.list_deletion_cases(conn, "PENDING")
    assert lifecycle.approve_deletion(conn, case["id"], "admin", now)
    assert lifecycle.execute_deletion(conn, client, case["id"], now)["ok"]
    # 已删账户的续租任务 → MANUAL_REVIEW 终态，E3 必须入队
    order_no = orders.create_order(
        conn, customer_id=account["customer_id"],
        normalized_address=account["normalized_address"],
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=20_000_000_000,
        idempotency_key="r2-renew-deleted", now=now, order_type="RENEWAL")
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?",
                 (account["id"], order_no))
    assert orders.mark_paid(conn, order_no, now)
    assert lifecycle.enqueue_renewal(conn, order_no, now)
    lifecycle.run_due_renewals(conn, client, "r2", now, "nopei.com")
    job = conn.execute(
        "SELECT job_status FROM renewal_jobs WHERE order_id=?",
        (order_no,)).fetchone()
    assert job["job_status"] == "MANUAL_REVIEW"
    mine = [e for e in _outbox(conn, telegram_notify.EVENT_MANUAL_REVIEW)
            if e["order_no"] == order_no]
    assert len(mine) == 1


# ------------------------------------------------- M-03 app 层幂等

@pytest.fixture()
def appstack(tmp_path):
    """店面 app 夹具（与 test_sales07_app 同构，风控阈值可调）。"""
    from fastapi.testclient import TestClient

    from sales_api import inventory as _inv
    from sales_api.app import create_app
    from sales_api.committed import admission_inputs, committed_snapshot
    from sales_api.payments import PaymentConfig
    from sales_api.seed_data import seed_all

    class _Empty:
        def list_occupied(self):
            return []

        def source_version(self):
            return "v-test"

    class _Disk:
        def total_bytes(self):
            return 200_000_000_000

        def used_bytes(self):
            return 10_000_000_000

    def _provider(conn, now):
        snapshot = committed_snapshot(conn, 0, now)
        inputs = admission_inputs(snapshot, host_ok=True, backup_ok=True,
                                  relay_ok=True)
        return _Disk(), inputs

    db_path = tmp_path / "app.db"
    from datetime import datetime as _dt, timezone as _tz

    seed_all(db_path, _dt.now(_tz.utc))
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        # 建单频率压到 1 次/10 分钟：首单即耗尽频率额度
        capacity.set_config(conn, "risk_create_order_per_10min", "1")
        _inv.sync_inventory(conn, _Empty(), _dt.now(_tz.utc))
    finally:
        conn.close()
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    app = create_app(
        db_path, PaymentConfig(pid="2001", key="test-key",
                               api_base="https://pay.invalid/"),
        mock_gateway=True, admission_provider=_provider,
        password_changer=make_client(emulator).set_password_hash,
        cookie_secure=False)
    from fastapi.testclient import TestClient as _TC

    return {"client": _TC(app), "app": app, "db_path": db_path}


def _app_buy(stack, name, email, key, client=None):
    from fastapi.testclient import TestClient as _TC

    client = client or _TC(stack["app"])
    resp = client.post("/api/v1/sales/recovery-verifications",
                       json={"email": email})
    assert resp.status_code == 200, resp.text
    identity_id = resp.json()["identity_id"]
    session = client.get("/api/v1/sales/session").json()
    if not session.get("recovery_verified"):
        conn = connect(stack["db_path"])
        try:
            row = conn.execute(
                "SELECT payload_json FROM notification_outbox WHERE "
                "kind='RECOVERY_VERIFY' AND status='PENDING' ORDER BY "
                "created_at DESC LIMIT 1").fetchone()
            token = json.loads(row["payload_json"])["token"]
        finally:
            conn.close()
        resp = client.post("/api/v1/sales/recovery-verifications/confirm",
                           json={"token": token})
        assert resp.status_code == 200, resp.text
    resp = client.post(
        "/api/v1/sales/orders",
        json={"name": name, "term_code": "month",
              "password": "Str0ng!Passw0rd",
              "password_confirm": "Str0ng!Passw0rd",
              "recovery_identity_id": identity_id,
              "idempotency_key": key, "terms_accepted": True})
    return client, resp


def test_app_idempotent_resubmit_skips_frequency_admission(appstack):
    client1, first = _app_buy(appstack, "idemfirst", "idem1@example.com",
                              "key-1")
    assert first.status_code == 200, first.text
    order_no = first.json()["order_no"]
    # 频率额度已耗尽：异名新单被 429（频率门在工作）
    _c2, other = _app_buy(appstack, "idemother", "idem2@example.com",
                          "key-2")
    assert other.status_code == 429, other.text
    # 同一会话同键重提：不耗频率、不被频率门误伤，返回原单（M-03）
    _c1, again = _app_buy(appstack, "idemfirst", "idem1@example.com",
                          "key-1", client=client1)
    assert again.status_code == 200, again.text
    assert again.json()["order_no"] == order_no
