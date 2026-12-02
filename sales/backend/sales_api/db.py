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


_TXN_STATE: dict[int, dict] = {}


def controlled_txn_active(conn: sqlite3.Connection) -> bool:
    """该连接是否正处于 immediate() 受控写事务内（供内部原语做准入校验）。"""
    return id(conn) in _TXN_STATE


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 事务：进时取写锁，出时提交、异常回滚。

    可重入（M-03-R1 共同事务）：内层调用只增减深度，使多个模块原语能由
    外层组合成一个共同事务统一提交/回滚。
    嵌套异常语义（M-03-R1-R1）：内层块抛异常即把整个事务标记 rollback-only
    ——即使外层捕获该异常，外层退出时也整体回滚并抛 RuntimeError，
    杜绝「吞掉内层失败、提交部分写入」。
    """
    key = id(conn)
    state = _TXN_STATE.get(key)
    if state is not None:
        state["depth"] += 1
        try:
            yield conn
        except BaseException:
            state["rollback_only"] = True
            raise
        finally:
            state["depth"] -= 1
        return
    conn.execute("BEGIN IMMEDIATE")
    state = {"depth": 1, "rollback_only": False}
    _TXN_STATE[key] = state
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        if state["rollback_only"]:
            conn.execute("ROLLBACK")
            raise RuntimeError("事务已被内层异常标记 rollback-only，整体回滚")
        conn.execute("COMMIT")
    finally:
        _TXN_STATE.pop(key, None)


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
