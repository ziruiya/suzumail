"""保留名（契约 §B）：七类清单落 reserved_names 表。

判定语义：精确匹配（exact）＋显式前缀规则（prefix）。首期只种 exact 行，
prefix 机制已实现但不种数据（见 README 口径）。禁止模糊包含匹配。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .db import utc_iso

# 七类保留名（契约 §B 原文逐个落表，一个不漏）
RESERVED_SEED: list[tuple[str, str]] = [
    # 管理及系统
    ("admin", "admin_system"),
    ("administrator", "admin_system"),
    ("root", "admin_system"),
    ("system", "admin_system"),
    ("sysadmin", "admin_system"),
    # 邮件基础设施
    ("postmaster", "mail_infra"),
    ("abuse", "mail_infra"),
    ("hostmaster", "mail_infra"),
    ("mailer-daemon", "mail_infra"),
    ("mail", "mail_infra"),
    ("smtp", "mail_infra"),
    ("imap", "mail_infra"),
    ("pop", "mail_infra"),
    ("inbound", "mail_infra"),
    ("outbound", "mail_infra"),
    # 网站技术
    ("webmaster", "web_tech"),
    ("www", "web_tech"),
    ("api", "web_tech"),
    ("security", "web_tech"),
    ("cert", "web_tech"),
    ("ssl", "web_tech"),
    ("autodiscover", "web_tech"),
    ("autoconfig", "web_tech"),
    # 商业客服
    ("support", "business_support"),
    ("help", "business_support"),
    ("helpdesk", "business_support"),
    ("sales", "business_support"),
    ("billing", "business_support"),
    ("service", "business_support"),
    ("contact", "business_support"),
    ("info", "business_support"),
    # 系统通知
    ("noreply", "system_notice"),
    ("no-reply", "system_notice"),
    ("notice", "system_notice"),
    ("notification", "system_notice"),
    ("notifications", "system_notice"),
    # 品牌保护
    ("suzumail", "brand"),
    ("suzu", "brand"),
    ("nopei", "brand"),
    ("official", "brand"),
    # 法务隐私
    ("legal", "legal_privacy"),
    ("privacy", "legal_privacy"),
    ("dpo", "legal_privacy"),
    ("compliance", "legal_privacy"),
    ("report", "legal_privacy"),
]


def seed_reserved(
    conn: sqlite3.Connection, now: datetime, created_by: str = "system"
) -> int:
    """幂等写入种子保留名，返回表内 exact 种子行总数。"""
    ts = utc_iso(now)
    conn.executemany(
        "INSERT OR IGNORE INTO reserved_names "
        "(normalized_name, match_type, category, reason, enabled, created_at, created_by) "
        "VALUES (?, 'exact', ?, 'contract:B reserved list', 1, ?, ?)",
        [(name, category, ts, created_by) for name, category in RESERVED_SEED],
    )
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM reserved_names WHERE match_type='exact'"
    ).fetchone()
    return int(row["c"])


def is_reserved(conn: sqlite3.Connection, normalized_name: str) -> bool:
    """精确命中启用的 exact 行，或命中启用的 prefix 行（前缀＝行内 normalized_name）。"""
    row = conn.execute(
        "SELECT 1 FROM reserved_names WHERE enabled=1 AND match_type='exact' "
        "AND normalized_name=? LIMIT 1",
        (normalized_name,),
    ).fetchone()
    if row is not None:
        return True
    for prow in conn.execute(
        "SELECT normalized_name FROM reserved_names WHERE enabled=1 AND match_type='prefix'"
    ):
        if normalized_name.startswith(prow["normalized_name"]):
            return True
    return False
