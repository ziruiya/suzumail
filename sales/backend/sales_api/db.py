"""SQLite 连接与迁移运行器。

纪律：WAL 模式、foreign_keys 开、写事务由调用方用 immediate() 显式开启
（连接 isolation_level=None，即自动提交单语句，事务边界全在代码里）。
时间一律由调用方注入 timezone-aware 的 UTC datetime，本模块只做格式化。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def utc_iso(dt: datetime) -> str:
    """把 aware datetime 统一成 UTC ISO8601 文本存库。"""
    if dt.tzinfo is None:
        raise ValueError("datetime 必须带时区")
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_TXN_DEPTH: dict[int, int] = {}


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 事务：进时取写锁，出时提交、异常回滚。

    可重入（M-03-R1 共同事务）：已在事务内时内层调用只增减深度、不再
    BEGIN/COMMIT，使多个模块原语能由外层组合成一个共同事务统一提交/回滚。
    """
    key = id(conn)
    depth = _TXN_DEPTH.get(key, 0)
    if depth > 0:
        _TXN_DEPTH[key] = depth + 1
        try:
            yield conn
        finally:
            _TXN_DEPTH[key] = depth
        return
    conn.execute("BEGIN IMMEDIATE")
    _TXN_DEPTH[key] = 1
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
    finally:
        _TXN_DEPTH.pop(key, None)


def migrate(conn: sqlite3.Connection) -> list[str]:
    """按文件名顺序应用未用过的迁移，返回本次应用的版本号列表。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {
        row["version"]
        for row in conn.execute("SELECT version FROM schema_migrations")
    }
    done: list[str] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = path.stem
        if version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        # executescript 自带提交语义，不再外包显式事务；脚本失败则不记版本，下次重跑。
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, utc_iso(datetime.now(timezone.utc))),
        )
        done.append(version)
    return done
