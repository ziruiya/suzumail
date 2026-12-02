"""名字规范化/校验与保留名判定。"""

from __future__ import annotations

from sales_api.names import normalize_and_validate, normalize_name, validate_name
from sales_api.reserved import RESERVED_SEED, is_reserved


def test_normalize():
    assert normalize_name("  AbC ") == "abc"
    assert normalize_and_validate("A-1") == "a-1"
    assert normalize_and_validate("First Last") is None  # 内部空格非法


def test_valid_examples():
    for name in ["1", "abc", "a-1", "first.last", "a" * 32, "0-0"]:
        assert validate_name(name), name


def test_invalid_examples():
    for name in [
        "", "-abc", "abc-", ".abc", "abc.", "a..b", "a--b", "a.-b",
        "ab cd", "ab%63", "äbc", "a" * 33, "a_b", "a/b",
    ]:
        assert not validate_name(name), name


def test_reserved_seed_complete(conn):
    count = conn.execute(
        "SELECT COUNT(*) AS c FROM reserved_names WHERE match_type='exact'"
    ).fetchone()["c"]
    assert count == len(RESERVED_SEED) == 45


def test_reserved_exact_semantics(conn):
    for name in ["admin", "postmaster", "no-reply", "suzumail", "report", "inbound"]:
        assert is_reserved(conn, name), name
    # 精确匹配：admin1 / supportx 不因包含保留名而被保留
    assert not is_reserved(conn, "admin1")
    assert not is_reserved(conn, "supportx")
    assert not is_reserved(conn, "someone")
