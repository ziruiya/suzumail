"""凭据预置（契约 §E-01 路线 ②：密码哈希导入）。

下单时只在售卖库保存强盐哈希（PHC 字符串），付款确认后由开户 Saga 把
哈希原样导入 Stalwart 建户（Stalwart 的 is_password_hash 分支原样存入、
验密走其多算法路径）；导入成功即销毁售卖侧预置（Stalwart 哈希机制是
唯一正式凭据体系，售卖库不长期持有凭据材料）。
明文密码只在请求内存中短暂存在：不落库、不进日志、不进审计 detail。

预置生命周期（M-05）：每条预置带 expires_at（创建＋48 小时）。
未付款/已关闭订单的预置到期即销毁；已付款且开户任务未终结的预置在
任务恢复期受限保留（硬顶 7 天，到顶强制销毁并告警——任务届时应已进
人工核实）；迟到付款时预置已销毁的，不恢复旧哈希，订单转人工核实
走已验证恢复邮箱的重新设密流程（SALES-05 落地，本批只留接口口径）。
销毁是数据库逻辑清除（phc_hash 置 NULL）；SQLite WAL 与历史备份中
的物理残留按备份保留期自然淘汰，不在本模块承诺范围内。

算法：Argon2id 优先（SALES-02 活体往返实证）；PBKDF2-SHA256 为已实证
的回归基线（SALES-00 T4）。密码策略（§E）：12–128 字符、拒绝常见弱
密码、禁静默截断（超长直接拒绝）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta

from argon2.low_level import Type, hash_secret_raw

from .db import immediate, parse_iso, utc_iso

PRESET_TTL_SECONDS = 48 * 3600  # 预置有效期：下单后 48 小时
PRESET_HARD_CAP_SECONDS = 7 * 24 * 3600  # 已付恢复期保留硬顶：7 天

MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 128

ARGON2_TIME_COST = 3
ARGON2_MEMORY_KIB = 65536  # 64 MiB
ARGON2_PARALLELISM = 4
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

PBKDF2_ITERATIONS = 600_000
PBKDF2_SALT_LEN = 16

# 常见弱密码拒绝表（最小集；正式词表扩充归运营维护，不作唯一防线）
_COMMON_WEAK = {
    "password1234", "password12345", "123456789012", "qwertyuiop12",
    "letmein12345", "iloveyou1234", "admin1234567", "welcome12345",
    "changeme1234", "suzumail1234", "nopei1234567", "mail12345678",
}


class PasswordPolicyError(ValueError):
    pass


def validate_password(password: str) -> None:
    """策略校验：长度 12–128、非全同字符、非全空白、不在弱密码表。

    两遍一致由调用方（下单入口）比对后传入；此处只验单条强度。
    """
    if not isinstance(password, str):
        raise PasswordPolicyError("密码类型非法")
    if len(password) < MIN_PASSWORD_LEN:
        raise PasswordPolicyError("密码至少 12 个字符")
    if len(password) > MAX_PASSWORD_LEN:
        raise PasswordPolicyError("密码超过 128 个字符（拒绝静默截断）")
    if password.strip() == "":
        raise PasswordPolicyError("密码不得全为空白")
    if len(set(password)) == 1:
        raise PasswordPolicyError("密码不得为同一字符重复")
    if password.lower() in _COMMON_WEAK:
        raise PasswordPolicyError("密码过于常见")


def _b64_nopad(data: bytes) -> str:
    return base64.b64encode(data).decode().rstrip("=")


def hash_password_argon2id(password: str) -> str:
    """生成 Argon2id PHC 字符串（$argon2id$v=19$m=..,t=..,p=..$salt$hash）。"""
    salt = secrets.token_bytes(ARGON2_SALT_LEN)
    raw = hash_secret_raw(
        password.encode("utf-8"),
        salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_KIB,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        type=Type.ID,
    )
    return (
        f"$argon2id$v=19$m={ARGON2_MEMORY_KIB},t={ARGON2_TIME_COST},"
        f"p={ARGON2_PARALLELISM}${_b64_nopad(salt)}${_b64_nopad(raw)}"
    )


def hash_password_pbkdf2(password: str) -> str:
    """生成 PBKDF2-SHA256 PHC 字符串（$pbkdf2-sha256$i=..$salt$hash）。"""
    salt = secrets.token_bytes(PBKDF2_SALT_LEN)
    raw = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"$pbkdf2-sha256$i={PBKDF2_ITERATIONS}${_b64_nopad(salt)}${_b64_nopad(raw)}"


def hash_password(password: str, algorithm: str = "argon2id") -> str:
    validate_password(password)
    if algorithm == "argon2id":
        return hash_password_argon2id(password)
    if algorithm == "pbkdf2-sha256":
        return hash_password_pbkdf2(password)
    raise ValueError(f"未知哈希算法：{algorithm}")


def algorithm_of(phc: str) -> str:
    if phc.startswith("$argon2id$"):
        return "argon2id"
    if phc.startswith("$pbkdf2-sha256$"):
        return "pbkdf2-sha256"
    raise ValueError("不是受支持的 PHC 哈希")


# ---- 预置存取（credential_presets） ----


def store_preset(
    conn: sqlite3.Connection, order_id: str, phc_hash: str, now: datetime
) -> None:
    """下单时存预置哈希：一单一预置，重复存入直接报错（防覆盖凭据）。"""
    algo = algorithm_of(phc_hash)
    with immediate(conn):
        conn.execute(
            "INSERT INTO credential_presets (order_id, phc_hash, algorithm, state, "
            "created_at, expires_at) VALUES (?, ?, ?, 'STORED', ?, ?)",
            (
                order_id,
                phc_hash,
                algo,
                utc_iso(now),
                utc_iso(now + timedelta(seconds=PRESET_TTL_SECONDS)),
            ),
        )


def get_preset(conn: sqlite3.Connection, order_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM credential_presets WHERE order_id=?", (order_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def take_preset_for_import(
    conn: sqlite3.Connection, order_id: str, now: datetime
) -> str | None:
    """Saga 建户步取用预置：STORED → CONSUMED 并返回哈希；已取用返回 None。

    一次性取用保证重试/并发不会把同一预置导入两个主体；导入后由
    destroy_preset 在账户验证通过时抹除哈希本体。
    """
    with immediate(conn):
        row = conn.execute(
            "SELECT phc_hash, state FROM credential_presets WHERE order_id=?",
            (order_id,),
        ).fetchone()
        if row is None or row["state"] != "STORED" or row["phc_hash"] is None:
            return None
        conn.execute(
            "UPDATE credential_presets SET state='CONSUMED', consumed_at=? "
            "WHERE order_id=?",
            (utc_iso(now), order_id),
        )
        return str(row["phc_hash"])


def peek_preset_hash(conn: sqlite3.Connection, order_id: str) -> str | None:
    """对账接管用：读回已 CONSUMED 预置的哈希（销毁前有效），不改状态。"""
    row = conn.execute(
        "SELECT phc_hash FROM credential_presets WHERE order_id=?", (order_id,)
    ).fetchone()
    return str(row["phc_hash"]) if row is not None and row["phc_hash"] else None


def destroy_preset(conn: sqlite3.Connection, order_id: str, now: datetime) -> bool:
    """导入并验证成功后销毁：哈希本体置 NULL，只留算法与时间审计痕。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE credential_presets SET phc_hash=NULL, state='DESTROYED', "
            "destroyed_at=? WHERE order_id=? AND state='CONSUMED'",
            (utc_iso(now), order_id),
        )
    return cur.rowcount == 1


def destroy_preset_any(conn: sqlite3.Connection, order_id: str, now: datetime) -> bool:
    """异常路径销毁（订单取消/过期清扫）：STORED/CONSUMED 均可销毁。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE credential_presets SET phc_hash=NULL, state='DESTROYED', "
            "destroyed_at=? WHERE order_id=? AND state IN ('STORED', 'CONSUMED')",
            (utc_iso(now), order_id),
        )
    return cur.rowcount == 1


def expire_presets(conn: sqlite3.Connection, now: datetime) -> int:
    """预置到期清扫（M-05/M-05-R1）：逐条原子决策＋销毁＋审计。

    语义分层（必须区分）：
    - expires_at（创建＋48 小时）是**新导入截止**：过期后 Saga 建户步
      以 CREDENTIAL_PRESET_EXPIRED 拒绝导入，不再使用该材料开户；
    - 48 小时至 7 天的保留仅是**恢复材料保留**：供运营核对与后续
      重新设密（SALES-05）决策，不是可导入窗口；
    - 7 天硬顶以 created_at 起算，无条件销毁，不因任务未终结延长。

    决策规则（每条在自己的写事务内重读预置/订单/任务的当前状态后
    判定，杜绝「清扫按旧状态销毁刚付款订单材料」的竞态）：
    - 未付款或订单已关闭：到期即销毁；
    - 已付款但开户任务已终结：销毁（成功路径本应已销毁，这里兜底）；
    - 已付款且任务未终结：保留至 7 天硬顶，硬顶到期强制销毁＋告警
      审计。expires_at 为 NULL 的历史行按 created_at＋48 小时视为
      到期日（迁移 0007 已补齐，此为兜底口径）。
    返回本次销毁条数。
    """
    destroyed = 0
    candidates = conn.execute(
        "SELECT order_id FROM credential_presets WHERE state IN ('STORED', 'CONSUMED')"
    ).fetchall()
    for ref in candidates:
        order_id = ref["order_id"]
        with immediate(conn):
            row = conn.execute(
                "SELECT * FROM credential_presets WHERE order_id=?", (order_id,)
            ).fetchone()
            if row is None or row["state"] not in ("STORED", "CONSUMED"):
                continue
            expires_at = row["expires_at"]
            if expires_at is None:
                expires_at = utc_iso(
                    parse_iso(row["created_at"])
                    + timedelta(seconds=PRESET_TTL_SECONDS)
                )
            if parse_iso(expires_at) > now:
                continue
            order = conn.execute(
                "SELECT payment_status, order_status FROM orders WHERE order_no=?",
                (order_id,),
            ).fetchone()
            job = conn.execute(
                "SELECT job_status FROM provisioning_jobs WHERE order_id=?",
                (order_id,),
            ).fetchone()
            age = (now - parse_iso(row["created_at"])).total_seconds()
            paid = order is not None and order["payment_status"] == "PAID"
            job_open = job is not None and job["job_status"] not in (
                "SUCCEEDED",
                "FAILED",
                "MANUAL_REVIEW",
            )
            if paid and job_open and age < PRESET_HARD_CAP_SECONDS:
                continue  # 恢复期受限保留，未到硬顶（事务内当前状态判定）
            event = "PRESET_EXPIRED_DESTROYED"
            if paid and job_open:
                event = "PRESET_HARD_CAP_DESTROYED"
            if destroy_preset_any(conn, order_id, now):
                destroyed += 1
                conn.execute(
                    "INSERT INTO audit_events (id, actor, event_type, "
                    "subject_ref, detail_json, created_at) VALUES (?, "
                    "'system', ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        event,
                        order_id,
                        json.dumps({"algorithm": row["algorithm"]}),
                        utc_iso(now),
                    ),
                )
    return destroyed
