"""SALES-02 GPT R4 返工定向反例（M-01-R1-R1-R1 / M-07-R1-R1-R1）。

M-01-R1-R1-R1：经默认 run_due_jobs 入口（省略 now/clock）执行，
域名解析期间推进时钟过租约 → LOST_EXECUTION 且 create 零调用
（证明队列入口没有在下传时把实时时钟退化为固定时刻）。
M-07-R1-R1-R1：领取后、sender 前领取被他人回收重领 → A 的 sender
调用次数为 0，且不覆盖新领取者状态。
"""

from __future__ import annotations

from datetime import timedelta

from sales_api import provisioning, verification

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, make_paid_order
from test_sales02_rework_r4 import DomainHookClient


def test_m01r1r1r1_due_jobs_default_entry_keeps_live_clock(conn, monkeypatch):
    emu = JmapEmulator()
    state = {"t": NOW}
    monkeypatch.setattr(provisioning, "utc_now", lambda: state["t"])

    def advance():
        state["t"] = NOW + timedelta(seconds=400)

    client = DomainHookClient(make_client(emu), advance)
    fx = make_paid_order(conn)
    # 默认队列入口：省略 now 与 clock（正式接线形态）
    results = provisioning.run_due_jobs(conn, client, "w1", domain=DOMAIN)
    assert results == [(fx["job_id"], "LOST_EXECUTION")]
    assert client.create_calls == 0
    assert len(emu.accounts) == 0


def test_m07r1r1r1_send_skipped_after_takeover(conn, monkeypatch):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "verify@example.com", NOW
    )
    verification.start_verification(conn, identity["id"], NOW)
    real_valid = verification._token_still_valid

    def hijacking_valid(c, token_id, now):
        # A 已领取并读完 payload 后停顿：B 回收旧领取并重新领取
        conn.execute(
            "UPDATE notification_outbox SET claim_id='B-claim', claimed_at=? "
            "WHERE status='SENDING'",
            (now.isoformat(),),
        )
        return real_valid(c, token_id, now)

    monkeypatch.setattr(verification, "_token_still_valid", hijacking_valid)
    sent: list = []
    n = verification.dispatch_outbox(conn, lambda r, p: sent.append(r), NOW)
    assert n == 0 and sent == []  # A 的 sender 调用次数为 0
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    # A 不覆盖新领取者状态：仍为 B 的 SENDING
    assert row["status"] == "SENDING"
    assert row["claim_id"] == "B-claim"
