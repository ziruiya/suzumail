"""容量准入闸门（契约 §E 的 U-07；R1 返工 M-03/M-07；R2 返工 M-03-R1/M-07-R1）。

失败关闭：销售开关缺失/非 true、既有承诺未知、备份不足、中继不可确认、
宿主不健康、容量输入过期——任一成立即拒绝准入。首次初始化与版本升级
（迁移 0003）都强制销售默认关闭，须运营显式开启。
输入契约（M-07-R1）：全部外部输入打包为 AdmissionInputs 并带 observed_at，
超过 INPUTS_MAX_AGE_SECONDS 的观察结果一律视为失效拒绝；磁盘停售百分比
硬顶 80%（冻结上限，配置写更高也不突破）。
原子准入（M-03）：admit_and_reserve 在同一 BEGIN IMMEDIATE 事务内重算并
写入预留；无准入的预留写入只剩内部原语 _insert_reservation（须在调用方
事务内使用），没有可独立调用的公开入口。db.immediate() 可重入，
create_claim＋admit_and_reserve 可由外层包成共同事务统一提交/回滚。
交接（M-07-R1/R1-R1）：已付预留经 handover_paid_reservation 交给账户后
状态转 HANDED_OVER 并 stamp 交接代次；在 committed 快照代次覆盖其交接
代次前继续在预留侧计数（宁双计不漏计），确认后改由 committed 侧记账。
已付容量释放须基于实际资金补偿裁决（compensation_approved）。
quota_bytes 按字节精确记账，必须为正整数。
"""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .db import immediate, utc_iso

DEFAULT_PLAN_CODE = "mail20"
DEFAULT_PLAN_QUOTA_BYTES = 20_000_000_000  # 20GB 的字节精确定义（见 README 对账说明）

DISK_STOP_HARD_CAP_PERCENT = 80
INPUTS_MAX_AGE_SECONDS = 300
INPUTS_FUTURE_SKEW_SECONDS = 60

REASON_OK = "OK"
REASON_SALES_DISABLED = "SALES_DISABLED"
REASON_HOST_NOT_OK = "HOST_NOT_OK"
REASON_DISK_THRESHOLD = "DISK_THRESHOLD"
REASON_COMMITTED_UNKNOWN = "COMMITTED_UNKNOWN"
REASON_BACKUP_INSUFFICIENT = "BACKUP_INSUFFICIENT"
REASON_RELAY_UNCONFIRMED = "RELAY_UNCONFIRMED"
REASON_INVALID_QUOTA = "INVALID_QUOTA"
REASON_INPUTS_STALE = "INPUTS_STALE"


class DiskProbe(Protocol):
    def total_bytes(self) -> int: ...

    def used_bytes(self) -> int: ...


class OsDiskProbe:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)

    def total_bytes(self) -> int:
        return shutil.disk_usage(self.path).total

    def used_bytes(self) -> int:
        return shutil.disk_usage(self.path).used


@dataclass(frozen=True)
class AdmissionInputs:
    """容量准入的外部输入契约：数值＋观察时间，缺一不可（M-07-R1）。

    committed_generation（M-07-R1-R1）：committed 快照采集时的交接代次。
    已交接预留只在快照代次已覆盖其交接代次时才停止在预留侧计数；
    代次未知（None）时一律继续计数（允许双计、绝不漏计）。
    """

    committed_quota_bytes: int | None
    host_ok: bool
    backup_ok: bool | None
    relay_ok: bool | None
    observed_at: datetime | None
    committed_generation: int | None = None


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reason: str
    projected_used_bytes: int
    limit_bytes: int


def seed_capacity_config(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO capacity_config (key, value) VALUES (?, ?)",
        # 首次初始化销售默认关闭，运营核完容量/备份/中继后显式开启
        [("sales_enabled", "false"), ("disk_stop_percent", "80")],
    )


def seed_plan(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO plans (code, version, quota_bytes, enabled) "
        "VALUES (?, 1, ?, 1)",
        (DEFAULT_PLAN_CODE, DEFAULT_PLAN_QUOTA_BYTES),
    )


def get_config(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM capacity_config WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row is not None else None


def set_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO capacity_config (key, value) VALUES (?, ?)",
        (key, value),
    )


def active_reserved_quota(
    conn: sqlite3.Connection, committed_generation: int | None = None
) -> int:
    """在册预留配额：RESERVED＋PAID 全计；HANDED_OVER 按交接代次确认计。

    已交接行在其交接代次已被 committed 快照覆盖（快照代次 >= 交接代次）
    前继续计数（M-07-R1-R1 防漏计窗口）；RELEASED 不计。
    """
    total = 0
    rows = conn.execute(
        "SELECT quota_bytes, status, handover_generation FROM capacity_reservations "
        "WHERE status IN ('RESERVED', 'PAID', 'HANDED_OVER')"
    ).fetchall()
    for row in rows:
        if row["status"] in ("RESERVED", "PAID"):
            total += int(row["quota_bytes"])
        elif (
            committed_generation is None
            or row["handover_generation"] is None
            or int(row["handover_generation"]) > committed_generation
        ):
            total += int(row["quota_bytes"])
    return total


def _decide(
    conn: sqlite3.Connection,
    new_quota_bytes: int,
    disk: DiskProbe,
    inputs: AdmissionInputs,
    now: datetime,
) -> AdmissionResult:
    """准入判定本体（预览与原子入口共用）。任一必要输入缺失/过期/未知即拒绝。"""
    total = disk.total_bytes()
    configured = int(get_config(conn, "disk_stop_percent") or "80")
    stop_percent = min(configured, DISK_STOP_HARD_CAP_PERCENT)  # 冻结上限不可突破
    limit = total * stop_percent // 100
    committed = inputs.committed_quota_bytes or 0
    projected = (
        disk.used_bytes()
        + committed
        + active_reserved_quota(conn, inputs.committed_generation)
        + new_quota_bytes
    )
    if not isinstance(new_quota_bytes, int) or new_quota_bytes <= 0:
        return AdmissionResult(False, REASON_INVALID_QUOTA, projected, limit)
    if inputs.observed_at is None:
        return AdmissionResult(False, REASON_INPUTS_STALE, projected, limit)
    age = (now - inputs.observed_at).total_seconds()
    if age > INPUTS_MAX_AGE_SECONDS or age < -INPUTS_FUTURE_SKEW_SECONDS:
        return AdmissionResult(False, REASON_INPUTS_STALE, projected, limit)
    if get_config(conn, "sales_enabled") != "true":
        return AdmissionResult(False, REASON_SALES_DISABLED, projected, limit)
    if not inputs.host_ok:
        return AdmissionResult(False, REASON_HOST_NOT_OK, projected, limit)
    if inputs.committed_quota_bytes is None or inputs.committed_quota_bytes < 0:
        return AdmissionResult(False, REASON_COMMITTED_UNKNOWN, projected, limit)
    if inputs.backup_ok is not True:
        return AdmissionResult(False, REASON_BACKUP_INSUFFICIENT, projected, limit)
    if inputs.relay_ok is not True:
        return AdmissionResult(False, REASON_RELAY_UNCONFIRMED, projected, limit)
    if projected > limit:
        return AdmissionResult(False, REASON_DISK_THRESHOLD, projected, limit)
    return AdmissionResult(True, REASON_OK, projected, limit)


def admission_check(
    conn: sqlite3.Connection,
    new_quota_bytes: int,
    disk: DiskProbe,
    inputs: AdmissionInputs,
    now: datetime,
) -> AdmissionResult:
    """只读预览（不落预留）。正式下单必须走 admit_and_reserve 原子入口。"""
    return _decide(conn, new_quota_bytes, disk, inputs, now)


def _insert_reservation(
    conn: sqlite3.Connection,
    normalized_address: str,
    quota_bytes: int,
    now: datetime,
    order_id: str | None = None,
) -> str:
    """预留写入原语（内部）：必须在受控写事务内调用，不做准入判定。

    没有公开的无准入预留入口（M-03-R1）；事务外直调直接拒绝、不落库
    （M-03-R1-R1：不依赖下划线命名约定，做实际检查）。
    外部只能经 admit_and_reserve（其自身开启受控事务）。
    """
    from .db import controlled_txn_active

    if not controlled_txn_active(conn):
        raise RuntimeError("_insert_reservation 只能在 immediate() 受控写事务内调用")
    if not isinstance(quota_bytes, int) or quota_bytes <= 0:
        raise ValueError("quota_bytes 必须为正整数")
    rid = uuid.uuid4().hex
    ts = utc_iso(now)
    conn.execute(
        "INSERT INTO capacity_reservations (id, normalized_address, order_id, "
        "quota_bytes, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'RESERVED', ?, ?)",
        (rid, normalized_address, order_id, quota_bytes, ts, ts),
    )
    return rid


def admit_and_reserve(
    conn: sqlite3.Connection,
    normalized_address: str,
    quota_bytes: int,
    disk: DiskProbe,
    inputs: AdmissionInputs,
    now: datetime,
    order_id: str | None = None,
) -> tuple[AdmissionResult, str | None]:
    """原子准入＋预留：同一写事务内重算容量并写入 capacity_reservations。

    并发请求被写锁串行化，后到者看到先到者的预留，杜绝超售。
    可与 claims.create_claim 由外层 immediate() 组成共同事务（可重入）。
    返回 (判定, 预留 id 或 None)。
    """
    with immediate(conn):
        result = _decide(conn, quota_bytes, disk, inputs, now)
        if not result.admitted:
            return result, None
        rid = _insert_reservation(conn, normalized_address, quota_bytes, now, order_id)
    return result, rid


def mark_paid_capacity(conn: sqlite3.Connection, reservation_id: str, now: datetime) -> bool:
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='PAID', updated_at=? "
            "WHERE id=? AND status='RESERVED'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1


def handover_paid_reservation(
    conn: sqlite3.Connection,
    reservation_id: str,
    account_id: str,
    now: datetime,
) -> bool:
    """已付预留交接给已开通账户：状态转 HANDED_OVER 并记账户引用与交接代次。

    交接后该行在「committed 快照代次覆盖其交接代次」前继续在预留侧计数
    （M-07-R1-R1：防交接与新观察之间的漏计窗口，宁双计不漏计）；快照
    证明已包含后改由 committed_quota_bytes 一侧记账。
    """
    with immediate(conn):
        generation = int(get_config(conn, "handover_generation") or "0") + 1
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='HANDED_OVER', "
            "handover_account_id=?, handover_generation=?, updated_at=? "
            "WHERE id=? AND status='PAID'",
            (account_id, generation, utc_iso(now), reservation_id),
        )
        if cur.rowcount == 1:
            # 代次只随成功交接递增（被拒尝试不推进，避免代次空转）
            set_config(conn, "handover_generation", str(generation))
    return cur.rowcount == 1


def release_capacity(conn: sqlite3.Connection, reservation_id: str, now: datetime) -> bool:
    """普通释放：只许 RESERVED；PAID 拒绝（须走 release_paid_capacity 裁决路径）。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
            "WHERE id=? AND status='RESERVED'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1


def release_paid_capacity(
    conn: sqlite3.Connection,
    reservation_id: str,
    now: datetime,
    compensation_approved: bool,
) -> bool:
    """已付容量释放：compensation_approved 必须是已落记录的实际资金补偿
    裁决（退款/补偿流程的裁决结果），不是界面开关；False 一律拒绝。"""
    if not compensation_approved:
        return False
    with immediate(conn):
        cur = conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
            "WHERE id=? AND status='PAID'",
            (utc_iso(now), reservation_id),
        )
    return cur.rowcount == 1


# ---------------------------------------------------------------------------
# COMM-CAP-01：删除确认驱动的 HANDED_OVER 终结路径（第三条释放路径）。
#
# 与既有两条路径按状态严格分工：RESERVED→release_capacity（普通释放）、
# PAID→release_paid_capacity（资金补偿裁决释放）、HANDED_OVER→本原语
# （账户删除已确认这一生命周期事实驱动的释放）。释放的因果不是资金
# 补偿，不产生、不引用任何退款/补偿记录。
#
# CAP-D01：本原语自带状态硬门——在受控事务内实际核验账户、删除案件
# 与墓碑之间的全绑定关系，不依赖调用位置保证安全；调用方传入的
# source 字符串只作审计留痕，绝不作为绕过校验的依据。
# ---------------------------------------------------------------------------

RELEASE_EVENT_TYPE = "CAPACITY_HANDOVER_RELEASED_ON_DELETION"


class HandoverReleaseError(RuntimeError):
    """HANDED_OVER 删除确认释放的证据门拒绝（fail-closed）。"""


def release_handed_over_for_deleted_account(
    conn: sqlite3.Connection,
    account_id: str,
    now: datetime,
    *,
    actor: str,
    deletion_case_id: str,
    source: str,
) -> list[str]:
    """终结已确认删除账户的全部 HANDED_OVER 预留，返回实际终结的预留 ID。

    硬门（任一不过即抛 HandoverReleaseError、整事务回滚）：
    - 账户存在且 status='DELETED'；
    - deletion_case_id 属于该账户且 status='EXECUTED'、
      execution_state='CONFIRMED'、purge_verified_at 在位，且案件的
      stalwart_principal_id 与账户一致；
    - tombstone 绑定原账户（former_account_id）、原 principal
      （former_principal_id）、同一 ownership_epoch、同一删除案件
      （deletion_case_id），且 purged_at 与 purge_verified_at 均在位
      ——恢复过滤（backup.apply_restore_filter）中和出的墓碑这两列
      恒为 NULL，天然被本门拒绝，不得作为释放依据（CAP-D02）。

    幂等：守卫 UPDATE 只命中仍为 HANDED_OVER 的行；已终结过时返回
    空列表且不重复写审计。账户无 HANDED_OVER 预留时返回空列表，
    删除确认照常完成（释放是删除确认的附带收敛，不是前置条件）。
    """
    from .remote_ops import audit

    released: list[str] = []
    with immediate(conn):
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?", (account_id,)
        ).fetchone()
        if account is None:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_ACCOUNT_NOT_FOUND: {account_id}")
        if account["status"] != "DELETED":
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_ACCOUNT_NOT_DELETED: {account_id} "
                f"status={account['status']}")
        case = conn.execute(
            "SELECT * FROM deletion_cases WHERE id=? AND account_id=?",
            (deletion_case_id, account_id),
        ).fetchone()
        if case is None:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_CASE_NOT_FOUND: case={deletion_case_id} "
                f"account={account_id}")
        if case["status"] != "EXECUTED" or case["execution_state"] != "CONFIRMED":
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_CASE_NOT_CONFIRMED: case={deletion_case_id} "
                f"status={case['status']} execution_state={case['execution_state']}")
        if not case["purge_verified_at"]:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_CASE_PURGE_UNVERIFIED: case={deletion_case_id}")
        if case["stalwart_principal_id"] != account["stalwart_principal_id"]:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_PRINCIPAL_MISMATCH: case={deletion_case_id}")
        tomb = conn.execute(
            "SELECT * FROM tombstones WHERE former_account_id=?",
            (account_id,),
        ).fetchone()
        if tomb is None:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_TOMBSTONE_MISSING: {account_id}")
        if tomb["former_principal_id"] != account["stalwart_principal_id"]:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_TOMBSTONE_PRINCIPAL_MISMATCH: {account_id}")
        if int(tomb["ownership_epoch"]) != int(account["ownership_epoch"]):
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_TOMBSTONE_EPOCH_MISMATCH: {account_id}")
        if tomb["deletion_case_id"] != deletion_case_id:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_TOMBSTONE_CASE_MISMATCH: {account_id}")
        if not tomb["purged_at"] or not tomb["purge_verified_at"]:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_TOMBSTONE_PURGE_UNVERIFIED: {account_id}")
        # 同地址存在未绑定账户的 HANDED_OVER 异常行（handover_account_id
        # 为空）时不许静默放过未知形态：抛错回滚、告警待人工处置。
        orphan = conn.execute(
            "SELECT COUNT(*) AS n FROM capacity_reservations "
            "WHERE status='HANDED_OVER' AND normalized_address=? "
            "AND (handover_account_id IS NULL OR handover_account_id='')",
            (account["normalized_address"],),
        ).fetchone()
        if int(orphan["n"]) > 0:
            raise HandoverReleaseError(
                f"HANDOVER_RELEASE_ORPHAN_RESERVATION: "
                f"address={account['normalized_address']} count={orphan['n']}")
        rows = conn.execute(
            "SELECT * FROM capacity_reservations "
            "WHERE handover_account_id=? AND status='HANDED_OVER' ORDER BY id",
            (account_id,),
        ).fetchall()
        ts = utc_iso(now)
        for row in rows:
            cur = conn.execute(
                "UPDATE capacity_reservations SET status='RELEASED', updated_at=? "
                "WHERE id=? AND status='HANDED_OVER' AND handover_account_id=?",
                (ts, row["id"], account_id),
            )
            if cur.rowcount != 1:
                continue
            audit(conn, actor, RELEASE_EVENT_TYPE, row["id"], {
                "account_id": account_id,
                "deletion_case_id": deletion_case_id,
                "handover_generation": row["handover_generation"],
                "quota_bytes": row["quota_bytes"],
                "order_id": row["order_id"],
                "reason_code": "ACCOUNT_DELETION_CONFIRMED",
                "source": source,
            }, now)
            released.append(row["id"])
    return released
