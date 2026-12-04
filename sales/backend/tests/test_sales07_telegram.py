"""SALES-07 备工：Telegram 运营通知骨架单元测试（telegram_notify）。

覆盖冻结口径：四类文案渲染、入队同事务原子性与 (订单,事件) 幂等、
分发 claim 独占、失败退避阶梯、429 retry_after 顺延、5 次终态、
只领 OPS_TELEGRAM 不碰邮件类行、主链隔离（发送炸不回滚业务行）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sales_api import telegram_notify as tg
from sales_api.db import immediate

T0 = datetime(2026, 12, 3, 0, 37, 0, tzinfo=timezone.utc)  # 09:37 JST
ORDER = "SM" + "AB" * 16


def _enqueue(conn, event=tg.EVENT_PAID, at=T0, **kw):
    with immediate(conn):
        return tg.enqueue_ops_event(
            conn, event=event, order_no=ORDER, address_local="alice", at=at, **kw
        )


def _rows(conn):
    return conn.execute(
        "SELECT * FROM notification_outbox WHERE kind=?", (tg.KIND,)
    ).fetchall()


class FakeSender:
    def __init__(self, failures=0, error=None):
        self.calls = []
        self.failures = failures
        self.error = error

    def __call__(self, text):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        if len(self.calls) <= self.failures:
            raise tg.TelegramError("boom")


# ------------------------------------------------------------ 渲染

def test_render_paid_matches_spec():
    text = tg.render_message({
        "event": tg.EVENT_PAID, "order_no": ORDER, "address": "alice@nopei.com",
        "amount_minor": 2900, "duration_months": 3, "at": tg.utc_iso(T0),
        "expires_on": None, "reason": None, "renewal": False, "partial": False,
    })
    assert text.splitlines()[0] == "💴 SuzuMail 新订单已付款"
    assert f"订单：{ORDER}" in text
    assert "金额：¥29.00（租期 3 个月）" in text
    assert "时间：2026-12-03 09:37 JST" in text


def test_render_provisioned_and_renewal_titles():
    base = {"order_no": ORDER, "address": "alice@nopei.com", "amount_minor": None,
            "duration_months": None, "at": tg.utc_iso(T0), "expires_on": "2027-03-03",
            "reason": None, "renewal": False, "partial": False}
    assert tg.render_message({**base, "event": tg.EVENT_PROVISIONED}).startswith("✅ SuzuMail 开通成功")
    assert tg.render_message({**base, "event": tg.EVENT_PROVISIONED, "renewal": True}).startswith("✅ SuzuMail 续租开通成功")
    assert "到期：2027-03-03" in tg.render_message({**base, "event": tg.EVENT_PROVISIONED})


def test_render_manual_review_carries_action():
    text = tg.render_message({
        "event": tg.EVENT_MANUAL_REVIEW, "order_no": ORDER, "address": "alice@nopei.com",
        "amount_minor": None, "duration_months": None, "at": tg.utc_iso(T0),
        "expires_on": None, "reason": "PROVISION_FAILED:step=4", "renewal": False, "partial": False,
    })
    assert "已转人工" in text and "PROVISION_FAILED:step=4" in text and "退款审核队列" in text


def test_render_refunded_full_and_partial():
    base = {"order_no": ORDER, "address": "alice@nopei.com", "amount_minor": 990,
            "duration_months": None, "at": tg.utc_iso(T0), "expires_on": None,
            "reason": None, "renewal": False, "partial": False}
    assert "¥9.90 已原路退回" in tg.render_message({**base, "event": tg.EVENT_REFUNDED})
    partial = tg.render_message({**base, "event": tg.EVENT_REFUNDED, "partial": True})
    assert "部分退款" in partial


# ------------------------------------------------------------ 入队

def test_enqueue_dedupes_same_order_event(conn):
    assert _enqueue(conn, amount_minor=2900) is True
    assert _enqueue(conn, amount_minor=2900) is False
    assert len(_rows(conn)) == 1
    # 不同事件可各入一条
    assert _enqueue(conn, event=tg.EVENT_PROVISIONED) is True
    assert len(_rows(conn)) == 2


def test_enqueue_rolls_back_with_business_txn(conn):
    with pytest.raises(RuntimeError):
        with immediate(conn):
            tg.enqueue_ops_event(conn, event=tg.EVENT_PAID, order_no=ORDER,
                                 address_local="alice", at=T0)
            raise RuntimeError("业务失败")
    assert _rows(conn) == []


def test_enqueue_rejects_unknown_event(conn):
    with pytest.raises(ValueError):
        _enqueue(conn, event="ORDER_CREATED")


# ------------------------------------------------------------ 分发

def test_dispatch_success_marks_sent(conn):
    _enqueue(conn, amount_minor=2900, duration_months=3)
    sender = FakeSender()
    out = tg.dispatch_telegram_outbox(conn, sender, now=T0)
    assert out == {"sent": 1, "failed": 0, "deferred": 0, "skipped": 0}
    row = _rows(conn)[0]
    assert row["status"] == "SENT" and row["sent_at"] is not None
    assert "新订单已付款" in sender.calls[0]


def test_dispatch_ignores_email_kinds(conn):
    with immediate(conn):
        conn.execute(
            "INSERT INTO notification_outbox (id, kind, recipient, payload_json, "
            "status, attempts, created_at) VALUES ('x1', 'RECOVERY_VERIFY', "
            "'a@b.c', '{}', 'PENDING', 0, ?)", (tg.utc_iso(T0),))
    _enqueue(conn)
    sender = FakeSender()
    tg.dispatch_telegram_outbox(conn, sender, now=T0)
    assert len(sender.calls) == 1
    mail = conn.execute("SELECT status FROM notification_outbox WHERE id='x1'").fetchone()
    assert mail["status"] == "PENDING"


def test_dispatch_failure_backoff_then_terminal(conn):
    _enqueue(conn)
    sender = FakeSender(failures=99)
    tg.dispatch_telegram_outbox(conn, sender, now=T0)
    row = _rows(conn)[0]
    assert row["status"] == "PENDING" and row["attempts"] == 1
    # 退避窗内（+30s < 60s）不再发
    out = tg.dispatch_telegram_outbox(conn, sender, now=T0 + timedelta(seconds=30))
    assert out["deferred"] == 1 and len(sender.calls) == 1
    # 阶梯推进到第 5 次失败 → FAILED 终态
    t = T0
    for step in (61, 301, 1801, 7201):
        t = t + timedelta(seconds=step)
        tg.dispatch_telegram_outbox(conn, sender, now=t)
    row = _rows(conn)[0]
    assert row["attempts"] == 5 and row["status"] == "FAILED"
    # 终态不再重试
    out = tg.dispatch_telegram_outbox(conn, sender, now=t + timedelta(days=1))
    assert out == {"sent": 0, "failed": 0, "deferred": 0, "skipped": 0}


def test_dispatch_429_honours_retry_after(conn):
    _enqueue(conn)
    sender = FakeSender(error=tg.TelegramError("rate", retry_after=900))
    tg.dispatch_telegram_outbox(conn, sender, now=T0)
    out = tg.dispatch_telegram_outbox(conn, sender, now=T0 + timedelta(seconds=300))
    assert out["deferred"] == 1
    out = tg.dispatch_telegram_outbox(conn, sender, now=T0 + timedelta(seconds=901))
    assert out["sent"] == 0 and len(sender.calls) == 2  # 到点重试（仍失败入退避）


def test_dispatch_skips_row_claimed_by_other(conn):
    _enqueue(conn)
    with immediate(conn):
        conn.execute(
            "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
            "claim_id='other-worker' WHERE kind=?", (tg.utc_iso(T0), tg.KIND))
    sender = FakeSender()
    tg.dispatch_telegram_outbox(conn, sender, now=T0)
    assert sender.calls == []  # 他人领取中的行不被本分发器触碰
    row = _rows(conn)[0]
    assert row["status"] == "SENDING" and row["claim_id"] == "other-worker"


def test_dispatch_never_raises_on_sender_explosion(conn):
    _enqueue(conn)
    sender = FakeSender(error=RuntimeError("network down"))
    out = tg.dispatch_telegram_outbox(conn, sender, now=T0)  # 不抛即主链隔离成立
    assert out["failed"] == 1
    assert _rows(conn)[0]["status"] == "PENDING"


def test_config_requires_env():
    with pytest.raises(ValueError):
        tg.TelegramConfig.from_env({})
    cfg = tg.TelegramConfig.from_env(
        {"SUZUMAIL_TG_BOT_TOKEN": "t", "SUZUMAIL_TG_OWNER_CHAT_ID": "920975214"})
    assert cfg.owner_chat_id == "920975214"
