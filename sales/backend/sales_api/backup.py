"""备份与恢复防复活（SALES-07-E，契约 §H/备工 §3.4）。

- 快照：一律走 SQLite 在线 backup API 生成一致性副本，禁止裸拷
  .db 文件（WAL 未合并会丢数据）；快照旁落 manifest（文件 SHA-256
  ＋账本摘要），恢复前先验 manifest。
- 账本摘要：订单/退款/支付事件/订阅/账户五行数＋内容哈希，恢复
  后对账三件套（订单、资金、权益）以此为准。
- 恢复过滤（防已删账户复活）：恢复完成后必须跑
  verify_no_resurrection——墓碑（tombstones）里记录的已删账户若
  在 mail_accounts 中以非 DELETED 状态出现、或删除案件已确认
  执行（execution_state='CONFIRMED'）而账户仍非 DELETED，即判
  复活违规，恢复不得上线。本模块只交接入＋过滤实现与单元层
  验证；恢复演练实证归 SALES-08。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from .db import connect

LEDGER_TABLES = ("orders", "refunds", "payment_events", "subscriptions",
                 "mail_accounts")
# 各表稳定排序键（行转储哈希用）
_ORDER_KEYS = {
    "orders": "order_no",
    "refunds": "id",
    "payment_events": "id",
    "subscriptions": "id",
    "mail_accounts": "id",
}


def ledger_digest(conn) -> dict:
    """行数＋内容哈希（逐行 JSON 排序转储的 SHA-256 串联）。"""
    digest: dict[str, dict] = {}
    for table in LEDGER_TABLES:
        rows = conn.execute(
            f"SELECT * FROM {table} ORDER BY {_ORDER_KEYS[table]}"
        ).fetchall()
        hasher = hashlib.sha256()
        for row in rows:
            hasher.update(
                json.dumps(dict(row), ensure_ascii=False, sort_keys=True,
                           default=str).encode("utf-8"))
            hasher.update(b"\n")
        digest[table] = {"rows": len(rows), "sha256": hasher.hexdigest()}
    return digest


def create_snapshot(db_path: str | Path, dest_path: str | Path) -> dict:
    """在线一致性快照＋manifest。返回 manifest dict。"""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = connect(str(db_path))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    file_sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    check = connect(str(dest))
    try:
        digest = ledger_digest(check)
    finally:
        check.close()
    manifest = {
        "snapshot": str(dest),
        "sha256": file_sha,
        "bytes": dest.stat().st_size,
        "ledger": digest,
    }
    Path(str(dest) + ".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def verify_snapshot_file(dest_path: str | Path) -> bool:
    dest = Path(dest_path)
    manifest_path = Path(str(dest) + ".manifest.json")
    if not dest.exists() or not manifest_path.exists():
        return False
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return hashlib.sha256(dest.read_bytes()).hexdigest() == manifest["sha256"]


def find_resurrections(conn) -> list[dict]:
    """已删账户复活检查：返回违规清单（空＝干净）。"""
    violations: list[dict] = []
    rows = conn.execute(
        "SELECT a.id, a.normalized_address, a.status FROM mail_accounts a "
        "JOIN tombstones t ON t.former_account_id = a.id "
        "WHERE a.status <> 'DELETED'").fetchall()
    for row in rows:
        violations.append({
            "kind": "TOMBSTONED_ACCOUNT_ACTIVE",
            "account_id": row["id"],
            "address": row["normalized_address"],
            "status": row["status"],
        })
    rows = conn.execute(
        "SELECT a.id, a.normalized_address, a.status FROM mail_accounts a "
        "JOIN deletion_cases d ON d.account_id = a.id "
        "WHERE d.execution_state = 'CONFIRMED' AND a.status <> 'DELETED'"
    ).fetchall()
    for row in rows:
        violations.append({
            "kind": "DELETION_CONFIRMED_BUT_ACTIVE",
            "account_id": row["id"],
            "address": row["normalized_address"],
            "status": row["status"],
        })
    return violations


def verify_restore(conn, expected_ledger: dict | None = None) -> dict:
    """恢复后对账：复活检查＋（给了期望账本时）账本逐项比对。"""
    violations = find_resurrections(conn)
    ledger = ledger_digest(conn)
    ledger_mismatches: list[str] = []
    if expected_ledger is not None:
        for table, expected in expected_ledger.items():
            actual = ledger.get(table)
            if actual != expected:
                ledger_mismatches.append(table)
    return {
        "ok": not violations and not ledger_mismatches,
        "resurrections": violations,
        "ledger_mismatches": ledger_mismatches,
        "ledger": ledger,
    }
