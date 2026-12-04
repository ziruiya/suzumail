"""SALES-07 R3 返工（R2 裁决六组残余）专项验证。

- M-01：R1 两次连续远端写之间补写前所有权复核（失权中止第二
  写）；R2 plan 已落盘后零远端写的失败按 UNKNOWN 分类（不按
  「未开始写」判 FAILED 释放）。
- M-02：R1 lifecycle 恢复规划并入 TIER/ABUSE 完整需求并集；
  ENFORCE 减自身旧需求时保全管理员独立 hold。
- M-03：R1 锁名/支付尝试的原子硬顶在各自事务内复核（并发同
  会话锁名恰 1、尝试次数硬顶）；R2 恢复邮箱上限在支付确认后
  的权益授予环节复核——超限则钱照常落账、订单转人工、不授予。
- M-04：R1 LIFT 裁决与风险清除同事务（清除失败整体回滚）；
  UPHOLD 案件可改判；clear_risk_block(None) 拒绝无差别清除。
- M-05：R1 权威账本不可绕过（默认路径解析、删除完成默认登记）；
  R2 读取路径不建表——被替换/未初始化文件 fail-closed；R3 恢复
  过滤不填 purged_at（清除未证明）。
- M-06：R1 提额容量硬门在承诺前查＋登记须带门参数；远端执行
  账户级串行化＋过时计划 SUPERSEDED；R2 退款凭证防重原子
  （并发同凭证恰一单成功）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from sales_api import (
    abuse, backup, capacity, enforcement, lifecycle, ops_admin,
    orders, payments, provisioning, remote_ops, risk, sending_tier,
    verification,
)
from sales_api.db import connect, immediate, migrate, parse_iso, utc_iso
from sales_api.stalwart_client import StalwartError

from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client
from payment_fixtures import KEY, PID, make_unpaid_order, signed_notify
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
        idempotency_key=f"r3-{name}", recovery_identity_id=identity["id"],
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


def _acct_dict(conn, account_id):
    return dict(_row(conn, account_id))


def _disabled(stack, pid):
    remote = stack["client"].get_account(pid)
    perms = remote.get("permissions") or {}
    return {k for k, v in (perms.get("disabledPermissions") or {}).items()
            if v}


def _cred_expiry(client, pid):
    remote = client.get_account(pid)
    return (remote.get("credentials") or {}).get("0", {}).get("expiresAt")


def _enforce_ops(conn, account_id):
    return conn.execute(
        "SELECT * FROM account_remote_ops WHERE account_id=? AND "
        "op_kind='ENFORCE' ORDER BY rowid", (account_id,)).fetchall()


# ------------------------------------------------------------ M-01

def test_ownership_rechecked_between_remote_writes(stack):
    """R1：第一次远端写（冻结）落地后执行权被夺，第二写（权限）
    不许发出——apply 抛 LostExecution，远端权限保持原样。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "ownchk")
    abuse.open_case(conn, aid, "TAKEOVER_SUSPECT", "soc-r3", "CRITICAL",
                    "SECURITY_LOCKED", NOW)
    client = stack["client"]
    original = client.set_credentials_expiry_map

    def poison(principal_id, mapping):
        original(principal_id, mapping)
        with immediate(conn):
            conn.execute(
                "UPDATE account_remote_ops SET "
                "lease_expires_at='2000-01-01T00:00:00+00:00' "
                "WHERE account_id=? AND op_kind='ENFORCE'", (aid,))

    client.set_credentials_expiry_map = poison
    try:
        with pytest.raises(remote_ops.LostExecution):
            abuse.apply_account_state(conn, client, aid, NOW)
    finally:
        client.set_credentials_expiry_map = original
    # 第一写已落地（凭据冻结），第二写未发出（权限未变）
    assert _cred_expiry(client, pid) is not None
    assert _disabled(stack, pid) == set()


def test_plan_committed_failure_classified_unknown(stack):
    """R2：plan 已落盘、远端已达目标（零写）时读回失败——按
    UNKNOWN 分类（执行结果未知待对账），不许 FAILED 释放。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "plancom")
    account = _acct_dict(conn, aid)
    out = enforcement.apply_source_restrictions(
        conn, stack["client"], account, enforcement.SOURCE_TIER,
        {"emailSend"}, False, NOW, executor="r3")
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # 抹掉 marks 迫使再次 apply：plan 仍会落盘，但远端已达目标
    with immediate(conn):
        conn.execute(
            "DELETE FROM account_restriction_marks WHERE account_id=? "
            "AND source='TIER'", (aid,))
    client = stack["client"]
    original_get = client.get_account
    calls = {"n": 0}

    def flaky(principal_id):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise StalwartError("readback boom")
        return original_get(principal_id)

    client.get_account = flaky
    try:
        out = enforcement.apply_source_restrictions(
            conn, client, account, enforcement.SOURCE_TIER, {"emailSend"},
            False, NOW, executor="r3")
    finally:
        client.get_account = original_get
    assert out == "UNKNOWN"
    op = _enforce_ops(conn, aid)[-1]
    assert op["state"] == "UNKNOWN"
    detail = json.loads(op["detail_json"])
    assert detail["plan"] is not None
    # marks 不许被冒认为已收敛
    marks = enforcement.load_marks(conn, aid, "TIER")
    assert marks["disabled"] == set()


# ------------------------------------------------------------ M-02

@pytest.fixture()
def active(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    emulator.now = NOW
    client = make_client(emulator)
    fx = make_paid_order(conn, now=NOW)
    assert provisioning.run_job(
        conn, client, fx["job_id"], "r3", NOW, "nopei.com") == "SUCCEEDED"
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
    now = parse_iso(expires) + timedelta(days=8)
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
        idempotency_key=f"r3-renew-{now.isoformat()}", now=now,
        order_type="RENEWAL")
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?",
                 (account["id"], order_no))
    assert orders.mark_paid(conn, order_no, now)
    job = lifecycle.enqueue_renewal(conn, order_no, now)
    assert job
    emulator.now = now
    assert lifecycle.run_due_renewals(conn, client, "r3", now,
                                      "nopei.com") == 1
    return order_no


def test_lifecycle_restore_preserves_abuse_demand(active):
    """R1 反例：账户 SUSPENDED 期间 ABUSE 独立要求 emailSend；
    lifecycle 续租恢复 ACTIVE 时规划必须并入 ABUSE 需求——
    emailSend 保持禁用，其余生命周期权限恢复。"""
    conn = active["conn"]
    client = active["client"]
    emulator = active["emulator"]
    account = active["account"]
    aid, pid = account["id"], account["stalwart_principal_id"]
    now = _advance_to_suspended(conn, client, account, emulator)
    assert _disabled(active, pid) == set(lifecycle.SUSPENDED_PERMISSIONS)
    # ABUSE 在停用期间独立登记 emailSend 需求（远端已是全集，
    # marks 收敛登记）
    abuse.open_case(conn, aid, "ABUSE_REPORT", "r3-m02", "HIGH",
                    "SEND_RESTRICTED", now)
    assert abuse.apply_account_state(conn, client, aid, now) == "APPLIED"
    # 续租恢复：lifecycle 只许撤自己的需求，ABUSE 的 emailSend 留
    _renew_and_run(conn, client, account, now + timedelta(hours=1),
                   emulator)
    assert _row(conn, aid)["status"] == "ACTIVE"
    assert _disabled(active, pid) == {"emailSend"}
    # LIFT 后才真正恢复
    case_id = abuse.list_cases(conn, account_id=aid)[0]["case_id"]
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=now + timedelta(hours=2))
    assert abuse.apply_account_state(
        conn, client, aid, now + timedelta(hours=2)) == "APPLIED"
    assert _disabled(active, pid) == set()


def test_enforce_lift_preserves_admin_hold(stack):
    """R1：ENFORCE 撤销自身来源需求时，管理员独立 hold 的同一
    权限不许被顺带撤销；无 hold 的对照账户则正常恢复。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "holdr3")
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r3-hold",
                              "HIGH", "SEND_RESTRICTED", NOW)
    assert abuse.apply_account_state(conn, stack["client"], aid, NOW) \
        == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    assert lifecycle.add_admin_restriction_hold(
        conn, aid, "emailSend", actor="ops", now=NOW) is True
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert abuse.apply_account_state(conn, stack["client"], aid, NOW) \
        in ("APPLIED", "NOOP")
    assert _disabled(stack, pid) == {"emailSend"}
    # 对照：无 hold 的账户 LIFT 后恢复
    aid2, pid2 = _account(stack, "holdctl")
    case2 = abuse.open_case(conn, aid2, "ABUSE_REPORT", "r3-hold2",
                            "HIGH", "SEND_RESTRICTED", NOW)
    assert abuse.apply_account_state(conn, stack["client"], aid2, NOW) \
        == "APPLIED"
    abuse.decide_case(conn, case2, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert abuse.apply_account_state(conn, stack["client"], aid2, NOW) \
        in ("APPLIED", "NOOP")
    assert _disabled(stack, pid2) == set()


# ------------------------------------------------------------ M-03

def test_claim_session_cap_checked_inside_transaction(conn):
    """R1：同会话锁名上限在锁名事务内复核——第 2 个不同名锁名
    被硬顶拒绝（旧路径只在准入计数、锁名本身不查）。"""
    from sales_api import claims

    fresh_empty_sync(conn, NOW)
    first = claims.create_claim(conn, "r3name1", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-r3")
    assert first.ok, first
    second = claims.create_claim(conn, "r3name2", NOW,
                                 phase="PRE_CHECKOUT", checkout_session_id="sess-r3")
    assert not second.ok
    assert second.reason == "SESSION_CLAIM_LIMIT"
    other = claims.create_claim(conn, "r3name2", NOW,
                                phase="PRE_CHECKOUT", checkout_session_id="sess-other")
    assert other.ok, other


def test_claim_session_cap_under_concurrency(tmp_path):
    """R1 并发：两连接同会话同刻锁不同名——恰一个成功。"""
    from sales_api import claims, pricing, reserved

    db_path = tmp_path / "claimcap.db"
    conn = connect(db_path)
    try:
        migrate(conn)
        pricing.seed_pricing(conn)
        reserved.seed_reserved(conn, NOW)
        capacity.seed_plan(conn)
        capacity.seed_capacity_config(conn)
        fresh_empty_sync(conn, NOW)
    finally:
        conn.close()
    results = {}
    lock = threading.Lock()

    def grab(name):
        c = connect(db_path)
        try:
            out = claims.create_claim(c, name, NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-cc")
            with lock:
                results[name] = (out.ok, out.reason)
        finally:
            c.close()

    threads = [threading.Thread(target=grab, args=(n,))
               for n in ("r3conc1", "r3conc2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    oks = [v for v in results.values() if v[0]]
    assert len(oks) == 1, results
    assert {v[1] for v in results.values() if not v[0]} == \
        {"SESSION_CLAIM_LIMIT"}


def test_payment_attempt_caps_checked_inside_transaction(conn):
    """R1：重发路由占用点（start_payment_attempt）在与建尝试同
    一事务内复核频率/总数硬顶——事务外 admit 先行门之后再加一
    道同事务硬门，并发重发不可穿透。"""
    from sales_api import storefront
    from sales_api.payments import CilipayClient, PaymentConfig
    from payment_fixtures import FakeGateway, force_attempt_status

    order_no = make_unpaid_order(conn, "attempt1")
    ip = "203.0.113.7"
    gateway_client = CilipayClient(
        PaymentConfig(pid=PID, key=KEY), transport=FakeGateway())
    first = storefront.start_payment_attempt(
        conn, None, order_no, "alipay", ip, gateway_client, NOW)
    assert first["attempt_id"]
    # 1 分钟内第 2 次重发：频率硬顶（同事务复核）
    with pytest.raises(storefront.StorefrontError) as exc:
        storefront.start_payment_attempt(
            conn, None, order_no, "alipay", ip, gateway_client, NOW)
    assert exc.value.code == storefront.ERR_RATE_LIMITED
    # 逐分钟放行至总顶 5：每次先把上一笔标 FAILED
    t = NOW
    current = first["attempt_id"]
    for _ in range(4):
        force_attempt_status(conn, current, "FAILED")
        t = t + timedelta(seconds=61)
        out = storefront.start_payment_attempt(
            conn, None, order_no, "alipay", ip, gateway_client, t)
        current = out["attempt_id"]
    force_attempt_status(conn, current, "FAILED")
    t = t + timedelta(seconds=61)
    with pytest.raises(storefront.StorefrontError) as exc:
        storefront.start_payment_attempt(
            conn, None, order_no, "alipay", ip, gateway_client, t)
    assert exc.value.code == storefront.ERR_RATE_LIMITED

def _pay_via_notify(conn, order_no):
    from sales_api.payments import PaymentConfig, handle_notify

    config = PaymentConfig(pid=PID, key=KEY)
    _reply, outcome = handle_notify(
        conn, config,
        signed_notify(order_no, trade_no=f"T-{order_no[-6:]}",
                      money="9.90"),
        NOW)
    return outcome


def _manual_review_events(conn, order_no):
    rows = conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='OPS_TELEGRAM' "
        "ORDER BY rowid").fetchall()
    return [json.loads(r["payload_json"]) for r in rows
            if json.loads(r["payload_json"]).get("event")
            == "MANUAL_REVIEW"
            and json.loads(r["payload_json"]).get("order_no")
            == order_no]


def _grant_setup(conn):
    """账户 A 已付款占位（同恢复身份），订单 C 同身份待付款。"""
    order_a = make_unpaid_order(conn, "granta")
    identity_a = orders.get_order(conn, order_a)["recovery_identity_id"]
    out = _pay_via_notify(conn, order_a)
    assert out.disposition == "APPLIED", out
    order_c = make_unpaid_order(conn, "grantc")
    with immediate(conn):
        conn.execute(
            "UPDATE orders SET recovery_identity_id=?, "
            "payment_status='UNKNOWN' WHERE order_no=?",
            (identity_a, order_c))
    return order_a, order_c


def test_recovery_cap_rechecked_at_grant(conn):
    """R2：授予环节复核恢复邮箱上限——超限时钱照常落账
    （PAID），订单转人工复核＋运营通知，不入队开户。"""
    _order_a, order_c = _grant_setup(conn)
    capacity.set_config(conn, "risk_recovery_max_accounts", "1")
    out = _pay_via_notify(conn, order_c)
    assert out.disposition == "APPLIED", out
    row = orders.get_order(conn, order_c)
    assert row["payment_status"] == "PAID"
    assert row["fulfillment_status"] == "MANUAL_REVIEW"
    assert provisioning.get_job_by_order(conn, order_c) is None
    assert _manual_review_events(conn, order_c)


def test_recovery_cap_within_limit_grants_normally(conn):
    """R2 对照：未超限时正常入队开户，不进人工。"""
    _order_a, order_c = _grant_setup(conn)
    capacity.set_config(conn, "risk_recovery_max_accounts", "5")
    out = _pay_via_notify(conn, order_c)
    assert out.disposition == "APPLIED", out
    row = orders.get_order(conn, order_c)
    assert row["fulfillment_status"] != "MANUAL_REVIEW"
    assert provisioning.get_job_by_order(conn, order_c) is not None


# ------------------------------------------------------------ M-04

def test_lift_and_risk_clear_share_one_transaction(stack, monkeypatch):
    """R1：LIFT 裁决与风险来源清除同事务——清除失败时裁决一并
    回滚，案件保持 OPEN（旧路径先提交裁决再清，留半成品）。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "atomic1", age_days=3)
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r3-atomic",
                              "HIGH", "SEND_RESTRICTED", NOW)

    def boom(*args, **kwargs):
        raise RuntimeError("clear failed")

    monkeypatch.setattr(sending_tier, "clear_risk_block", boom)
    with pytest.raises(RuntimeError):
        abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                          reason="结案", now=NOW)
    case = conn.execute(
        "SELECT * FROM abuse_cases WHERE case_id=?", (case_id,)).fetchone()
    assert case["case_status"] == "OPEN"


def test_uphold_case_can_be_redecided(stack):
    """R1：UPHOLD 不是终局——可改判 LIFT 并真正解除；对已 LIFT
    的案件再裁决拒绝。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "redecide", age_days=3)
    case_id = abuse.open_case(conn, aid, "BOUNCE_COMPLAINT", "r3-up",
                              "MEDIUM", "SEND_RESTRICTED", NOW)
    abuse.decide_case(conn, case_id, "UPHOLD", decided_by="ops",
                      reason="证据成立", now=NOW)
    assert abuse.effective_scope(conn, aid) == "SEND_RESTRICTED"
    # 已 UPHOLD 再 UPHOLD 拒绝
    with pytest.raises(ValueError):
        abuse.decide_case(conn, case_id, "UPHOLD", decided_by="ops",
                          reason="重复", now=NOW)
    # 改判 LIFT：生效范围与风险来源一并解除
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="复核后误报",
                      now=NOW + timedelta(minutes=5))
    assert abuse.effective_scope(conn, aid) in (None, "NONE")
    assert _row(conn, aid)["risk_status"] == "OK"
    assert abuse.apply_account_state(
        conn, stack["client"], aid, NOW + timedelta(minutes=6)) \
        in ("APPLIED", "NOOP")
    assert _disabled(stack, pid) == set()
    # 已 LIFT 的案件不许再裁决
    with pytest.raises(ValueError):
        abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                          reason="重复", now=NOW + timedelta(minutes=7))


def test_clear_risk_block_none_preserves_abuse_case_source(stack):
    """R1：clear_risk_block(source_key=None) 不许无差别清全部
    来源——仍有效的 ABUSE 案件来源必须保全（只清非案件来源，
    案件来源只能经 LIFT 裁决清除）。"""
    conn = stack["conn"]
    aid, pid = _account(stack, "srckey", age_days=3)
    sending_tier.record_risk_event(conn, aid, "RELAY_WARNING", NOW)
    case_id = abuse.open_case(conn, aid, "ABUSE_REPORT", "r3-src",
                              "HIGH", "SEND_RESTRICTED", NOW)
    assert _row(conn, aid)["risk_status"] == "BLOCKED"
    sending_tier.clear_risk_block(conn, aid, actor="ops", reason="x",
                                  now=NOW)
    # 非案件来源已清，案件来源保全 → 仍 BLOCKED
    assert sending_tier.active_risk_sources(conn, aid) == \
        [f"ABUSE_CASE:{case_id}"]
    assert _row(conn, aid)["risk_status"] == "BLOCKED"
    # 经 LIFT 才清案件来源
    abuse.decide_case(conn, case_id, "LIFT", decided_by="ops",
                      reason="结案", now=NOW)
    assert _row(conn, aid)["risk_status"] == "OK"


# ------------------------------------------------------------ M-05

def test_verify_restore_replaced_authority_file_fails_closed(
        conn, tmp_path):
    """R2：权威账本文件被替换（无权威表的 SQLite 文件）时读取
    必须报错、恢复校验 fail-closed——不许靠建表把空文件冒充
    合法空账本。"""
    replaced = tmp_path / "replaced.db"
    raw = sqlite3.connect(replaced)
    raw.execute("CREATE TABLE something_else (x INTEGER)")
    raw.commit()
    raw.close()
    with pytest.raises(ValueError):
        backup.load_authoritative_deletions(replaced)
    report = backup.verify_restore(conn, authority_path=replaced)
    assert not report["ok"]
    assert report["authority_error"]
    # 合法初始化的空账本：可读且校验不因权威失败
    good = tmp_path / "authority.db"
    backup.initialize_authority(good)
    assert backup.load_authoritative_deletions(good) == []
    report = backup.verify_restore(conn, authority_path=good)
    assert report["authority_error"] is None
    assert report["ok"]


def test_restore_filter_does_not_claim_purge(conn, tmp_path):
    """R3：恢复过滤中和旧主体时不许填 purged_at——远端清除未
    证明（验证/演练归 SALES-08）。"""
    authority = tmp_path / "authority.db"
    backup.initialize_authority(authority)
    victim = "acct-purged"
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at, "
            "tier_entered_at, account_kind) VALUES (?, 'purge1', "
            "'pid-purge', 'cust', 'ord', 'ident', 1000, 3, 'L1', "
            "'ACTIVE', ?, ?, ?, 'COMMERCIAL')",
            (victim, utc_iso(NOW), utc_iso(NOW), utc_iso(NOW)))
    backup.record_authoritative_deletion(
        authority, account_id=victim, normalized_address="purge1",
        principal_id="pid-purge", ownership_epoch=3,
        deleted_at=utc_iso(NOW), deletion_case_id="case-x",
        actor="ops")
    handled = backup.apply_restore_filter(conn, authority, NOW)
    assert len(handled) == 1
    assert handled[0]["purge_proven"] is False
    tomb = conn.execute(
        "SELECT * FROM tombstones WHERE former_account_id=?",
        (victim,)).fetchone()
    assert tomb is not None
    assert tomb["purged_at"] is None
    assert tomb["purge_verified_at"] is None


def test_deletion_registers_authority_by_default(active):
    """R1：删除完成漏斗在未配 env 时落到销售库同目录的默认
    权威账本（旧路径直接跳过登记）。

    R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED 口径改写：默认账本未
    经部署初始化时，登记不许顺带建账——删除确认 fail-closed
    （抛 FileNotFoundError、账户不落定 DELETED）；显式
    initialize_authority 后经 settle 收敛，登记才落账。"""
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
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    default_authority = Path(db_path).parent / "deletion-authority.db"
    assert not default_authority.exists()
    with pytest.raises(FileNotFoundError):
        lifecycle.execute_deletion(conn, client, case["id"], now)
    # fail-closed：删除未落定，账本也未被顺带创建
    assert not default_authority.exists()
    row = conn.execute(
        "SELECT status FROM mail_accounts WHERE id=?",
        (account["id"],)).fetchone()
    assert row["status"] != "DELETED"
    # 部署显式初始化后，同一案件经 settle 收敛并登记
    backup.initialize_authority(default_authority)
    out = lifecycle.settle_deletion(conn, client, case["id"], now)
    assert out["ok"], out
    records = backup.load_authoritative_deletions(default_authority)
    assert len(records) == 1
    assert records[0]["account_id"] == account["id"]


# ------------------------------------------------------------ M-06

class _TinyDisk:
    def total_bytes(self):
        return 1_000

    def used_bytes(self):
        return 999

    def free_bytes(self):
        return 1


def _quota_account_r3(conn, emulator, name="quotar3", quota=1000):
    pid = emulator.add_account(name, "b")
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, f"{name}@example.com", NOW)
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=quota,
        idempotency_key=f"r3q-{name}", recovery_identity_id=identity["id"],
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


def test_quota_grant_capacity_gate_before_commit(stack):
    """R1：正提额登记必须带容量门参数且在落账前查——门未过
    拒绝登记，账户配额与台账都不许先行增加。"""
    conn = stack["conn"]
    aid, pid = _quota_account_r3(conn, stack["emulator"])
    account = _acct_dict(conn, aid)
    with pytest.raises(ValueError):
        ops_admin.register_quota_grant(
            conn, aid, 500, actor="ops", reason="扩容", now=NOW)
    with pytest.raises(ValueError):
        ops_admin.register_quota_grant(
            conn, aid, 500, actor="ops", reason="扩容", now=NOW,
            disk=_TinyDisk(), inputs=make_inputs())
    assert _row(conn, aid)["quota_bytes"] == 1000
    assert conn.execute("SELECT COUNT(*) c FROM quota_grants").fetchone(
    )["c"] == 0
    # 门通过才登记
    out = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="扩容", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())
    assert out["status"] == "PENDING_REMOTE"
    assert _row(conn, aid)["quota_bytes"] == 1500


def test_quota_apply_stale_plan_superseded(stack):
    """R1：先登记的两笔提额，后记者先执行后，先记者的计划已
    过时——执行时落 SUPERSEDED，不许把远端配额写回旧目标。"""
    conn = stack["conn"]
    aid, pid = _quota_account_r3(conn, stack["emulator"], name="qstale")
    account = _acct_dict(conn, aid)
    grant_a = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="A", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())
    grant_b = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="B", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())
    out_b = ops_admin.apply_quota_grant(
        conn, stack["client"], grant_b["grant_id"], NOW)
    assert out_b["status"] == "APPLIED", out_b
    remote = stack["client"].get_account(pid)
    assert stack["client"].disk_quota_of(remote) == 2000
    out_a = ops_admin.apply_quota_grant(
        conn, stack["client"], grant_a["grant_id"], NOW)
    assert out_a["status"] == "SUPERSEDED", out_a
    remote = stack["client"].get_account(pid)
    assert stack["client"].disk_quota_of(remote) == 2000


def test_quota_apply_serialized_behind_other_op(stack):
    """R1：账户已有其他远端 op 在途时提额执行不许并发写——
    返回 PENDING_REMOTE 待重试，远端不动。"""
    conn = stack["conn"]
    aid, pid = _quota_account_r3(conn, stack["emulator"], name="qser")
    account = _acct_dict(conn, aid)
    grant = ops_admin.register_quota_grant(
        conn, aid, 500, actor="ops", reason="扩容", now=NOW,
        disk=FakeDisk(), inputs=make_inputs())
    other = remote_ops.claim(conn, aid, "ENFORCE", "ref-x", "other",
                             NOW, {})
    assert other is not None
    out = ops_admin.apply_quota_grant(conn, stack["client"],
                                      grant["grant_id"], NOW)
    assert out["status"] == "PENDING_REMOTE"
    assert out["reason"] == "REMOTE_OP_IN_FLIGHT"
    remote = stack["client"].get_account(pid)
    assert stack["client"].disk_quota_of(remote) != 1500


def test_manual_refund_concurrent_same_voucher(conn):
    """R2：同一退款凭证并发登记两单——原子防重下恰一单成功，
    另一单被凭证已用拒绝（旧路径查与写分事务可双过）。"""
    order_no = make_unpaid_order(conn, "refundcc")
    out = _pay_via_notify(conn, order_no)
    assert out.disposition == "APPLIED", out
    with immediate(conn):
        conn.execute(
            "UPDATE orders SET fulfillment_status='MANUAL_REVIEW' "
            "WHERE order_no=?", (order_no,))
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    results = {}
    lock = threading.Lock()

    def register(tag):
        c = connect(db_path)
        try:
            out = ops_admin.register_manual_refund(
                c, order_no, amount_minor=990,
                external_ref="VOUCHER-R3-CC",
                reason_category="SERVICE_FAULT", actor="ops",
                now=NOW)
            with lock:
                results[tag] = ("OK", out["id"])
        except ValueError as exc:
            with lock:
                results[tag] = ("ERR", str(exc))
        finally:
            c.close()

    threads = [threading.Thread(target=register, args=(t,))
               for t in ("t1", "t2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    oks = [v for v in results.values() if v[0] == "OK"]
    errs = [v for v in results.values() if v[0] == "ERR"]
    assert len(oks) == 1, results
    assert len(errs) == 1, results
    rows = conn.execute(
        "SELECT COUNT(*) c FROM refunds WHERE order_no=?",
        (order_no,)).fetchone()["c"]
    assert rows == 1
