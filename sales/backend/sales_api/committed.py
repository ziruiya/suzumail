"""容量 committed 真实绑定（SALES-01 R4 裁决义务；契约 §E U-07）。

SALES-01 的 committed_quota_bytes 由调用方参数注入；mail_accounts 落地
后改由本模块从实算生成快照：

- committed_quota_bytes ＝ 基线（非销售既有账户配额，运营测量注入）
  ＋ 全部在册 mail_accounts 的 quota_bytes 之和；
- committed_generation ＝ **同一批被求和账户行**里 capacity_generation
  的最大值——代次与字节数永远来自同一次事务读到的同一行集，禁止拿
  旧字节数贴最新全局代次标签（R4 明示禁止的接线方式）；
- 交接与 mail_accounts 落行在开户 Saga 的同一事务内完成（见
  provisioning），故「代次 ≤ 快照代次的已交接预留」必然已被计入
  committed——snapshot_violations 提供该不变量的独立审计。

能力边界（GPT R1 专项纠正，不得过度保证）：snapshot_violations 只
核对「已纳入 committed 的交接账户在快照行集中是否缺失、其快照配额
与当前 mail_accounts 配额是否一致」，它**不能证明任意快照总额未被
篡改**，也不能发现从未纳入 committed 的账户。总额防篡改靠数据库
访问控制与备份完整性，不在本模块的保证范围内。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from . import capacity
from .db import immediate


@dataclass(frozen=True)
class CommittedSnapshot:
    committed_quota_bytes: int  # 基线＋销售账户合计（喂 AdmissionInputs）
    sales_quota_bytes: int
    baseline_quota_bytes: int
    committed_generation: int  # 被求和行集的 capacity_generation 最大值
    account_count: int
    observed_at: datetime


def committed_snapshot(
    conn: sqlite3.Connection,
    baseline_quota_bytes: int,
    now: datetime,
) -> CommittedSnapshot:
    """同事务读行集并同时得出字节数与代次（二者不可分开取）。"""
    if baseline_quota_bytes < 0:
        raise ValueError("基线配额不得为负")
    with immediate(conn):
        row = conn.execute(
            "SELECT COALESCE(SUM(quota_bytes), 0) AS total, COUNT(*) AS n, "
            "COALESCE(MAX(COALESCE(capacity_generation, 0)), 0) AS gen "
            "FROM mail_accounts WHERE status NOT IN ('DELETED')"
        ).fetchone()
    return CommittedSnapshot(
        committed_quota_bytes=baseline_quota_bytes + int(row["total"]),
        sales_quota_bytes=int(row["total"]),
        baseline_quota_bytes=baseline_quota_bytes,
        committed_generation=int(row["gen"]),
        account_count=int(row["n"]),
        observed_at=now,
    )


def snapshot_violations(
    conn: sqlite3.Connection, snapshot: CommittedSnapshot
) -> list[str]:
    """不变量审计：代次已被快照覆盖的已交接预留，其账户行必须存在。

    若有人把旧字节数贴上新代次（或行集与代次不一致），这里必然查出
    「代次已覆盖但账户行缺失/配额对不上」的违例。
    """
    violations: list[str] = []
    rows = conn.execute(
        "SELECT id, quota_bytes, handover_generation, handover_account_id "
        "FROM capacity_reservations WHERE status='HANDED_OVER' "
        "AND handover_generation IS NOT NULL AND handover_generation<=?",
        (snapshot.committed_generation,),
    ).fetchall()
    for row in rows:
        acct = conn.execute(
            "SELECT quota_bytes FROM mail_accounts WHERE id=?",
            (row["handover_account_id"],),
        ).fetchone()
        if acct is None:
            violations.append(
                f"预留 {row['id']} 交接代次 {row['handover_generation']} 已被"
                f"快照代次 {snapshot.committed_generation} 覆盖，但账户行缺失"
            )
        elif int(acct["quota_bytes"]) != int(row["quota_bytes"]):
            violations.append(
                f"预留 {row['id']} 配额 {row['quota_bytes']} 与账户行 "
                f"{acct['quota_bytes']} 不一致"
            )
    return violations


def admission_inputs(
    snapshot: CommittedSnapshot,
    *,
    host_ok: bool,
    backup_ok: bool | None,
    relay_ok: bool | None,
) -> capacity.AdmissionInputs:
    """把真实快照接进 SALES-01 的准入输入契约（代次随快照走）。"""
    return capacity.AdmissionInputs(
        committed_quota_bytes=snapshot.committed_quota_bytes,
        host_ok=host_ok,
        backup_ok=backup_ok,
        relay_ok=relay_ok,
        observed_at=snapshot.observed_at,
        committed_generation=snapshot.committed_generation,
    )
