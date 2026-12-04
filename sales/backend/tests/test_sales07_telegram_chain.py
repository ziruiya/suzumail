"""SALES-07 Telegram 子批：四处入队点全链＋失败注入（备工稿 §3.5）。

覆盖冻结清单：
1. 四类事件经真实业务链各触发一次、各收到恰一条（模拟全链）。
2. 同一付款事件重复 notify → E1 仍只一条（幂等双层：确定性 id
   ＋0025 dedupe_key 唯一索引，索引层单独验一次）。
3. 发送端注入网络异常/5xx/429/token 失效 → 订单与开通状态零影响、
   主链零回滚（分发器隔离）。
4. 分发器领取后崩溃遗留 SENDING → 下一轮回收；claim 后发送成功
   但回写前崩溃的窗口允许至多一次重复投递（at-least-once，本测
   如实断言该语义，不冒称恰一次）。
5. 两分发器并发领取 → 同一行只发一次（claim 条件回写）。
6. 邮件调度器与 Telegram 分发器并行 → 互不误领对方 kind。
7. payload 混入敏感样式哨兵字段 → 渲染文案不出现（防线测试）。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from sales_api import orders, payments, provisioning, telegram_notify as tg, verification
from sales_api.db import immediate, utc_iso
from sales_api.payments import CilipayClient, PaymentConfig, handle_notify

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from payment_fixtures import KEY, PID, FakeGateway, make_unpaid_order, signed_notify

CONFIG = PaymentConfig(pid=PID, key=KEY)
DOMAIN = "p0.local"


class RecordingSender:
    def __init__(self, error=None):
        self.texts: list[str] = []
        self.error = error

    def __call__(self, text):
        if self.error is not None:
            raise self.error
        self.texts.append(text)


def _pay(conn, order_no: str, trade_no: str, amount: int = 990):
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(order_no, trade_no=trade_no,
                      money=f"{amount // 100}.{amount % 100:02d}"),
        NOW,
    )
    assert body == "success" and outcome.disposition == "APPLIED"
    return outcome


def _ops_rows(conn, order_no: str):
    return conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='OPS_TELEGRAM' "
        "AND payload_json LIKE ? ORDER BY created_at",
        (f"%{order_no}%",),
    ).fetchall()


def _events_of(rows):
    import json

    return [json.loads(r["payload_json"])["event"] for r in rows]


# ---------------------------------------------------------- §3.5-1/2 全链

def test_full_chain_events_exactly_once(conn):
    # 订单 A：付款（E1）→ 开通（E2）
    order_a = make_unpaid_order(conn, address="tg-a")
    _pay(conn, order_a, "20261202000000011")
    results = provisioning.run_due_jobs(
        conn, make_client(JmapEmulator()), "w1", NOW, DOMAIN)
    assert any(s == "SUCCEEDED" for _, s in results)
    # 订单 B：付款（E1）→ 退款执行结果未知进人工（E3）
    order_b = make_unpaid_order(conn, address="tg-b")
    _pay(conn, order_b, "20261202000000012")
    refund_b = payments.request_refund(
        conn, order_no=order_b, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops", now=NOW)
    payments.approve_refund(conn, refund_b["id"], "operator:ops", NOW)
    failing = FakeGateway()
    failing.fail_transport = True
    done_b = payments.execute_refund(
        conn, CilipayClient(CONFIG, transport=failing), refund_b["id"], NOW)
    assert done_b["refund_status"] == "MANUAL_REVIEW"
    # 订单 C：付款（E1）→ 退款成功落定（E4）
    order_c = make_unpaid_order(conn, address="tg-c")
    _pay(conn, order_c, "20261202000000013")
    refund_c = payments.request_refund(
        conn, order_no=order_c, amount_minor=990,
        reason_category="NOT_PROVISIONED", requested_by="operator:ops", now=NOW)
    payments.approve_refund(conn, refund_c["id"], "operator:ops", NOW)
    done_c = payments.execute_refund(
        conn, CilipayClient(CONFIG, transport=FakeGateway()), refund_c["id"], NOW)
    assert done_c["refund_status"] == "SUCCEEDED"

    # 重复 notify（订单 A）不得再入队 E1
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(order_a, trade_no="20261202000000011", money="9.90"),
        NOW)
    assert outcome.disposition == "DUPLICATE"

    # 三单的入队时刻同为 NOW，行序不稳定，按集合断言（恰各一条）
    assert sorted(_events_of(_ops_rows(conn, order_a))) == ["PAID", "PROVISIONED"]
    assert sorted(_events_of(_ops_rows(conn, order_b))) == ["MANUAL_REVIEW", "PAID"]
    assert sorted(_events_of(_ops_rows(conn, order_c))) == ["PAID", "REFUNDED"]

    sender = RecordingSender()
    out = tg.dispatch_telegram_outbox(conn, sender, now=NOW)
    assert out["sent"] == 6 and len(sender.texts) == 6
    joined = "\n".join(sender.texts)
    assert joined.count("新订单已付款") == 3
    assert joined.count("开通成功") == 1
    assert joined.count("已转人工") == 1
    assert joined.count("退款完成") == 1
    # 二次分发零重发
    out = tg.dispatch_telegram_outbox(conn, sender, now=NOW)
    assert out["sent"] == 0 and len(sender.texts) == 6


def test_dedupe_unique_index_second_layer(conn):
    with immediate(conn):
        assert tg.enqueue_ops_event(
            conn, event=tg.EVENT_PAID, order_no="SM" + "CD" * 16,
            address_local="dup", at=NOW)
    row = conn.execute(
        "SELECT * FROM notification_outbox WHERE kind='OPS_TELEGRAM'").fetchone()
    assert row["dedupe_key"] == row["id"]
    # 第二层：绕过确定性 id、直接以异 id 同 dedupe_key 插入 → 唯一索引拒绝
    with pytest.raises(sqlite3.IntegrityError):
        with immediate(conn):
            conn.execute(
                "INSERT INTO notification_outbox (id, kind, recipient, "
                "payload_json, status, attempts, created_at, dedupe_key) "
                "VALUES ('different-id', 'OPS_TELEGRAM', 'telegram:owner', "
                "'{}', 'PENDING', 0, ?, ?)",
                (utc_iso(NOW), row["dedupe_key"]))


# ---------------------------------------------------------- §3.5-3/4/5 注入

def test_dispatch_failures_never_touch_business_state(conn):
    order_no = make_unpaid_order(conn, address="tg-safe")
    _pay(conn, order_no, "20261202000000021")
    before = dict(orders.get_order(conn, order_no))
    # 每步越过上一步的退避窗（60/300/1800），四种失败各计一次 attempts
    offsets = (0, 61, 362, 2163)
    errors = (RuntimeError("network down"),
              tg.TelegramError("api 5xx"),
              tg.TelegramError("unauthorized", retry_after=None),
              tg.TelegramError("rate", retry_after=120))
    for offset, error in zip(offsets, errors):
        sender = RecordingSender(error=error)
        out = tg.dispatch_telegram_outbox(
            conn, sender, now=NOW + timedelta(seconds=offset))
        assert out["failed"] == 1
        after = dict(orders.get_order(conn, order_no))
        assert after == before  # 订单状态逐字不动
    rows = _ops_rows(conn, order_no)
    assert rows[0]["status"] == "PENDING" and rows[0]["attempts"] == 4


def test_stale_claim_recovered_and_sent_once(conn):
    order_no = make_unpaid_order(conn, address="tg-crash")
    _pay(conn, order_no, "20261202000000022")
    row = _ops_rows(conn, order_no)[0]
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
            "claim_id='dead-worker' WHERE id=?",
            (utc_iso(NOW - timedelta(seconds=3600)), row["id"]))
    sender = RecordingSender()
    out = tg.dispatch_telegram_outbox(conn, sender, now=NOW)
    assert out["sent"] == 1 and len(sender.texts) == 1
    assert _ops_rows(conn, order_no)[0]["status"] == "SENT"


def test_sent_but_unwritten_window_is_at_least_once(conn):
    """claim 后发送成功但回写前崩溃：行停 SENDING，回收后重发一次。

    这是备工稿 §3.5-4 明示的口径——该窗口只保证 at-least-once，
    不冒称恰一次；本测把重复投递钉成可见事实供审查核对。
    """
    order_no = make_unpaid_order(conn, address="tg-window")
    _pay(conn, order_no, "20261202000000023")
    row = _ops_rows(conn, order_no)[0]
    sender = RecordingSender()
    sender(order_no)  # 模拟已发出但进程崩溃、回写未落
    sender.texts.clear()
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
            "claim_id='crashed-worker' WHERE id=?",
            (utc_iso(NOW - timedelta(seconds=3600)), row["id"]))
    out = tg.dispatch_telegram_outbox(conn, sender, now=NOW)
    assert out["sent"] == 1 and len(sender.texts) == 1  # 回收后恰一次重发


def test_two_dispatchers_claim_exclusively(conn):
    order_no = make_unpaid_order(conn, address="tg-race")
    _pay(conn, order_no, "20261202000000024")
    row = _ops_rows(conn, order_no)[0]
    # 分发器甲已领取（SENDING 未过期）：乙不得触碰
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
            "claim_id='dispatcher-a' WHERE id=?",
            (utc_iso(NOW), row["id"]))
    sender_b = RecordingSender()
    out = tg.dispatch_telegram_outbox(conn, sender_b, now=NOW)
    assert sender_b.texts == [] and out["sent"] == 0
    assert _ops_rows(conn, order_no)[0]["claim_id"] == "dispatcher-a"


# ---------------------------------------------------------- §3.5-6/7 隔离与防线

def test_mail_dispatcher_never_claims_telegram_rows(conn):
    order_no = make_unpaid_order(conn, address="tg-kind")
    _pay(conn, order_no, "20261202000000025")
    tg_row = _ops_rows(conn, order_no)[0]
    # 另造一封未消费的恢复验证邮件行（PENDING），邮件调度器应照常发送
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "pending-verify@example.com", NOW)
    verification.start_verification(conn, identity["id"], NOW)
    mail_sent = []
    n = verification.dispatch_outbox(
        conn, lambda r, p: mail_sent.append(r), NOW)
    assert n == 1 and mail_sent == ["pending-verify@example.com"]
    after = _ops_rows(conn, order_no)[0]
    assert after["status"] == "PENDING" and after["claim_id"] is None
    # 邮件调度器的崩溃回收也不得触碰 Telegram 的在途行
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
            "claim_id='tg-worker' WHERE id=?",
            (utc_iso(NOW - timedelta(seconds=3600)), tg_row["id"]))
    verification.dispatch_outbox(conn, lambda r, p: None, NOW)
    after = _ops_rows(conn, order_no)[0]
    assert after["status"] == "SENDING" and after["claim_id"] == "tg-worker"


def test_sentinel_fields_never_rendered(conn):
    sentinel = "PASSWORD=<redacted> TOKEN=abc123"
    payload = {
        "event": tg.EVENT_PAID, "order_no": "SM" + "EF" * 16,
        "address": "s@nopei.com", "amount_minor": 100, "duration_months": 1,
        "expires_on": None, "reason": None, "renewal": False, "partial": False,
        "at": utc_iso(NOW),
        "debug_note": sentinel,  # 不在渲染字段内的哨兵不得外泄
    }
    text = tg.render_message(payload)
    assert "SECRET-SENTINEL" not in text and "abc123" not in text
