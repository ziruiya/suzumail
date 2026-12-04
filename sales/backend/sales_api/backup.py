"""备份与恢复防复活（SALES-07-E，契约 §H/备工 §3.4）。

- 快照：一律走 SQLite 在线 backup API 生成一致性副本，禁止裸拷
  .db 文件（WAL 未合并会丢数据）；快照旁落 manifest（文件 SHA-256
  ＋账本摘要），恢复前先验 manifest。
- 账本摘要：订单/退款/支付事件/订阅/账户五行数＋内容哈希，恢复
  后对账三件套（订单、资金、权益）以此为准。
- 恢复过滤（防已删账户复活）：恢复完成后必须跑 verify_restore。
  R1 只查恢复副本**自身**的墓碑与删除案件——旧备份（删除之前
  生成）根本不含后来的墓碑，T1 备份→T2 删除→T3 恢复必漏检
  （R1 裁决 M-05）。R2 改为**独立权威删除记录**：删除完成时
  （lifecycle._confirm_deletion 唯一漏斗）同步登记到主库之外
  的单独 SQLite 文件（append-only，不随销售库备份/恢复流转，
  路径走部署 env SUZUMAIL_DELETION_AUTHORITY_PATH）；恢复校验
  按账户 ID＋所有权代次对账权威记录——权威记录缺失或不可读
  时 fail-closed，禁止恢复上线。副本自身墓碑检查保留为第二层。
  恢复演练实证归 SALES-08；本模块交权威记录＋过滤机制。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .db import connect

AUTHORITY_ENV = "SUZUMAIL_DELETION_AUTHORITY_PATH"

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


# ------------------------------------------------------- 权威删除记录（M-05）

_AUTHORITY_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS authoritative_deletions ("
    " account_id TEXT PRIMARY KEY,"
    " normalized_address TEXT NOT NULL,"
    " principal_id TEXT NOT NULL,"
    " ownership_epoch INTEGER NOT NULL,"
    " deleted_at TEXT NOT NULL,"
    " actor TEXT,"
    " deletion_case_id TEXT,"
    " recorded_at TEXT NOT NULL)"
)


def authority_path_from_env(env: dict | None = None) -> str | None:
    """权威删除记录文件路径（部署注入；未配返回 None）。"""
    env = os.environ if env is None else env
    return env.get(AUTHORITY_ENV) or None


def resolve_authority_path(conn=None, explicit=None) -> str | None:
    """权威删除记录路径的唯一解析顺序（R3 / M-05-R1）：显式参数
    → 部署 env → 销售库同目录的默认权威文件。解析不出返回 None，
    调用方必须 fail-closed（拒绝删除确认/拒绝恢复上线），不许
    跳过权威环节。默认文件与销售库同目录但独立成文件：快照只
    复制销售库本体，恢复旧快照不会把权威记录一并回滚。"""
    if explicit:
        return str(explicit)
    env_path = authority_path_from_env()
    if env_path:
        return env_path
    if conn is not None:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_file = row[2] if row is not None else None
        if db_file:
            return str(Path(db_file).with_name("deletion-authority.db"))
    return None


def initialize_authority(path: str | Path) -> None:
    """部署时一次性初始化权威账本（建文件＋表）。这是唯一合法的
    「空账本」来源：读取路径据此区分合法空账本与被替换/未初始化
    的文件（见 _authority_connect 的 create=False 分支）。"""
    conn = _authority_connect(path, create=True)
    conn.close()


def _authority_connect(path: str | Path, *, create: bool) -> sqlite3.Connection:
    p = Path(path)
    if not p.exists() and not create:
        raise FileNotFoundError(f"权威删除记录文件不存在: {p}")
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    if create:
        conn.execute(_AUTHORITY_SCHEMA)
    else:
        # R3 / M-05-R2：读取路径绝不自动建表——文件存在但没有权威
        # 表＝未初始化/被替换/损坏，与「合法初始化的空账本」（有
        # 表、零行）必须可区分；自动 CREATE TABLE IF NOT EXISTS
        # 会把被替换文件冒充成无删除记录的空账本。
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND "
            "name='authoritative_deletions'").fetchone()
        if row is None:
            conn.close()
            raise ValueError(
                f"权威删除记录文件未初始化或已被替换（无权威表）: {p}")
    return conn


def record_authoritative_deletion(
    path: str | Path, *, account_id: str, normalized_address: str,
    principal_id: str, ownership_epoch: int, deleted_at: str,
    actor: str | None, deletion_case_id: str | None = None,
) -> bool:
    """删除完成登记（append-only）：账户 ID 在权威记录中唯一，
    重复登记幂等返回 False。记录只增不改不删——它是恢复对账的
    独立权威，不随销售库快照流转。

    R4 / M05_AUTHORITY_WRITE_FAIL_CLOSED：追加与初始化严格
    分离——本函数只许向**已初始化**的账本追加（create=False）：
    文件缺失抛 FileNotFoundError、无权威表抛 ValueError，调用
    方（删除确认漏斗）据此 fail-closed 拒绝落定。绝不凭追加
    顺带重建账本：若原权威文件丢失/被替换后靠 create=True 悄
    悄建出只含新记录的空账本，此前全部删除历史无声消失、后续
    恢复核验还会把这个残缺账本当完整权威接受。账本的唯一合
    法诞生点是部署时显式 initialize_authority()。"""
    conn = _authority_connect(path, create=False)
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO authoritative_deletions (account_id, "
            "normalized_address, principal_id, ownership_epoch, "
            "deleted_at, actor, deletion_case_id, recorded_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?)",
            (account_id, normalized_address, principal_id,
             int(ownership_epoch), deleted_at, actor, deletion_case_id,
             datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def load_authoritative_deletions(path: str | Path) -> list[dict]:
    """读回全部权威删除记录；文件缺失/不可读直接抛错（调用方
    fail-closed），绝不以空集冒充「无删除记录」。"""
    conn = _authority_connect(path, create=False)
    try:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM authoritative_deletions "
            "ORDER BY deleted_at, account_id")]
    finally:
        conn.close()


def find_resurrections(conn, authority_records: list[dict] | None = None
                       ) -> list[dict]:
    """已删账户复活检查：返回违规清单（空＝干净）。

    第一层（权威记录，M-05）：权威记录中的账户 ID＋所有权代次
    若在恢复库中以非 DELETED 状态出现，即复活——与快照生成时间
    无关（旧快照正是要拦的对象）。第二层保留 R1 的副本自身墓碑
    与删除案件检查（纵深防御）。
    """
    violations: list[dict] = []
    if authority_records:
        for record in authority_records:
            row = conn.execute(
                "SELECT id, normalized_address, status, ownership_epoch "
                "FROM mail_accounts WHERE id=?",
                (record["account_id"],)).fetchone()
            if row is not None and row["status"] != "DELETED":
                violations.append({
                    "kind": "AUTHORITY_DELETED_ACCOUNT_ACTIVE",
                    "account_id": row["id"],
                    "address": row["normalized_address"],
                    "status": row["status"],
                    "ownership_epoch": row["ownership_epoch"],
                    "authority_deleted_at": record["deleted_at"],
                })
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


def apply_restore_filter(conn, authority_path: str | Path, now) -> list[dict]:
    """恢复过滤执行：把权威记录命中的复活账户在恢复库内中和
    （状态置 DELETED＋补墓碑，防名复用闸门误放），返回处理清单。
    权威记录不可读时抛错——过滤不得在无权威时执行。

    R3 / M-05-R3：过滤只证明销售侧状态已中和，**不证明**远端
    Stalwart 旧主体及数据已清除——墓碑的 purged_at /
    purge_verified_at 因此保持 NULL（未证明不许填），远端清除
    验证与恢复演练归 SALES-08，上线判定不得以本过滤结果冒充
    清除证据。"""
    from .db import immediate, utc_iso

    records = load_authoritative_deletions(authority_path)
    handled: list[dict] = []
    ts = utc_iso(now)
    with immediate(conn):
        for record in records:
            row = conn.execute(
                "SELECT id, normalized_address, status FROM mail_accounts "
                "WHERE id=? AND status<>'DELETED'",
                (record["account_id"],)).fetchone()
            if row is None:
                continue
            conn.execute(
                "UPDATE mail_accounts SET status='DELETED', "
                "updated_at=? WHERE id=?", (ts, record["account_id"]))
            conn.execute(
                "INSERT OR IGNORE INTO tombstones (id, "
                "normalized_address, former_account_id, "
                "former_principal_id, ownership_epoch, deleted_at, "
                "reason_code, reuse_allowed, purged_at, "
                "purge_verified_at, release_approved_at, "
                "deletion_case_id, operator) VALUES (?, ?, ?, ?, ?, "
                "?, 'RESTORE_FILTER_AUTHORITY', 0, NULL, NULL, NULL, "
                "?, ?)",
                (uuid.uuid4().hex, record["normalized_address"],
                 record["account_id"], record["principal_id"],
                 int(record["ownership_epoch"]), record["deleted_at"],
                 record["deletion_case_id"], record["actor"]))
            handled.append({
                "account_id": record["account_id"],
                "address": record["normalized_address"],
                "action": "NEUTRALIZED_TO_DELETED",
                "purge_proven": False,
            })
    return handled


def verify_restore(conn, expected_ledger: dict | None = None, *,
                   authority_path: str | Path | None = None) -> dict:
    """恢复后对账：复活检查＋（给了期望账本时）账本逐项比对。

    R3 / M-05-R1：权威记录是**无条件必查项**——路径按
    resolve_authority_path 解析（显式→env→恢复库同目录默认），
    解析不出、文件缺失/未初始化/不可读一律 authority_error 非空
    且 ok=False（fail-closed，禁止上线）；R2 的「不传路径即跳过
    权威核验、仍可 ok=True」后门已封闭。

    R4 / M05_UNPROVEN_PURGE_GATE：ok 还须无未证明清除记录
    （墓碑 purged_at / purge_verified_at 任一为 NULL）——见
    下方 unproven_purges 计算处。"""
    resolved = resolve_authority_path(conn, authority_path)
    authority_records = None
    authority_error = None
    if resolved is None:
        authority_error = (
            "AUTHORITY_PATH_UNRESOLVED：权威删除记录路径不可解析"
            "（未传参、env 未配置、恢复库无文件路径）")
    else:
        try:
            authority_records = load_authoritative_deletions(resolved)
        except Exception as exc:  # 缺失/损坏/未初始化/不可读一律 fail-closed
            authority_error = f"{type(exc).__name__}: {exc}"
    violations = find_resurrections(conn, authority_records)
    ledger = ledger_digest(conn)
    ledger_mismatches: list[str] = []
    if expected_ledger is not None:
        for table, expected in expected_ledger.items():
            actual = ledger.get(table)
            if actual != expected:
                ledger_mismatches.append(table)
    # R4 / M05_UNPROVEN_PURGE_GATE：未证明清除是上线硬门——墓碑
    # 的 purged_at / purge_verified_at 任一为 NULL，即该删除的
    # 远端清除未经证明（恢复过滤中和出的墓碑恒属此类：它只证
    # 明销售侧状态已中和）。这类记录存在时，局部核验（复活、
    # 账本、权威）全过也不许返回 ok——ok 是「足以授权恢复上
    # 线」的结论，未证明清除不得搭便车过门。明细逐条列入
    # unproven_purges 供运营按 SALES-08 演练口径逐项取证。
    unproven_purges = [
        {
            "account_id": row["former_account_id"],
            "address": row["normalized_address"],
            "ownership_epoch": row["ownership_epoch"],
            "reason_code": row["reason_code"],
        }
        for row in conn.execute(
            "SELECT former_account_id, normalized_address, "
            "ownership_epoch, reason_code FROM tombstones WHERE "
            "purged_at IS NULL OR purge_verified_at IS NULL "
            "ORDER BY normalized_address, ownership_epoch")
    ]
    return {
        "ok": not violations and not ledger_mismatches
              and authority_error is None and not unproven_purges,
        "resurrections": violations,
        "ledger_mismatches": ledger_mismatches,
        "ledger": ledger,
        "authority_records": (
            None if authority_records is None else len(authority_records)),
        "authority_error": authority_error,
        "unproven_purges": unproven_purges,
    }
