"""SALES-02 GPT R2 返工定向反例（M-01/02/03/05/07-R1 关闭断言）。

对应 R2 裁决的五项封顶残余：实时时钟与租约有效性、落账重读当前
订单、入队与异常终态原子提交、凭据清扫原子化与旧记录处置、
Outbox 崩溃恢复与取消保护。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from sales_api import credentials, orders, provisioning, verification
from sales_api.provisioning import _LostExecution

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, make_paid_order


class HookClient:
    """在指定客户端调用后触发副作用（推进时钟/改订单），其余透传。"""

    def __init__(self, real, on_find_owner=None, on_get_account=None):
        self._real = real
        self._on_find_owner = on_find_owner
        self._on_get_account = on_get_account

    def __getattr__(self, name):
        return getattr(self._real, name)

    def find_address_owner(self, address):
        owner = self._real.find_address_owner(address)
        if self._on_find_owner:
            self._on_find_owner()
        return owner

    def get_account(self, principal_id):
        account = self._real.get_account(principal_id)
        if self._on_get_account:
            self._on_get_account()
        return account


def _job(conn, fx):
    return provisioning.get_job(conn, fx["job_id"])


# ---- M-01-R1 实时时钟与租约有效性 ----


def test_m01r1_renew_and_transition_rejected_after_lease_expiry(conn):
    fx = make_paid_order(conn)
    epoch = provisioning._claim_job(conn, fx["job_id"], "w1", NOW)
    later = NOW + timedelta(seconds=400)  # 租约 300 秒已过期，无人接管
    with pytest.raises(_LostExecution):
        provisioning._renew_lease(conn, fx["job_id"], "w1", epoch, later)
    job = _job(conn, fx)
    with pytest.raises(_LostExecution):
        provisioning._transition(conn, job, "w1", epoch, "FAILED", later)
    assert _job(conn, fx)["job_status"] == "RUNNING"  # 未被旧执行者改写


def test_m01r1_executor_stops_when_lease_expires_mid_run(conn):
    emu = JmapEmulator()
    state = {"t": NOW}
    clock = lambda: state["t"]  # noqa: E731

    def advance():
        state["t"] = NOW + timedelta(seconds=400)

    client = HookClient(make_client(emu), on_find_owner=advance)
    fx = make_paid_order(conn)
    status = provisioning.run_job(
        conn, client, fx["job_id"], "w1", NOW, DOMAIN, clock=clock
    )
    assert status == "LOST_EXECUTION"
    # 停手点在建户之前：未建户、凭据未取用、无权益落账
    assert len(emu.accounts) == 0
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "STORED"
    assert conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"] == 0
    assert _job(conn, fx)["job_status"] == "RUNNING"
    # 租约过期后由新执行者重新领取并完成（任务可收敛）
    status2 = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w2", state["t"], DOMAIN, clock=clock
    )
    assert status2 == "SUCCEEDED"
    assert len(emu.accounts) == 1


def test_m01r1_run_due_jobs_uses_fresh_time_per_job(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    conn.execute(
        "UPDATE provisioning_jobs SET job_status='RETRY_WAIT', next_retry_at=? "
        "WHERE job_id=?",
        ((NOW + timedelta(seconds=30)).isoformat(), fx["job_id"]),
    )
    clock = lambda: NOW + timedelta(seconds=31)  # noqa: E731
    results = provisioning.run_due_jobs(
        conn, make_client(emu), "w1", NOW, DOMAIN, clock=clock
    )
    # 到期判断用 tick() 而非传入的旧 now：任务被处理而非跳过
    assert results == [(fx["job_id"], "SUCCEEDED")]


# ---- M-02-R1 落账重读当前订单 ----


def test_m02r1_payment_revoked_before_record_blocks_entitlement(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)

    def revoke():
        conn.execute(
            "UPDATE orders SET payment_status='REFUNDED' WHERE order_no=?",
            (fx["order_no"],),
        )

    client = HookClient(make_client(emu), on_get_account=revoke)
    status = provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "ORDER_NOT_PAID"
    # 权益绝不提交：无账户行、无账本、订单未被覆盖为 COMPLETED
    assert conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"] == 0
    order = orders.get_order(conn, fx["order_no"])
    assert order["order_status"] != "COMPLETED"
    assert order["fulfillment_status"] == "MANUAL_REVIEW"


def test_m02r1_snapshot_divergence_blocks_record(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)

    def diverge():
        conn.execute(
            "UPDATE orders SET quota_bytes=999 WHERE order_no=?", (fx["order_no"],)
        )

    client = HookClient(make_client(emu), on_get_account=diverge)
    status = provisioning.run_job(conn, client, fx["job_id"], "w1", NOW, DOMAIN)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "ORDER_SNAPSHOT_DIVERGED"
    assert conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"] == 0


# ---- M-03-R1 入队与异常终态原子提交 ----


def test_m03r1_enqueue_fault_rolls_back_job(conn, monkeypatch):
    fx = make_paid_order(conn)
    conn.execute("DELETE FROM provisioning_jobs WHERE order_id=?", (fx["order_no"],))
    conn.execute(
        "UPDATE orders SET fulfillment_status='NOT_STARTED', "
        "order_status='PENDING_PAYMENT' WHERE order_no=?",
        (fx["order_no"],),
    )

    def boom(*_a, **_k):
        raise RuntimeError("injected fault at fulfillment update")

    monkeypatch.setattr(orders, "set_fulfillment", boom)
    with pytest.raises(Exception):
        provisioning.enqueue_provisioning(conn, fx["order_no"], NOW)
    # 整体回滚：无任务行、订单状态未动
    rows = conn.execute(
        "SELECT COUNT(*) c FROM provisioning_jobs WHERE order_id=?",
        (fx["order_no"],),
    ).fetchone()
    assert rows["c"] == 0
    assert orders.get_order(conn, fx["order_no"])["fulfillment_status"] == "NOT_STARTED"


def test_m03r1_enqueue_does_not_downgrade_completed(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    assert provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", NOW, DOMAIN
    ) == "SUCCEEDED"
    conn.execute("DELETE FROM provisioning_steps WHERE job_id=?", (fx["job_id"],))
    conn.execute("DELETE FROM provisioning_jobs WHERE order_id=?", (fx["order_no"],))
    # 迟到的重复付款事件再次入队：不得把已完成订单降级回 PROVISIONING
    provisioning.enqueue_provisioning(conn, fx["order_no"], NOW)
    order = orders.get_order(conn, fx["order_no"])
    assert order["order_status"] == "COMPLETED"
    assert order["fulfillment_status"] == "COMPLETED"


def test_m03r1_terminal_fault_rolls_back(conn, monkeypatch):
    fx = make_paid_order(conn)
    epoch = provisioning._claim_job(conn, fx["job_id"], "w1", NOW)
    job = _job(conn, fx)

    def boom(*_a, **_k):
        raise RuntimeError("injected fault at fulfillment update")

    monkeypatch.setattr(orders, "set_fulfillment", boom)
    with pytest.raises(Exception):
        provisioning._manual_review(conn, job, "w1", epoch, NOW, "ANY_CODE")
    # 整体回滚：任务仍 RUNNING（可重新领取收敛），订单未被改写
    assert _job(conn, fx)["job_status"] == "RUNNING"
    assert orders.get_order(conn, fx["order_no"])["fulfillment_status"] == "PROVISIONING"


# ---- M-05-R1 清扫原子化与旧记录处置 ----


def test_m05r1_sweep_decides_on_current_state(conn):
    # 预置已过期，但订单当前是已付款＋任务未终结：不得按旧状态销毁
    fx = make_paid_order(conn)
    conn.execute(
        "UPDATE credential_presets SET expires_at=? WHERE order_id=?",
        ((NOW - timedelta(hours=1)).isoformat(), fx["order_no"]),
    )
    destroyed = credentials.expire_presets(conn, NOW)
    assert destroyed == 0
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "STORED"


def test_m05r1_legacy_null_expiry_gets_definite_disposition(conn):
    fx = make_paid_order(conn)
    # 模拟 0006 之前的历史行：expires_at 为 NULL、创建于 10 天前；
    # 其订单随后被取消（未付款关闭）→ 清扫必须给出确定处置（销毁）
    conn.execute(
        "UPDATE credential_presets SET expires_at=NULL, created_at=? "
        "WHERE order_id=?",
        ((NOW - timedelta(days=10)).isoformat(), fx["order_no"]),
    )
    conn.execute(
        "UPDATE orders SET payment_status='UNPAID' WHERE order_no=?",
        (fx["order_no"],),
    )
    conn.execute(
        "UPDATE provisioning_jobs SET job_status='FAILED' WHERE order_id=?",
        (fx["order_no"],),
    )
    destroyed = credentials.expire_presets(conn, NOW)
    assert destroyed == 1
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "DESTROYED"


# ---- M-07-R1 Outbox 崩溃恢复与取消保护 ----


def _identity_with_pending_mail(conn):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "verify@example.com", NOW
    )
    token = verification.start_verification(conn, identity["id"], NOW)
    return identity, token


def test_m07r1_stale_sending_recovered_and_sent(conn):
    _identity, _token = _identity_with_pending_mail(conn)
    conn.execute(
        "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
        "claim_id='dead-claim'",
        ((NOW - timedelta(minutes=20)).isoformat(),),
    )
    sent: list = []
    n = verification.dispatch_outbox(conn, lambda r, p: sent.append(r), NOW)
    assert n == 1 and len(sent) == 1  # 崩溃遗留被回收并重新发出
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    assert row["status"] == "SENT"
    assert "token" not in json.loads(row["payload_json"])


def test_m07r1_stale_sending_with_consumed_token_cancelled(conn):
    identity, token = _identity_with_pending_mail(conn)
    verification.confirm_verification(conn, token, NOW)
    # confirm 已把待发行取消；再模拟一封崩溃遗留的 SENDING（含旧令牌）
    conn.execute(
        "INSERT INTO notification_outbox (id, kind, recipient, payload_json, "
        "status, created_at, token_id, claimed_at, claim_id) VALUES ('legacy1', "
        "'RECOVERY_VERIFY', 'verify@example.com', ?, 'SENDING', ?, "
        "(SELECT id FROM verification_tokens LIMIT 1), ?, 'dead')",
        (json.dumps({"token": token, "email": "verify@example.com"}),
         NOW.isoformat(), (NOW - timedelta(minutes=20)).isoformat()),
    )
    sent: list = []
    n = verification.dispatch_outbox(conn, lambda r, p: sent.append(r), NOW)
    assert n == 0 and sent == []
    row = conn.execute(
        "SELECT * FROM notification_outbox WHERE id='legacy1'"
    ).fetchone()
    assert row["status"] == "CANCELLED"
    assert token not in row["payload_json"]


def test_m07r1_cancelled_during_send_not_resurrected(conn):
    identity, token = _identity_with_pending_mail(conn)

    def cancelling_sender(_r, _p):
        # 发送期间用户重新验证成功：待发邮件被取消并抹除原文
        verification.confirm_verification(conn, token, NOW)
        raise RuntimeError("smtp failed after cancel")

    verification.dispatch_outbox(conn, cancelling_sender, NOW)
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    assert row["status"] == "CANCELLED"  # 旧调度器失败回写不得复活
    assert token not in row["payload_json"]


def test_m07r1_legacy_pending_verify_row_cleaned(conn):
    conn.execute(
        "INSERT INTO notification_outbox (id, kind, recipient, payload_json, "
        "status, created_at) VALUES ('legacy2', 'RECOVERY_VERIFY', "
        "'old@example.com', ?, 'PENDING', ?)",
        (json.dumps({"token": "legacy-secret", "email": "old@example.com"}),
         NOW.isoformat()),
    )
    sent: list = []
    n = verification.dispatch_outbox(conn, lambda r, p: sent.append(r), NOW)
    assert n == 0 and sent == []  # 不可核验的历史验证邮件绝不寄出
    row = conn.execute(
        "SELECT * FROM notification_outbox WHERE id='legacy2'"
    ).fetchone()
    assert row["status"] == "CANCELLED"
    assert "legacy-secret" not in row["payload_json"]
