"""契约 §F / SALES-06：首单锁价快照、续租授权与锁价窗口。"""

import json
from datetime import timedelta

import pytest

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from sales_api import lifecycle, orders, pricing, provisioning, storefront
from sales_api.db import parse_iso, utc_iso
from test_provisioning import DOMAIN, make_paid_order


@pytest.fixture()
def locked_account(conn):
    fx = make_paid_order(conn)
    snapshot = pricing.quote(conn, "buyer01", "month", NOW)
    conn.execute("UPDATE orders SET quote_id=? WHERE order_no=?", (snapshot.quote_id, fx["order_no"]))
    client = make_client(JmapEmulator())
    assert provisioning.run_job(conn, client, fx["job_id"], "sales06", NOW, DOMAIN) == "SUCCEEDED"
    account_id = orders.get_order(conn, fx["order_no"])["account_id"]
    return account_id, snapshot


def _session(conn):
    assert storefront.request_renewal_access(conn, "buyer01@nopei.com", "127.0.0.1", NOW) == "accepted"
    notice = conn.execute(
        "SELECT payload_json FROM notification_outbox WHERE kind='RENEWAL_ACCESS'"
    ).fetchone()
    token = json.loads(notice["payload_json"])["token"]
    session = storefront.get_session(conn, storefront.new_session(conn, NOW), NOW)
    storefront.bind_renewal_token(conn, session, token, NOW)
    return session


def test_initial_lock_matches_purchase_snapshot(conn, locked_account):
    account_id, quote = locked_account
    lock = lifecycle.get_price_lock(conn, account_id)
    assert lock["original_pricing_version"] == quote.pricing_version
    assert lock["locked_base_monthly_minor"] == quote.base_monthly_minor
    assert lock["locked_feature_multiplier_bps"] == quote.feature_multiplier_bps
    assert lock["locked_monthly_minor"] == quote.monthly_minor
    assert quote.monthly_minor == pricing.compute_monthly(conn, "buyer01").monthly_minor
    assert lock["price_lock_status"] == "ACTIVE"
    assert lock["renewal_quote_version"] == 0
    assert parse_iso(lock["continuous_since"]) == parse_iso(lock["price_lock_started_at"]) == NOW
    assert parse_iso(lock["price_lock_expires_at"]) == NOW.replace(year=NOW.year + 3)


def test_quote_locked_persists_historical_values_and_current_term_fallback(conn):
    quote = pricing.quote_locked(
        conn, "buyer01", "quarter", NOW, locked_monthly_minor=1010,
        locked_base_monthly_minor=505, locked_multiplier_bps=20000,
        lock_pricing_version="historical",
    )
    row = conn.execute("SELECT * FROM pricing_quotes WHERE quote_id=?", (quote.quote_id,)).fetchone()
    assert row["pricing_version"] == "historical"
    assert row["feature_kind"] == "locked"
    assert (row["base_monthly_minor"], row["feature_multiplier_bps"], row["monthly_minor"]) == (505, 20000, 1010)
    assert row["quoted_amount_minor"] == quote.quoted_amount_minor == (1010 * 3 * 9500 + 5000) // 10000


def test_renewal_quotes_remain_locked_until_expiry(conn, locked_account):
    account_id, snapshot = locked_account
    session = _session(conn)
    conn.execute(
        "UPDATE pricing_tiers SET base_monthly_minor=base_monthly_minor*2 WHERE pricing_version=?",
        (pricing.CURRENT_PRICING_VERSION,),
    )
    current = pricing.compute_monthly(conn, "buyer01").monthly_minor
    assert current != snapshot.monthly_minor
    info = storefront.renewal_info(conn, session, NOW)
    assert info["monthly_minor"] == snapshot.monthly_minor
    assert info["price_lock_status"] == "locked"
    order = storefront.create_renewal_order(
        conn, session, term_code="quarter", idempotency_key="sales06-locked", now=NOW,
    )
    assert order["amount_minor"] == (snapshot.monthly_minor * 3 * 9500 + 5000) // 10000
    saved = orders.get_order(conn, order["order_no"])
    assert conn.execute(
        "SELECT feature_kind FROM pricing_quotes WHERE quote_id=?", (saved["quote_id"],)
    ).fetchone()["feature_kind"] == "locked"

    conn.execute(
        "UPDATE price_locks SET price_lock_expires_at=? WHERE account_id=?",
        (utc_iso(NOW - timedelta(seconds=1)), account_id),
    )
    info = storefront.renewal_info(conn, session, NOW)
    assert info["price_lock_status"] == "expired"
    assert info["monthly_minor"] == current


def test_renewal_payment_notification_enqueues_entitlement_job(conn, locked_account):
    from sales_api import payments
    from sales_api.mock_gateway import MockGateway

    account_id, _ = locked_account
    session = _session(conn)
    view = storefront.create_renewal_order(
        conn, session, term_code="month", idempotency_key="sales06-payment", now=NOW,
    )
    order_no = view["order_no"]
    config = payments.PaymentConfig(pid="2001", key="sales06-test-key", api_base="https://pay.invalid/")
    gateway = MockGateway(config)
    client = payments.CilipayClient(config, transport=gateway.transport)
    attempt = storefront.start_payment_attempt(conn, session, order_no, "alipay", "127.0.0.1", client, NOW)
    params = gateway.build_success_notify(attempt["out_trade_no"])
    assert params is not None
    assert payments.handle_notify(conn, config, params, NOW)[0] == "success"
    assert payments.handle_notify(conn, config, params, NOW)[0] == "success"
    job, = conn.execute("SELECT * FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchall()
    assert job["account_id"] == account_id
    assert job["job_status"] == "PENDING"
    assert orders.get_order(conn, order_no)["payment_status"] == "PAID"
    assert conn.execute("SELECT 1 FROM provisioning_jobs WHERE order_id=?", (order_no,)).fetchone() is None
