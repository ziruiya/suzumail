"""SALES-02 GPT R3 返工定向反例（M-01-R1-R1 / M-07-R1-R1 关闭断言）。

M-01-R1-R1：域名解析返回前推进时钟过租约 → 不得调用 create_account；
正式入口省略时间参数时默认真实时钟而非固定启动时间。
M-07-R1-R1：第一封发送期间推进时钟使第二封令牌过期 → 第二封必须
CANCELLED＋抹除原文且 sender 不得收到。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sales_api import provisioning, verification

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, make_paid_order


class DomainHookClient:
    """在 domain_id_for 返回前触发副作用（推进时钟），其余透传。"""

    def __init__(self, real, on_domain):
        self._real = real
        self._on_domain = on_domain
        self.create_calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def domain_id_for(self, domain):
        result = self._real.domain_id_for(domain)
        self._on_domain()
        return result

    def create_account(self, *args, **kwargs):
        self.create_calls += 1
        return self._real.create_account(*args, **kwargs)


def test_m01r1r1_no_create_after_lease_expires_during_domain_lookup(conn):
    emu = JmapEmulator()
    state = {"t": NOW}
    clock = lambda: state["t"]  # noqa: E731

    def advance():
        state["t"] = NOW + timedelta(seconds=400)

    client = DomainHookClient(make_client(emu), advance)
    fx = make_paid_order(conn)
    status = provisioning.run_job(
        conn, client, fx["job_id"], "w1", NOW, DOMAIN, clock=clock
    )
    assert status == "LOST_EXECUTION"
    assert client.create_calls == 0  # 最后一道栅栏拦住：未发起远端写
    assert len(emu.accounts) == 0


def test_m01r1r1_default_entry_uses_real_clock(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    before = datetime.now(timezone.utc)
    # 省略 now 与 clock：正式入口默认真实时钟，仍能完整执行
    status = provisioning.run_job(
        conn, make_client(emu), fx["job_id"], "w1", domain=DOMAIN
    )
    after = datetime.now(timezone.utc)
    assert status == "SUCCEEDED"
    step = conn.execute(
        "SELECT at FROM provisioning_steps WHERE step_no=6"
    ).fetchone()
    from sales_api.db import parse_iso

    assert before - timedelta(seconds=5) <= parse_iso(step["at"]) <= after + timedelta(seconds=5)


def test_m07r1r1_second_mail_expires_during_first_send(conn):
    # 两封验证邮件：mail1 先建（created_at 在前），mail2 晚 1 秒建
    c1 = verification.create_customer(conn, NOW)
    i1 = verification.get_or_create_identity(conn, c1, "first@example.com", NOW)
    verification.start_verification(conn, i1["id"], NOW)
    c2 = verification.create_customer(conn, NOW)
    i2 = verification.get_or_create_identity(conn, c2, "second@example.com", NOW)
    token2 = verification.start_verification(
        conn, i2["id"], NOW + timedelta(seconds=1)
    )
    state = {"t": NOW}
    clock = lambda: state["t"]  # noqa: E731
    received: list[str] = []

    def sender(recipient, _payload):
        received.append(recipient)
        # 第一封发送阻塞期间时钟推进 31 分钟（令牌 TTL 30 分钟）
        state["t"] = NOW + timedelta(minutes=31)

    n = verification.dispatch_outbox(conn, sender, clock=clock)
    assert n == 1
    assert received == ["first@example.com"]  # 第二封 sender 不得收到
    rows = {
        r["recipient"]: r
        for r in conn.execute("SELECT * FROM notification_outbox").fetchall()
    }
    assert rows["first@example.com"]["status"] == "SENT"
    second = rows["second@example.com"]
    assert second["status"] == "CANCELLED"
    assert token2 not in second["payload_json"]
    assert "token" not in json.loads(second["payload_json"])
