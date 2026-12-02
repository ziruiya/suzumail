"""恢复邮箱验证：令牌一次性/过期/冷却/摘要存储/Outbox 抹除（§E）。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from sales_api import verification

from conftest import NOW


def _identity(conn):
    customer = verification.create_customer(conn, NOW)
    return verification.get_or_create_identity(
        conn, customer, "Buyer@Example.com", NOW
    )


def test_full_flow_single_use(conn):
    identity = _identity(conn)
    assert identity["email"] == "buyer@example.com"  # 规范化小写
    token = verification.start_verification(conn, identity["id"], NOW)
    assert verification.confirm_verification(conn, "wrong-token", NOW) is None
    confirmed = verification.confirm_verification(conn, token, NOW)
    assert confirmed == identity["id"]
    after = verification.get_identity(conn, identity["id"])
    assert after["verified_at"] is not None
    # 一次性：同令牌再用无效
    assert verification.confirm_verification(conn, token, NOW) is None


def test_token_stored_as_hash_only(conn):
    identity = _identity(conn)
    token = verification.start_verification(conn, identity["id"], NOW)
    row = conn.execute("SELECT token_hash FROM verification_tokens").fetchone()
    assert token not in row["token_hash"]
    assert len(row["token_hash"]) == 64


def test_expired_token_rejected(conn):
    identity = _identity(conn)
    token = verification.start_verification(conn, identity["id"], NOW)
    later = NOW + timedelta(seconds=verification.TOKEN_TTL_SECONDS + 1)
    assert verification.confirm_verification(conn, token, later) is None


def test_cooldown_and_old_token_invalidated(conn):
    identity = _identity(conn)
    token1 = verification.start_verification(conn, identity["id"], NOW)
    with pytest.raises(verification.CooldownError):
        verification.start_verification(conn, identity["id"], NOW)
    later = NOW + timedelta(seconds=verification.RESEND_COOLDOWN_SECONDS + 1)
    verification.start_verification(conn, identity["id"], later)
    # 旧令牌被新签发作废
    assert verification.confirm_verification(conn, token1, later) is None


def test_dispatch_outbox_scrubs_token(conn):
    identity = _identity(conn)
    token = verification.start_verification(conn, identity["id"], NOW)
    sent: list = []
    count = verification.dispatch_outbox(
        conn, lambda rcpt, payload: sent.append((rcpt, payload)), NOW
    )
    assert count == 1
    assert sent[0][1]["token"] == token  # 发送时带原文
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    assert row["status"] == "SENT"
    assert token not in row["payload_json"]  # 发送后抹除


def test_dispatch_failure_keeps_pending(conn):
    identity = _identity(conn)
    verification.start_verification(conn, identity["id"], NOW)

    def boom(rcpt, payload):
        raise RuntimeError("smtp down")

    assert verification.dispatch_outbox(conn, boom, NOW) == 0
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    assert row["status"] == "PENDING"
    assert row["attempts"] == 1
