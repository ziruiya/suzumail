"""凭据预置：PHC 格式、密码策略、一次性取用与销毁（契约 §E）。"""

from __future__ import annotations

import sqlite3

import pytest

from sales_api import credentials, orders, verification

from conftest import NOW

PASSWORD = "Buyer-Chosen-42!"


def _order(conn) -> str:
    customer = verification.create_customer(conn, NOW)
    return orders.create_order(
        conn,
        customer_id=customer,
        normalized_address="buyer01",
        plan_code="mail20",
        plan_version=1,
        duration_months=1,
        amount_minor=990,
        currency="CNY",
        quota_bytes=20_000_000_000,
        idempotency_key="cred-test-1",
        now=NOW,
    )


def test_phc_formats():
    phc = credentials.hash_password(PASSWORD, "argon2id")
    assert phc.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert credentials.algorithm_of(phc) == "argon2id"
    phc2 = credentials.hash_password(PASSWORD, "pbkdf2-sha256")
    assert phc2.startswith("$pbkdf2-sha256$i=600000$")
    assert credentials.algorithm_of(phc2) == "pbkdf2-sha256"
    # 同密码两次哈希盐不同
    assert credentials.hash_password(PASSWORD, "argon2id") != phc


def test_password_policy():
    with pytest.raises(credentials.PasswordPolicyError):
        credentials.hash_password("short")
    with pytest.raises(credentials.PasswordPolicyError):
        credentials.hash_password("x" * 129)
    with pytest.raises(credentials.PasswordPolicyError):
        credentials.hash_password("aaaaaaaaaaaa")
    with pytest.raises(credentials.PasswordPolicyError):
        credentials.hash_password("password1234")
    credentials.hash_password("Valid-Pass-123")  # 不抛即通过


def test_preset_lifecycle(conn):
    order_no = _order(conn)
    phc = credentials.hash_password(PASSWORD, "pbkdf2-sha256")
    credentials.store_preset(conn, order_no, phc, NOW)
    # 重复存入拒绝（防覆盖凭据）
    with pytest.raises(sqlite3.IntegrityError):
        credentials.store_preset(conn, order_no, phc, NOW)
    taken = credentials.take_preset_for_import(conn, order_no, NOW)
    assert taken == phc
    assert credentials.take_preset_for_import(conn, order_no, NOW) is None
    # 已取用未销毁时仍可对账读回（接管路径）
    assert credentials.peek_preset_hash(conn, order_no) == phc
    assert credentials.destroy_preset(conn, order_no, NOW) is True
    preset = credentials.get_preset(conn, order_no)
    assert preset["state"] == "DESTROYED"
    assert preset["phc_hash"] is None
    assert credentials.peek_preset_hash(conn, order_no) is None


def test_no_plaintext_anywhere(conn):
    order_no = _order(conn)
    phc = credentials.hash_password(PASSWORD, "argon2id")
    credentials.store_preset(conn, order_no, phc, NOW)
    rows = conn.execute("SELECT phc_hash FROM credential_presets").fetchall()
    assert all(PASSWORD not in (r["phc_hash"] or "") for r in rows)
