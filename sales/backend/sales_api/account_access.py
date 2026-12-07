"""账户访问令牌与限流（契约 §G 找回密码 / §F 续租身份确认）。

与 verification.py 的分工：verification_tokens 只管恢复邮箱验证
（RECOVERY_EMAIL_VERIFY）；本模块的令牌绑定具体邮箱账户
（account_id＋ownership_epoch＋恢复身份），落 account_access_tokens。

秘密纪律（沿用 M-07 口径）：令牌 CSPRNG 256 位、库里只存 SHA-256
摘要、15 分钟有效、一次性；新签发即作废同账户同用途的未消费旧
令牌并联动取消其待发邮件、抹除 payload 中的原文。为复用既有
Outbox 调度器（verification.dispatch_outbox）的令牌有效性核验与
发送后抹除，本模块在 verification_tokens 里同步写一行镜像
（purpose 同名、状态同事务镜像），镜像只供调度器核验，令牌状态
一律以 account_access_tokens 为准。

限流（§G-05）：rate_limit_events 只记桶/主体/时刻。找回：同地址
3 次/时、5 次/日；同恢复邮箱 5 次/时、10 次/日；同 IP 10 次/时、
30 次/日；重发冷却 60 秒。续租身份确认复用同额度（独立桶名）。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta

from . import verification as verification_mod
from .db import immediate, parse_iso, utc_iso

PURPOSE_PASSWORD_RESET = "PASSWORD_RESET"
PURPOSE_RENEWAL_ACCESS = "RENEWAL_ACCESS"

TOKEN_TTL_SECONDS = 900  # §G：15 分钟
MAX_FAILED_ATTEMPTS = 5  # §G：同令牌验证失败 5 次失效
RESEND_COOLDOWN_SECONDS = 60

OUTBOX_KIND = {
    PURPOSE_PASSWORD_RESET: "PASSWORD_RESET",
    PURPOSE_RENEWAL_ACCESS: "RENEWAL_ACCESS",
}

# (bucket, window_seconds, max_events)
RESET_LIMITS_ADDR = [(3600, 3), (86400, 5)]
RESET_LIMITS_EMAIL = [(3600, 5), (86400, 10)]
RESET_LIMITS_IP = [(3600, 10), (86400, 30)]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------- 限流


def record_event(
    conn: sqlite3.Connection, bucket: str, subject: str, now: datetime
) -> None:
    with immediate(conn):
        conn.execute(
            "INSERT INTO rate_limit_events (id, bucket, subject, created_at) "
            "VALUES (?, ?, ?, ?)",
            (uuid.uuid4().hex, bucket, subject, utc_iso(now)),
        )


def within_limits(
    conn: sqlite3.Connection,
    bucket: str,
    subject: str,
    limits: list[tuple[int, int]],
    now: datetime,
) -> bool:
    for window, maximum in limits:
        since = utc_iso(now - timedelta(seconds=window))
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM rate_limit_events WHERE bucket=? "
            "AND subject=? AND created_at>?",
            (bucket, subject, since),
        ).fetchone()["n"]
        if count >= maximum:
            return False
    return True


def try_acquire_limits(
    conn: sqlite3.Connection,
    checks: list[tuple[str, str, list[tuple[int, int]]]],
    now: datetime,
    *,
    cooldown_bucket: str | None = None,
    cooldown_subject: str | None = None,
) -> tuple[bool, bool]:
    """原子限流获取（SALES-04 返工 M-06）：单事务内先全量核查窗口计数
    与重发冷却，全过才统一记账——杜绝「先查后记」并发穿透。

    checks: [(bucket, subject, [(window_seconds, max_events), ...]), ...]
    返回 (acquired, may_issue)：acquired=False 表示任一桶超限（本次不
    记账）；may_issue=False 表示仍在重发冷却内（已记账但不重复签发）。
    """
    with immediate(conn):
        for bucket, subject, limits in checks:
            if not within_limits(conn, bucket, subject, limits, now):
                return (False, False)
        may_issue = True
        if cooldown_bucket is not None and cooldown_subject is not None:
            last = last_event_at(conn, cooldown_bucket, cooldown_subject)
            if (
                last is not None
                and (now - last).total_seconds() < RESEND_COOLDOWN_SECONDS
            ):
                may_issue = False
        ts = utc_iso(now)
        for bucket, subject, _limits in checks:
            conn.execute(
                "INSERT INTO rate_limit_events (id, bucket, subject, "
                "created_at) VALUES (?, ?, ?, ?)",
                (uuid.uuid4().hex, bucket, subject, ts),
            )
    return (True, may_issue)


def last_event_at(
    conn: sqlite3.Connection, bucket: str, subject: str
) -> datetime | None:
    row = conn.execute(
        "SELECT created_at FROM rate_limit_events WHERE bucket=? AND subject=? "
        "ORDER BY created_at DESC LIMIT 1",
        (bucket, subject),
    ).fetchone()
    return parse_iso(row["created_at"]) if row is not None else None


# --------------------------------------------------------------------- 令牌


def _cancel_outbox_and_mirror(conn: sqlite3.Connection, token_ids: list[str]) -> None:
    """旧令牌作废联动：取消待发邮件并抹除原文（复用 verification 的
    M-07 清理），并删除 verification_tokens 镜像行。"""
    if not token_ids:
        return
    verification_mod._cancel_outbox_for_tokens(conn, token_ids)
    conn.execute(
        "DELETE FROM verification_tokens WHERE id IN (%s)"
        % ",".join("?" * len(token_ids)),
        token_ids,
    )


def issue_token(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    recovery_identity_id: str,
    ownership_epoch: int,
    purpose: str,
    recipient_email: str,
    address: str,
    now: datetime,
) -> str:
    """签发访问令牌并写 Outbox；返回令牌原文（只出现在待发邮件里）。

    签发即作废同账户同用途的未消费旧令牌（§G：同账户最多一个有效
    令牌）。
    """
    if purpose not in OUTBOX_KIND:
        raise ValueError(f"未知访问令牌用途：{purpose}")
    ts = utc_iso(now)
    token = secrets.token_urlsafe(32)
    token_id = uuid.uuid4().hex
    expires = utc_iso(now + timedelta(seconds=TOKEN_TTL_SECONDS))
    with immediate(conn):
        account_row = conn.execute(
            "SELECT credential_generation FROM mail_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        credential_generation = (
            int(account_row["credential_generation"])
            if account_row is not None
            else 0
        )
        old = conn.execute(
            "SELECT id FROM account_access_tokens WHERE account_id=? "
            "AND purpose=? AND consumed_at IS NULL",
            (account_id, purpose),
        ).fetchall()
        old_ids = [r["id"] for r in old]
        _cancel_outbox_and_mirror(conn, old_ids)
        conn.execute(
            "DELETE FROM account_access_tokens WHERE account_id=? AND purpose=? "
            "AND consumed_at IS NULL",
            (account_id, purpose),
        )
        conn.execute(
            "INSERT INTO account_access_tokens (id, account_id, "
            "recovery_identity_id, purpose, ownership_epoch, "
            "credential_generation, token_hash, "
            "expires_at, consumed_at, failed_attempts, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)",
            (
                token_id, account_id, recovery_identity_id, purpose,
                int(ownership_epoch), credential_generation,
                _token_hash(token), expires, ts,
            ),
        )
        # Outbox 调度器核验用镜像（状态以本表为准，消费时同事务同步）
        conn.execute(
            "INSERT INTO verification_tokens (id, recovery_identity_id, "
            "purpose, token_hash, expires_at, consumed_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, ?)",
            (token_id, recovery_identity_id, purpose, _token_hash(token), expires, ts),
        )
        conn.execute(
            "INSERT INTO notification_outbox (id, kind, recipient, "
            "payload_json, status, created_at, token_id) VALUES (?, ?, ?, ?, "
            "'PENDING', ?, ?)",
            (
                uuid.uuid4().hex,
                OUTBOX_KIND[purpose],
                recipient_email,
                json.dumps({"token": token, "address": address}),
                ts,
                token_id,
            ),
        )
    return token


def find_token(
    conn: sqlite3.Connection, token: str, purpose: str
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM account_access_tokens WHERE token_hash=? AND purpose=?",
        (_token_hash(token), purpose),
    ).fetchone()
    return dict(row) if row is not None else None


STATE_VALID = "VALID"
STATE_EXPIRED = "EXPIRED"
STATE_USED = "USED"
STATE_INVALID = "INVALID"


def token_state(row: dict | None, now: datetime) -> str:
    if row is None:
        return STATE_INVALID
    if row["consumed_at"] is not None:
        return STATE_USED
    if int(row["failed_attempts"]) >= MAX_FAILED_ATTEMPTS:
        return STATE_USED  # 失败次数耗尽＝已失效，对外与已使用同口径
    if parse_iso(row["expires_at"]) <= now:
        return STATE_EXPIRED
    return STATE_VALID


def register_failed_attempt(
    conn: sqlite3.Connection, token_id: str, now: datetime
) -> int:
    """记一次验证失败；达到上限即作废令牌（消费＋联动清理）。"""
    with immediate(conn):
        row = conn.execute(
            "SELECT failed_attempts, consumed_at FROM account_access_tokens "
            "WHERE id=?",
            (token_id,),
        ).fetchone()
        if row is None or row["consumed_at"] is not None:
            return MAX_FAILED_ATTEMPTS
        attempts = int(row["failed_attempts"]) + 1
        conn.execute(
            "UPDATE account_access_tokens SET failed_attempts=? WHERE id=?",
            (attempts, token_id),
        )
        if attempts >= MAX_FAILED_ATTEMPTS:
            _consume_locked(conn, token_id, now)
    return attempts


def _consume_locked(
    conn: sqlite3.Connection, token_id: str, now: datetime
) -> None:
    """消费令牌（调用方须已持有写事务）：本表＋镜像同步落消费时刻，
    并取消该令牌尚未发出的邮件、抹除原文。"""
    ts = utc_iso(now)
    conn.execute(
        "UPDATE account_access_tokens SET consumed_at=? WHERE id=? AND "
        "consumed_at IS NULL",
        (ts, token_id),
    )
    conn.execute(
        "UPDATE verification_tokens SET consumed_at=? WHERE id=? AND "
        "consumed_at IS NULL",
        (ts, token_id),
    )
    verification_mod._cancel_outbox_for_tokens(conn, [token_id])


def consume_token(conn: sqlite3.Connection, token_id: str, now: datetime) -> bool:
    with immediate(conn):
        row = conn.execute(
            "SELECT consumed_at FROM account_access_tokens WHERE id=?",
            (token_id,),
        ).fetchone()
        if row is None or row["consumed_at"] is not None:
            return False
        _consume_locked(conn, token_id, now)
    return True


def claim_for_execution(
    conn: sqlite3.Connection,
    token_id: str,
    now: datetime,
    *,
    advance_generation: bool = False,
) -> bool:
    """一次性执行权的原子领取（SALES-04 R3 / M-02-R1）：在同一个
    immediate 事务内重新核验令牌状态（未消费/未过期/失败未超限）与
    账户当前绑定（ownership_epoch、当前恢复身份、凭据代次），全过
    才消费并取得执行权。调用方此前的读取不构成依据——绑定在领取
    瞬间以库内当前值为准。

    advance_generation（密码重置专用，M-02-R1-R1）：领取同一事务内
    先把账户凭据代次 +1、并让本令牌行跟随新代次再消费——领取瞬间
    即建立账户级改密执行保护：此前签发的全部令牌立即失效；远端
    执行期间新签发的令牌携带新代次，由执行结束时的再次递增统一
    失效，执行窗口内不存在第二个可执行者。"""
    with immediate(conn):
        token = conn.execute(
            "SELECT * FROM account_access_tokens WHERE id=?", (token_id,)
        ).fetchone()
        if token is None:
            return False
        if token_state(dict(token), now) != STATE_VALID:
            return False
        account = conn.execute(
            "SELECT ownership_epoch, recovery_identity_id, "
            "credential_generation, password_reset_state "
            "FROM mail_accounts WHERE id=?",
            (token["account_id"],),
        ).fetchone()
        if account is None:
            return False
        if int(account["ownership_epoch"]) != int(token["ownership_epoch"]):
            return False
        if account["recovery_identity_id"] != token["recovery_identity_id"]:
            # M-03-R1：人工案件令牌绑定的是候选恢复身份（确认前不
            # 替换账户正式身份）——案件绑定在领取事务内一并核验：
            # token_id+account_id+EXECUTED+候选身份精确匹配才放行
            case = conn.execute(
                "SELECT candidate_identity_id FROM recovery_cases "
                "WHERE token_id=? AND account_id=? AND "
                "status='EXECUTED'",
                (token_id, token["account_id"]),
            ).fetchone()
            if (
                case is None
                or case["candidate_identity_id"]
                != token["recovery_identity_id"]
            ):
                return False
        if int(account["credential_generation"]) != int(
            token["credential_generation"]
        ):
            return False
        if advance_generation:
            # 账户级执行互斥（M-02-R1-R1-R1）：非 IDLE（EXECUTING /
            # UNKNOWN）时任何新令牌不得取得改密执行权——代次匹配也
            # 不行；领取同一事务内登记执行身份并转入 EXECUTING
            if account["password_reset_state"] != "IDLE":
                return False
            new_generation = int(account["credential_generation"]) + 1
            conn.execute(
                "UPDATE mail_accounts SET credential_generation=?, "
                "password_reset_state='EXECUTING', "
                "password_reset_executor=?, updated_at=? WHERE id=?",
                (new_generation, token_id, utc_iso(now),
                 token["account_id"]),
            )
            conn.execute(
                "UPDATE account_access_tokens SET "
                "credential_generation=? WHERE id=?",
                (new_generation, token_id),
            )
        _consume_locked(conn, token_id, now)
    return True


def finalize_password_reset_success(
    conn: sqlite3.Connection, account_id: str, executor_token_id: str,
    now: datetime,
) -> bool:
    """改密成功收敛（M-02-R1-R1-R1-R1）：执行身份核验、最终凭据
    代次递增、解除保护、成功审计合并为同一事务——不存在「已解除
    保护但执行期间令牌尚未失效」的窗口。执行身份不匹配（迟到的旧
    执行者）不做任何修改并返回 False。"""
    with immediate(conn):
        row = conn.execute(
            "SELECT password_reset_state, password_reset_executor, "
            "normalized_address FROM mail_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        if (
            row is None
            or row["password_reset_state"] != "EXECUTING"
            or row["password_reset_executor"] != executor_token_id
        ):
            return False
        conn.execute(
            "UPDATE mail_accounts SET credential_generation="
            "credential_generation+1, password_reset_state='IDLE', "
            "password_reset_executor=NULL, updated_at=? WHERE id=?",
            (utc_iso(now), account_id),
        )
        conn.execute(
            "INSERT INTO audit_events (id, actor, event_type, "
            "subject_ref, detail_json, created_at) VALUES (?, "
            "'storefront', 'PASSWORD_RESET_COMPLETED', ?, ?, ?)",
            (
                uuid.uuid4().hex,
                account_id,
                json.dumps({"address": row["normalized_address"]}),
                utc_iso(now),
            ),
        )
    return True


def finalize_password_reset_unknown(
    conn: sqlite3.Connection,
    account_id: str,
    executor_token_id: str,
    now: datetime,
    *,
    error_name: str,
) -> bool:
    """改密结果未知收敛（M-02-R1-R1-R1-R1）：执行身份核验、转
    UNKNOWN、凭据代次递增、未知审计合并为同一事务。执行身份不
    匹配时不做任何修改并返回 False。"""
    with immediate(conn):
        row = conn.execute(
            "SELECT password_reset_state, password_reset_executor, "
            "normalized_address FROM mail_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        if (
            row is None
            or row["password_reset_state"] != "EXECUTING"
            or row["password_reset_executor"] != executor_token_id
        ):
            return False
        conn.execute(
            "UPDATE mail_accounts SET credential_generation="
            "credential_generation+1, password_reset_state='UNKNOWN', "
            "updated_at=? WHERE id=?",
            (utc_iso(now), account_id),
        )
        conn.execute(
            "INSERT INTO audit_events (id, actor, event_type, "
            "subject_ref, detail_json, created_at) VALUES (?, "
            "'storefront', 'PASSWORD_RESET_EXECUTION_UNKNOWN', ?, ?, ?)",
            (
                uuid.uuid4().hex,
                account_id,
                json.dumps(
                    {
                        "address": row["normalized_address"],
                        "error": error_name,
                    }
                ),
                utc_iso(now),
            ),
        )
    return True


def record_executor_termination(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    kind: str,
    detail: str,
    recorded_by: str,
    expected_executor: str,
    now: datetime,
) -> str:
    """登记一条执行者终止/隔离记录（SALES-05 运营纪律；R2/M-06
    绑定预期执行者）。

    人工解除改密执行锁的唯一有效证据：记录必须绑定账户与运营
    实际核实的执行者——调用方必须传入 expected_executor，登记
    事务内重新核对账户当前执行者与之一致才落记录；执行者已
    更替时拒绝登记（防把针对旧执行者的终止证明错绑到新执行
    者）。kind ∈ {TERMINATED, ISOLATED}，登记人非空。返回记录
    id；账户无在途执行者、执行者不符或参数不合法时抛
    ValueError——没有真实终止/隔离处置就不存在可登记的记录。
    """
    if kind not in ("TERMINATED", "ISOLATED"):
        raise ValueError("kind must be TERMINATED or ISOLATED")
    if not detail or not detail.strip():
        raise ValueError("detail is required")
    if not recorded_by or not recorded_by.strip():
        raise ValueError("recorded_by is required")
    if not expected_executor:
        raise ValueError("expected_executor is required")
    record_id = uuid.uuid4().hex
    with immediate(conn):
        row = conn.execute(
            "SELECT password_reset_state, password_reset_executor "
            "FROM mail_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        if row is None:
            raise ValueError("account not found")
        if row["password_reset_state"] == "IDLE" \
                or not row["password_reset_executor"]:
            raise ValueError("account has no active password-reset executor")
        if row["password_reset_executor"] != expected_executor:
            raise ValueError(
                "current executor does not match the verified executor"
            )
        conn.execute(
            "INSERT INTO executor_termination_records (id, account_id, "
            "executor, kind, detail, recorded_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                account_id,
                expected_executor,
                kind,
                detail.strip(),
                recorded_by.strip(),
                utc_iso(now),
            ),
        )
    return record_id


def release_password_reset_lock(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    actor: str,
    evidence: str,
    expected_executor: str,
    now: datetime,
) -> bool:
    """受控人工解除（M-02-R1-R1-R1／R1-R1-R1-R1 硬门 + SALES-05
    证据收紧）：操作者必须非空；evidence 必须是
    record_executor_termination 登记的终止/隔离记录 id——任意非空
    字符串不构成证明（GPT SALES-03 R6 附言）。记录须同时满足：
    属本账户、针对账户当前执行者且与 expected_executor 一致、未被
    消费。解除同一事务内消费该记录并写审计；任一校验失败不改变
    状态、不写解除记录。仅 EXECUTING/UNKNOWN 可解除，无自动超时
    解除路径。

    M1-41（独立裁决 MUST_FIX）：解除同一事务内同步递增凭据代次
    ——执行窗（EXECUTING/UNKNOWN）内签发的令牌携带执行代次，解除
    后若不递增代次，它们会在 IDLE 后重新取得执行权，违反凭据代次
    失效不变量。递增后窗内令牌一并失效，用户重新申请即可取得新
    代次令牌。校验失败的解除不递增代次、不改变任何账户状态。"""
    if not actor or not actor.strip():
        return False
    if not evidence or not evidence.strip():
        return False
    if not expected_executor:
        return False
    with immediate(conn):
        row = conn.execute(
            "SELECT password_reset_state, password_reset_executor "
            "FROM mail_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        if row is None or row["password_reset_state"] == "IDLE":
            return False
        if row["password_reset_executor"] != expected_executor:
            return False
        record = conn.execute(
            "SELECT id, kind, detail, recorded_by FROM "
            "executor_termination_records WHERE id=? AND account_id=? "
            "AND executor=? AND consumed_at IS NULL",
            (evidence.strip(), account_id, expected_executor),
        ).fetchone()
        if record is None:
            return False
        conn.execute(
            "UPDATE executor_termination_records SET consumed_at=? "
            "WHERE id=?",
            (utc_iso(now), record["id"]),
        )
        conn.execute(
            "UPDATE mail_accounts SET credential_generation="
            "credential_generation+1, password_reset_state='IDLE', "
            "password_reset_executor=NULL, updated_at=? WHERE id=?",
            (utc_iso(now), account_id),
        )
        conn.execute(
            "INSERT INTO audit_events (id, actor, event_type, "
            "subject_ref, detail_json, created_at) VALUES (?, ?, "
            "'PASSWORD_RESET_LOCK_RELEASED', ?, ?, ?)",
            (
                uuid.uuid4().hex,
                actor,
                account_id,
                json.dumps(
                    {
                        "from_state": row["password_reset_state"],
                        "executor": row["password_reset_executor"],
                        "evidence": record["id"],
                        "evidence_kind": record["kind"],
                        "evidence_detail": record["detail"],
                        "evidence_recorded_by": record["recorded_by"],
                    }
                ),
                utc_iso(now),
            ),
        )
    return True



def register_revocation_obligation(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    token_id: str,
    ownership_epoch: int,
    credential_generation: int,
    now: datetime,
) -> str:
    """登记改密后的持久化撤销责任（SALES-05 R2 / M-01）。

    必须与改密成功收敛在同一事务内调用（本函数只做插入，事务
    由调用方持有）：进程在改密落定后、撤销执行前崩溃时，责任
    已经持久化，重启后可被发现并安全重跑；重跑只执行二级凭据
    删除与读回核验，不依赖用户明文密码。"""
    obligation_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO password_reset_revocations (id, account_id, "
        "token_id, ownership_epoch, credential_generation, status, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)",
        (
            obligation_id,
            account_id,
            token_id,
            int(ownership_epoch),
            int(credential_generation),
            utc_iso(now),
            utc_iso(now),
        ),
    )
    return obligation_id


REVOCATION_LEASE_SECONDS = 600


def claim_revocation_obligation(
    conn: sqlite3.Connection,
    obligation_id: str,
    *,
    executor: str,
    now: datetime,
) -> bool:
    """原子领取撤销责任（SALES-05 R3 / M-01-R1；R4 收紧）：只许
    从 PENDING/FAILED 领取。RUNNING 的租约过期只证明领取者
    失联、不证明其远端操作已停止——过期 RUNNING 不得被直接
    接管执行破坏性远端操作，而是转 UNKNOWN 保护态待运营核实
    释放（mark_revocation_unknown）。领取成功才有权执行与
    结算；每次领取必须使用独立执行身份（调用方生成）。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE password_reset_revocations SET status='RUNNING', "
            "claimed_by=?, claimed_at=?, updated_at=? WHERE id=? AND "
            "status IN ('PENDING', 'FAILED')",
            (executor, utc_iso(now), utc_iso(now), obligation_id),
        )
        return cur.rowcount == 1


def mark_revocation_unknown(
    conn: sqlite3.Connection,
    obligation_id: str,
    *,
    stale_before: datetime,
    now: datetime,
) -> bool:
    """RUNNING 租约过期 → UNKNOWN 保护态（M-01-R1-R1）：不执行
    任何远端操作，只落保护与审计依据；释放走
    release_revocation_unknown 的运营核实路径。"""
    with immediate(conn):
        cur = conn.execute(
            "UPDATE password_reset_revocations SET status='UNKNOWN', "
            "updated_at=? WHERE id=? AND status='RUNNING' AND "
            "claimed_at<=?",
            (utc_iso(now), obligation_id, utc_iso(stale_before)),
        )
        return cur.rowcount == 1


def settle_revocation_obligation(
    conn: sqlite3.Connection,
    obligation_id: str,
    *,
    done: bool,
    detail: dict,
    now: datetime,
    executor: str,
    status: str | None = None,
) -> bool:
    """结算撤销责任（M-01-R1 栅栏版；R4 起 executor 必填、无
    无栅栏旁路）：只有当前领取者（status='RUNNING' 且
    claimed_by 相符）能落结算，迟到结果（领取已被接管/转
    UNKNOWN）被丢弃并返回 False。done=True 仅当二级凭据删除
    已读回核验；status 可显式指定 SUPERSEDED（旧代次任务的
    安全处置：不执行删除、不冒报 DONE）。"""
    final_status = status or ("DONE" if done else "FAILED")
    with immediate(conn):
        cur = conn.execute(
            "UPDATE password_reset_revocations SET status=?, "
            "detail_json=?, attempts=attempts+1, updated_at=? "
            "WHERE id=? AND status='RUNNING' AND claimed_by=?",
            (final_status, json.dumps(detail), utc_iso(now),
             obligation_id, executor),
        )
        return cur.rowcount == 1


def pending_revocations(
    conn: sqlite3.Connection, limit: int = 100
) -> list[dict]:
    """自动重跑的发现清单（PENDING/FAILED/RUNNING；DONE、
    SUPERSEDED 为终态，UNKNOWN 为运营保护态不自动处理）——
    RUNNING 行由重跑入口按租约转 UNKNOWN，不在此执行。"""
    rows = conn.execute(
        "SELECT * FROM password_reset_revocations WHERE status IN "
        "('PENDING', 'FAILED', 'RUNNING') ORDER BY created_at "
        "LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def unknown_revocations(
    conn: sqlite3.Connection, limit: int = 100
) -> list[dict]:
    """UNKNOWN 保护态责任清单（运营核实释放的发现入口）。"""
    rows = conn.execute(
        "SELECT * FROM password_reset_revocations WHERE "
        "status='UNKNOWN' ORDER BY created_at LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def record_revocation_termination(
    conn: sqlite3.Connection,
    obligation_id: str,
    *,
    kind: str,
    detail: str,
    recorded_by: str,
    expected_executor: str,
    now: datetime,
) -> str:
    """登记一条撤销责任失联执行者的终止/隔离记录（SALES-05 R5 /
    M-01-R1-R1-R1，与改密执行锁的 executor_termination_records
    同构）：UNKNOWN 释放 REQUEUE 的唯一有效证明——记录必须绑
    定责任、账户与运营实际核实的失联执行者；登记事务内重新
    核对责任仍为 UNKNOWN 且 claimed_by 与 expected_executor
    一致才落记录，执行者已更替/责任不在保护态时拒绝登记。
    kind ∈ {TERMINATED, ISOLATED}，detail 与登记人非空。返回
    记录 id；参数不合法或核对失败抛 ValueError——没有真实终
    止/隔离处置就不存在可登记的记录，任意字符串不构成证明。"""
    if kind not in ("TERMINATED", "ISOLATED"):
        raise ValueError("kind must be TERMINATED or ISOLATED")
    if not detail or not detail.strip():
        raise ValueError("detail is required")
    if not recorded_by or not recorded_by.strip():
        raise ValueError("recorded_by is required")
    if not expected_executor:
        raise ValueError("expected_executor is required")
    record_id = uuid.uuid4().hex
    with immediate(conn):
        row = conn.execute(
            "SELECT account_id, status, claimed_by FROM "
            "password_reset_revocations WHERE id=?",
            (obligation_id,),
        ).fetchone()
        if row is None:
            raise ValueError("revocation obligation not found")
        if row["status"] != "UNKNOWN":
            raise ValueError(
                "obligation is not in UNKNOWN protected state"
            )
        if row["claimed_by"] != expected_executor:
            raise ValueError(
                "current executor does not match the verified executor"
            )
        conn.execute(
            "INSERT INTO revocation_termination_records (id, "
            "account_id, obligation_id, executor, kind, detail, "
            "recorded_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                row["account_id"],
                obligation_id,
                expected_executor,
                kind,
                detail.strip(),
                recorded_by.strip(),
                utc_iso(now),
            ),
        )
    return record_id


def account_for_address(
    conn: sqlite3.Connection, normalized_address: str
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=? AND status <> 'DELETED'",
        (normalized_address,),
    ).fetchone()
    return dict(row) if row is not None else None


def build_access_link(base_url: str, page_path: str, token: str) -> str:
    """账户访问链接的唯一规范构造（SALES-05 / M-08）：令牌只进 URL
    片段（#token=…），永不进查询串——片段不发送给服务器、不进访问
    日志、不经 Referer 外带。生产 sender（DEPLOY 批）与一切通知面
    必须经此构造链接，不得自拼 ?token=。"""
    return f"{base_url.rstrip('/')}{page_path}#token={token}"
