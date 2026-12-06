"""自动开户链（契约 §E 12 步 Saga；§J SALES-02 验收：可重试、可对账、
不覆盖已有账户、不泄露密码；R1 返工 M-01/M-02/M-03/M-06/M-08）。

执行权（M-01）：任务领取在单个写事务内完成（状态复核＋条件更新），
领取者得到固定的 (worker_id, execution_epoch)；此后每一次任务写入
（步骤记录、主体登记、状态迁移、权益落账）都以 epoch＋lease_owner
为条件，失去执行权的旧执行者写不进任何东西。远端写操作（建户、
配额）发起前先复核执行权并续租；已发出的远端请求无法靠本地 epoch
撤销，靠 UNKNOWN＋标记对账接管收敛（不声称 epoch 能撤销网络请求）。

归属链（M-02）：建户前与权益提交前两次全量核对——订单类型/资金
状态、锁名、容量预留（订单/地址/状态/HANDED_OVER 归属）、恢复身份
（同客户/已验证/格式合法/不得是所购地址本身）必须一致，任一不符
转人工核实，绝不建户。

原子完成（M-03）：权益落账、订单 COMPLETED、任务 SUCCEEDED、最终
步骤记录在同一个 BEGIN IMMEDIATE 事务内提交；恢复入口先识别已交
付状态并收敛到 SUCCEEDED，不会把已完成订单改判失败。入队在单事
务内 INSERT OR IGNORE＋读回，并发重复事件收敛到同一 job。

接管与核验（M-06）：接管只认主账户（kind=account），且先完整核验
主体（id/标记/主地址/@type=User/roles 白名单=User/Password 凭据）
才许动配额；核验不过转人工且不产生写副作用。

租期（M-08）：自然月按 Asia/Tokyo 墙钟计算后转 UTC 存库，订阅行
保留 JST 起算锚点供续租沿用。

重试：传输类失败按 30s/2m/5m/15m/30m 退避、最多 5 次重试（共 6 次
执行）；配置/权限类被拒不盲重试；结果未知进 UNKNOWN 靠对账接管。
密码与哈希不进日志/审计/步骤 detail。
"""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import capacity, claims, credentials, lifecycle, orders as orders_mod, verification
from . import telegram_notify
from .db import immediate, parse_iso, utc_iso
from .stalwart_client import (
    StalwartClient,
    StalwartMethodError,
    StalwartRejected,
    StalwartUnavailable,
)

DEFAULT_DOMAIN = "nopei.com"
LEASE_SECONDS = 300
MAX_ATTEMPTS = 6  # 1 次首执行＋5 次重试（§E）
RETRY_BACKOFF_SECONDS = [30, 120, 300, 900, 1800]
LOGIN_URL = "https://login.nopei.com"
JST = ZoneInfo("Asia/Tokyo")
TERMINAL_STATUSES = ("SUCCEEDED", "FAILED", "MANUAL_REVIEW")

STEP_PRECONDITIONS = "VERIFY_PRECONDITIONS"
STEP_AUTHORITATIVE = "AUTHORITATIVE_CHECK"
STEP_CREATE = "CREATE_ACCOUNT"
STEP_QUOTA = "SET_QUOTA"
STEP_VERIFY = "VERIFY_PRINCIPAL"
STEP_RECORD = "RECORD_ACCOUNT"


class _ManualReview(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Failed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _LostExecution(Exception):
    """执行权已被接管：本执行者必须立即停手，不再写任何东西。"""


def order_marker(order_no: str) -> str:
    """建户主体上的可核验归属标记（§E 受控单写入入口＋主体记录保归属）。"""
    return f"suzumail-sales order {order_no}"


def _add_months(dt: datetime, months: int) -> datetime:
    """自然月加算（M-08）：先换 Asia/Tokyo 墙钟计算，再转回 UTC。

    反例（GPT R1）：2027-01-31 01:00 JST 开通＋1 月 → 2027-02-28
    01:00 JST（＝2027-02-27T16:00Z），不是按 UTC 日直接加月。
    """
    local = dt.astimezone(JST)
    month = local.month - 1 + months
    year = local.year + month // 12
    month = month % 12 + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day).astimezone(timezone.utc)


def _jst_iso(dt: datetime) -> str:
    return dt.astimezone(JST).isoformat()


def _audit(
    conn: sqlite3.Connection,
    actor: str,
    event_type: str,
    subject_ref: str,
    detail: dict | None,
    now: datetime,
) -> None:
    conn.execute(
        "INSERT INTO audit_events (id, actor, event_type, subject_ref, "
        "detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            actor,
            event_type,
            subject_ref,
            json.dumps(detail or {}),
            utc_iso(now),
        ),
    )


def get_job(conn: sqlite3.Connection, job_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM provisioning_jobs WHERE job_id=?", (job_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def get_job_by_order(conn: sqlite3.Connection, order_no: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM provisioning_jobs WHERE order_id=?", (order_no,)
    ).fetchone()
    return dict(row) if row is not None else None


def enqueue_provisioning(
    conn: sqlite3.Connection, order_no: str, now: datetime
) -> str:
    """付款确认事件 → 幂等入队（M-03：单事务 INSERT OR IGNORE＋读回）。

    并发/重复投递收敛到既有 job_id，不抛未处理唯一键异常、不重复建
    任务。前置：订单存在且 payment_status=PAID。
    """
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise ValueError("订单不存在")
    if order["payment_status"] != "PAID":
        raise ValueError("订单未确认付款，不得入队开户")
    job_id = uuid.uuid4().hex
    ts = utc_iso(now)
    with immediate(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO provisioning_jobs (job_id, order_id, "
            "operation_id, target_address, job_status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?, ?)",
            (
                job_id,
                order_no,
                f"provision:{order_no}",
                order["normalized_address"],
                ts,
                ts,
            ),
        )
        created = cur.rowcount == 1
        row = conn.execute(
            "SELECT job_id FROM provisioning_jobs WHERE order_id=?", (order_no,)
        ).fetchone()
        job_id = str(row["job_id"])
        if created:
            _audit(conn, "system", "PROVISIONING_ENQUEUED", order_no, {}, now)
            # 入队与订单 PROVISIONING 同事务提交（M-03-R1），且只许从
            # 未开始/已在开户中推进——迟到的重复入队不得把已完成订单
            # 降级回 PROVISIONING。
            current = orders_mod.get_order(conn, order_no)
            if (
                current is not None
                and current["fulfillment_status"] in ("NOT_STARTED", "PROVISIONING")
                and current["order_status"]
                not in ("COMPLETED", "CANCELLED", "REFUNDED")
            ):
                orders_mod.set_fulfillment(
                    conn, order_no, "PROVISIONING", now,
                    order_status="PROVISIONING",
                )
    return job_id


# ---- 执行权：领取 / 栅栏 / 续租 / 条件迁移（M-01） ----


def _claim_job(
    conn: sqlite3.Connection, job_id: str, worker_id: str, now: datetime
) -> int | None:
    """原子领取：写事务内复核状态与租约，条件更新成功才返回 epoch。

    可领取：PENDING、到期的 RETRY_WAIT/UNKNOWN、租约已过期的 RUNNING。
    终态/未到期/他人有效租约 → None。
    """
    with immediate(conn):
        row = conn.execute(
            "SELECT * FROM provisioning_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if row is None:
            raise ValueError("任务不存在")
        status = row["job_status"]
        if status in TERMINAL_STATUSES:
            return None
        if status == "RUNNING":
            if (
                row["lease_expires_at"]
                and parse_iso(row["lease_expires_at"]) > now
            ):
                return None
        if status in ("RETRY_WAIT", "UNKNOWN"):
            if row["next_retry_at"] and parse_iso(row["next_retry_at"]) > now:
                return None
        epoch = int(row["execution_epoch"]) + 1
        cur = conn.execute(
            "UPDATE provisioning_jobs SET job_status='RUNNING', lease_owner=?, "
            "lease_expires_at=?, execution_epoch=?, "
            "attempt_count=attempt_count+1, updated_at=? WHERE job_id=? "
            "AND job_status=? AND execution_epoch=?",
            (
                worker_id,
                utc_iso(now + timedelta(seconds=LEASE_SECONDS)),
                epoch,
                utc_iso(now),
                job_id,
                status,
                int(row["execution_epoch"]),
            ),
        )
        if cur.rowcount != 1:
            return None
        return epoch


def _guard(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    epoch: int,
    now: datetime,
) -> None:
    """执行权栅栏：租约持有者/代次/状态/未过期四项复核（须在写事务内
    调用以免与接管方竞态）。任一不符抛 _LostExecution。"""
    row = conn.execute(
        "SELECT lease_owner, execution_epoch, job_status, lease_expires_at "
        "FROM provisioning_jobs WHERE job_id=?",
        (job_id,),
    ).fetchone()
    if (
        row is None
        or row["lease_owner"] != worker_id
        or int(row["execution_epoch"]) != epoch
        or row["job_status"] != "RUNNING"
        or (
            row["lease_expires_at"]
            and parse_iso(row["lease_expires_at"]) <= now
        )
    ):
        raise _LostExecution()


def _renew_lease(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    epoch: int,
    now: datetime,
) -> None:
    """长操作前续租：条件更新，写不进即已失去执行权。"""
    with immediate(conn):
        _guard(conn, job_id, worker_id, epoch, now)
        conn.execute(
            "UPDATE provisioning_jobs SET lease_expires_at=?, updated_at=? "
            "WHERE job_id=? AND lease_owner=? AND execution_epoch=?",
            (
                utc_iso(now + timedelta(seconds=LEASE_SECONDS)),
                utc_iso(now),
                job_id,
                worker_id,
                epoch,
            ),
        )


def _record_step(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    epoch: int,
    step_no: int,
    step_name: str,
    status: str,
    detail: dict | None,
    now: datetime,
) -> None:
    with immediate(conn):
        _guard(conn, job_id, worker_id, epoch, now)
        conn.execute(
            "INSERT OR REPLACE INTO provisioning_steps (job_id, step_no, "
            "step_name, status, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, step_no, step_name, status, json.dumps(detail or {}), utc_iso(now)),
        )
        conn.execute(
            "UPDATE provisioning_jobs SET current_step=?, updated_at=? "
            "WHERE job_id=? AND lease_owner=? AND execution_epoch=?",
            (step_name, utc_iso(now), job_id, worker_id, epoch),
        )


def _transition(
    conn: sqlite3.Connection,
    job: dict,
    worker_id: str,
    epoch: int,
    status: str,
    now: datetime,
    *,
    error_code: str | None = None,
    next_retry_at: datetime | None = None,
) -> None:
    """条件状态迁移：只有当前执行权持有者能迁移，写不进抛 _LostExecution。

    迁移前先过 _guard（含租约未过期检查，M-01-R1）：租约已过期的旧
    执行者连终态也写不了，防止其用过期执行权覆盖新状态。
    """
    with immediate(conn):
        _guard(conn, job["job_id"], worker_id, epoch, now)
        cur = conn.execute(
            "UPDATE provisioning_jobs SET job_status=?, last_error_code=?, "
            "last_error_at=?, next_retry_at=?, lease_owner=NULL, "
            "lease_expires_at=NULL, updated_at=? WHERE job_id=? "
            "AND lease_owner=? AND execution_epoch=? AND job_status='RUNNING'",
            (
                status,
                error_code,
                utc_iso(now) if error_code else None,
                utc_iso(next_retry_at) if next_retry_at else None,
                utc_iso(now),
                job["job_id"],
                worker_id,
                epoch,
            ),
        )
        if cur.rowcount != 1:
            raise _LostExecution()


def _terminal(
    conn: sqlite3.Connection,
    job: dict,
    worker_id: str,
    epoch: int,
    now: datetime,
    job_status: str,
    code: str,
    fulfillment_status: str,
) -> str:
    """异常终态原子提交（M-03-R1）：任务终态＋订单履约状态＋告警审计
    在同一个写事务内提交，进程在中间退出不会留下「任务已终态、订单
    仍 PROVISIONING」的分叉状态。任一步失败整体回滚（任务保持
    RUNNING，租约到期后可被重新领取收敛）。"""
    with immediate(conn):
        _transition(conn, job, worker_id, epoch, job_status, now, error_code=code)
        orders_mod.set_fulfillment(conn, job["order_id"], fulfillment_status, now)
        _audit(
            conn, "system", "PROVISIONING_ALERT", job["order_id"],
            {"job_id": job["job_id"], "error_code": code, "outcome": job_status},
            now,
        )
        if fulfillment_status in ("MANUAL_REVIEW", "PROVISION_FAILED"):
            # E3 运营通知（SALES-07 R2 / M-07）：开通 Saga 的失败/
            # 人工终态是正式业务入口，R1 只接了付款交接与退款侧，
            # Saga 终态在此补齐——与终态同事务入队。
            _order = orders_mod.get_order(conn, job["order_id"])
            if _order is not None:
                telegram_notify.enqueue_ops_event(
                    conn,
                    event=telegram_notify.EVENT_MANUAL_REVIEW,
                    order_no=job["order_id"],
                    address_local=_order["normalized_address"],
                    at=now,
                    reason=f"PROVISIONING_{job_status}:{code}",
                )
    return job_status


def _fail_or_retry(
    conn: sqlite3.Connection,
    job: dict,
    worker_id: str,
    epoch: int,
    now: datetime,
    error_code: str,
    *,
    unknown: bool = False,
) -> str:
    attempt = int(job["attempt_count"])
    if attempt < MAX_ATTEMPTS:
        delay = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
        status = "UNKNOWN" if unknown else "RETRY_WAIT"
        _transition(
            conn, job, worker_id, epoch, status, now,
            error_code=error_code, next_retry_at=now + timedelta(seconds=delay),
        )
        return status
    return _terminal(
        conn, job, worker_id, epoch, now, "FAILED", error_code, "PROVISION_FAILED"
    )


def _manual_review(
    conn: sqlite3.Connection,
    job: dict,
    worker_id: str,
    epoch: int,
    now: datetime,
    code: str,
) -> str:
    return _terminal(
        conn, job, worker_id, epoch, now, "MANUAL_REVIEW", code, "MANUAL_REVIEW"
    )


def _failed(
    conn: sqlite3.Connection,
    job: dict,
    worker_id: str,
    epoch: int,
    now: datetime,
    code: str,
) -> str:
    return _terminal(
        conn, job, worker_id, epoch, now, "FAILED", code, "PROVISION_FAILED"
    )


# ---- 归属链核对（M-02） ----

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _check_bindings(
    conn: sqlite3.Connection, order: dict, domain: str
) -> dict:
    """订单/锁名/容量/恢复身份/目标地址的完整归属链。

    建户前（步骤 1）与权益提交前（落账事务内）各跑一次；任一不符抛
    _ManualReview，绝不进入建户或落账。
    """
    if order["order_type"] != "PURCHASE":
        raise _ManualReview("ORDER_TYPE_UNSUPPORTED")
    if order["payment_status"] != "PAID":
        raise _ManualReview("ORDER_NOT_PAID")
    claim = claims.get_claim(conn, order["normalized_address"])
    if (
        claim is None
        or claim["claim_type"] not in ("PAID_PROVISIONING", "ACCOUNT")
        or claim["order_id"] != order["order_no"]
        or claim["claim_status"] != "ACTIVE"
    ):
        raise _ManualReview("CLAIM_MISMATCH")
    reservation_id = order.get("capacity_reservation_id")
    reservation = None
    if reservation_id:
        row = conn.execute(
            "SELECT * FROM capacity_reservations WHERE id=?", (reservation_id,)
        ).fetchone()
        reservation = dict(row) if row is not None else None
    if reservation is None:
        raise _ManualReview("CAPACITY_RESERVATION_MISSING")
    if reservation["normalized_address"] != order["normalized_address"]:
        raise _ManualReview("RESERVATION_ADDRESS_MISMATCH")
    if reservation.get("order_id") != order["order_no"]:
        raise _ManualReview("RESERVATION_ORDER_MISMATCH")
    if int(reservation["quota_bytes"]) != int(order["quota_bytes"]):
        raise _ManualReview("CAPACITY_QUOTA_MISMATCH")
    if reservation["status"] == "HANDED_OVER":
        # 只许「已交付给本订单账户」的恢复路径（M-02），他人归属拒绝
        acct = conn.execute(
            "SELECT order_id FROM mail_accounts WHERE id=?",
            (reservation.get("handover_account_id") or "",),
        ).fetchone()
        if acct is None or acct["order_id"] != order["order_no"]:
            raise _ManualReview("RESERVATION_HANDED_TO_OTHER")
    elif reservation["status"] != "PAID":
        raise _ManualReview("CAPACITY_RESERVATION_MISSING")
    identity = verification.get_identity(conn, order.get("recovery_identity_id") or "")
    if identity is None:
        raise _ManualReview("RECOVERY_IDENTITY_MISSING")
    if identity["customer_id"] != order["customer_id"]:
        raise _ManualReview("IDENTITY_CUSTOMER_MISMATCH")
    # 2026-12-06 主人改令：恢复邮箱未验证不再拦开通——订单以
    # UNVERIFIED 状态照常开通，验证令牌在开通完成时签发（见
    # _step_record 收尾），用户在邮箱横幅/验证邮件确认。
    email = str(identity["email"] or "")
    if not _EMAIL_RE.match(email):
        raise _ManualReview("RECOVERY_EMAIL_INVALID")
    if email.lower() == f"{order['normalized_address']}@{domain}".lower():
        raise _ManualReview("RECOVERY_EMAIL_IS_TARGET")
    return {"claim": claim, "reservation": reservation, "identity": identity}


# ---- 远端步骤 ----


def _step_authoritative(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
) -> str | None:
    """最终权威查重＋接管判定（M-06：只认主账户 kind=account）。

    返回已归属的主体 id（我方既有）或 None（可建）。他人主体、别名/
    列表占用 → _ManualReview，绝不覆盖、绝不动他人凭据。
    """
    full_address = f"{order['normalized_address']}@{domain}"
    owner = client.find_address_owner(full_address)
    if owner is None:
        return None
    if owner.kind != "account":
        raise _ManualReview("ADDRESS_HELD_BY_NON_ACCOUNT")
    if job.get("stalwart_principal_id") == owner.principal_id:
        return owner.principal_id
    row = conn.execute(
        "SELECT stalwart_principal_id FROM mail_accounts WHERE order_id=?",
        (order["order_no"],),
    ).fetchone()
    if row is not None and row["stalwart_principal_id"] == owner.principal_id:
        return owner.principal_id
    account = client.get_account(owner.principal_id)
    if account is not None and account.get("description") == order_marker(
        order["order_no"]
    ):
        return owner.principal_id
    raise _ManualReview("ADDRESS_OWNED_BY_OTHER")


def _verify_principal_identity(
    client: StalwartClient,
    account: dict,
    order: dict,
    domain: str,
    principal_id: str,
) -> None:
    """主体身份正向核验（M-06）：类型/标记/主地址/角色白名单/凭据类型。

    任一不符抛 _ManualReview；本函数纯读，不产生任何写副作用——配额
    修改只许在本核验通过后发生。
    """
    if str(account.get("id")) != principal_id:
        raise _ManualReview("ACCOUNT_ID_MISMATCH")
    if account.get("@type") != "User":
        raise _ManualReview("ACCOUNT_TYPE_UNEXPECTED")
    if account.get("description") != order_marker(order["order_no"]):
        raise _ManualReview("ACCOUNT_MARKER_MISMATCH")
    expected_email = f"{order['normalized_address']}@{domain}"
    if str(account.get("emailAddress") or "").lower() != expected_email:
        raise _ManualReview("ACCOUNT_ADDRESS_MISMATCH")
    roles = account.get("roles") or {}
    if roles.get("@type") != "User":
        raise _ManualReview("ACCOUNT_ROLE_UNEXPECTED")
    creds = account.get("credentials") or {}
    values = creds.values() if isinstance(creds, dict) else creds
    if not any(
        isinstance(c, dict) and c.get("@type") == "Password" for c in values
    ):
        raise _ManualReview("ACCOUNT_CREDENTIAL_TYPE_UNEXPECTED")


def _step_create(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
    worker_id: str,
    epoch: int,
    now: datetime,
    tick,
) -> str:
    """建户并导入预置哈希；建成（或被拒后查实已建）立即以执行权条件落主体 id。

    凭据取用（STORED→CONSUMED 状态变更）在执行权栅栏事务内完成
    （M-01-R1）：租约已过期的旧执行者连凭据都取不到。远端创建前以
    当前时刻续租，创建后以当前时刻再过栅栏才落主体 id。
    """
    preset = credentials.get_preset(conn, order["order_no"])
    if preset is None or preset["state"] == "DESTROYED" or preset["phc_hash"] is None:
        # 迟到付款时预置已销毁：不恢复旧哈希，转人工走重新设密（M-05）
        raise _ManualReview("CREDENTIAL_PRESET_UNAVAILABLE")
    if preset.get("expires_at") and parse_iso(preset["expires_at"]) <= now:
        raise _ManualReview("CREDENTIAL_PRESET_EXPIRED")
    with immediate(conn):
        _guard(conn, job["job_id"], worker_id, epoch, tick())
        phc = credentials.take_preset_for_import(conn, order["order_no"], tick())
        if phc is None:
            phc = credentials.peek_preset_hash(conn, order["order_no"])
    if phc is None:
        raise _ManualReview("CREDENTIAL_PRESET_UNAVAILABLE")
    domain_id = client.domain_id_for(domain)
    # 远端写入前最后一道实时栅栏（M-01-R1-R1）：域名解析等可能阻塞的
    # 操作之后、create_account 之前以当前时刻续租——租约若已在解析
    # 期间过期，这里抛 _LostExecution，绝不发起新的远端写操作。
    _renew_lease(conn, job["job_id"], worker_id, epoch, tick())
    try:
        principal_id = client.create_account(
            order["normalized_address"],
            domain_id,
            phc,
            int(order["quota_bytes"]),
            order_marker(order["order_no"]),
        )
    except StalwartRejected:
        # 可能与并发/迟到创建撞名：回权威查重判定接管或人工，不盲重试。
        adopted = _step_authoritative(conn, client, job, order, domain)
        if adopted is None:
            raise _Failed("CREATE_REJECTED")
        principal_id = adopted
    with immediate(conn):
        _guard(conn, job["job_id"], worker_id, epoch, tick())
        cur = conn.execute(
            "UPDATE provisioning_jobs SET stalwart_principal_id=?, updated_at=? "
            "WHERE job_id=? AND lease_owner=? AND execution_epoch=?",
            (principal_id, utc_iso(tick()), job["job_id"], worker_id, epoch),
        )
        if cur.rowcount != 1:
            raise _LostExecution()
    return principal_id


def _step_quota_and_verify(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
    worker_id: str,
    epoch: int,
    now: datetime,
    principal_id: str,
    tick,
) -> dict:
    """先完整核验主体身份（M-06），通过后才核对/修正配额并读回确认。

    配额远端写之前以当前时刻续租（M-01-R1），不许用任务启动时的旧
    时间证明租约仍有效。
    """
    account = client.get_account(principal_id)
    if account is None:
        raise StalwartUnavailable("建户后读回不到主体")
    _verify_principal_identity(client, account, order, domain, principal_id)
    quota = client.disk_quota_of(account)
    if quota != int(order["quota_bytes"]):
        _renew_lease(conn, job["job_id"], worker_id, epoch, tick())
        client.set_disk_quota(principal_id, int(order["quota_bytes"]))
        account = client.get_account(principal_id)
        if account is None:
            raise StalwartUnavailable("配额修正后读回不到主体")
        _verify_principal_identity(client, account, order, domain, principal_id)
        quota = client.disk_quota_of(account)
    if quota != int(order["quota_bytes"]):
        raise _ManualReview("QUOTA_READBACK_MISMATCH")
    return account


def _ensure_preset_destroyed(
    conn: sqlite3.Connection, order_no: str, now: datetime
) -> None:
    """落账前确认凭据预置已销毁（M-05：不许忽略销毁失败仍完成订单）。"""
    preset = credentials.get_preset(conn, order_no)
    if preset is None:
        raise _Failed("CREDENTIAL_PRESET_MISSING")
    if preset["state"] == "DESTROYED":
        return
    if credentials.destroy_preset(conn, order_no, now):
        return
    if credentials.destroy_preset_any(conn, order_no, now):
        return
    raise _ManualReview("CREDENTIAL_DESTROY_FAILED")


_SNAPSHOT_FIELDS = (
    "customer_id",
    "normalized_address",
    "quota_bytes",
    "duration_months",
    "capacity_reservation_id",
    "recovery_identity_id",
    "plan_code",
    "plan_version",
)


def _assert_snapshot_current(snapshot: dict, fresh: dict | None) -> None:
    """关键快照一致性（M-02-R1）：远端操作所依据的订单关键字段若与
    当前订单不一致，说明执行期间订单已被调整——不许按旧快照提交
    权益，转人工核实。付款状态/订单类型由 _check_bindings 以当前
    订单复核并给专属错误码，不在此重复判定。"""
    if fresh is None:
        raise _ManualReview("ORDER_MISSING")
    for field in _SNAPSHOT_FIELDS:
        if snapshot.get(field) != fresh.get(field):
            raise _ManualReview("ORDER_SNAPSHOT_DIVERGED")


def _step_record(
    conn: sqlite3.Connection,
    job: dict,
    order: dict,
    domain: str,
    worker_id: str,
    epoch: int,
    principal_id: str,
    now: datetime,
) -> str:
    """权益落账＋订单完成＋任务成功：同一事务原子提交（M-03）。

    事务内顺序：执行权栅栏 → **重新读取当前订单**并做关键快照一致
    性检查（M-02-R1：远端开户期间订单被调整为不可交付时，绝不按旧
    PAID 快照提交权益）→ 以当前订单跑归属链复核（M-02）→ 账户/
    订阅/账本/交接/锁/通知落账 → 凭据销毁确认（M-05）→ 订单
    COMPLETED → 任务 SUCCEEDED 条件更新 → 最终步骤记录。任一步
    失败整体回滚。重复执行凭 order 既有行与 entitlement 唯一键
    幂等收敛。
    """
    order_no = order["order_no"]
    with immediate(conn):
        _guard(conn, job["job_id"], worker_id, epoch, now)
        fresh = orders_mod.get_order(conn, order_no)
        _assert_snapshot_current(order, fresh)
        order = fresh
        starts = now
        expires = _add_months(now, int(order["duration_months"]))
        pre = _check_bindings(conn, order, domain)
        existing = conn.execute(
            "SELECT * FROM mail_accounts WHERE order_id=?", (order_no,)
        ).fetchone()
        if existing is not None:
            account_id = str(existing["id"])
        else:
            account_id = uuid.uuid4().hex
            tombstone = conn.execute(
                "SELECT MAX(ownership_epoch) AS ownership_epoch FROM tombstones WHERE normalized_address=?",
                (order["normalized_address"],),
            ).fetchone()
            epoch_for_address = (tombstone["ownership_epoch"] or 0) + 1
            conn.execute(
                "INSERT INTO mail_accounts (id, normalized_address, "
                "stalwart_principal_id, customer_id, order_id, "
                "recovery_identity_id, quota_bytes, capacity_generation, "
                "ownership_epoch, sending_tier, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, 'L1', 'ACTIVE', ?, ?)",
                (
                    account_id,
                    order["normalized_address"],
                    principal_id,
                    order["customer_id"],
                    order_no,
                    order.get("recovery_identity_id"),
                    int(order["quota_bytes"]),
                    epoch_for_address,
                    utc_iso(now),
                    utc_iso(now),
                ),
            )
            conn.execute(
                "INSERT INTO subscriptions (id, account_id, order_id, plan_code, "
                "plan_version, quota_bytes, starts_at, expires_at, status, "
                "created_at, anchor_jst) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
                "'ACTIVE', ?, ?)",
                (
                    uuid.uuid4().hex,
                    account_id,
                    order_no,
                    order["plan_code"],
                    int(order["plan_version"]),
                    int(order["quota_bytes"]),
                    utc_iso(starts),
                    utc_iso(expires),
                    utc_iso(now),
                    _jst_iso(starts),
                ),
            )
            lifecycle.ensure_price_lock(conn, account_id, order, starts, now)
            conn.execute(
                "INSERT OR IGNORE INTO entitlement_ledger (id, account_id, "
                "order_id, entry_type, quota_bytes, starts_at, expires_at, "
                "idempotency_key, created_at) VALUES (?, ?, ?, 'PROVISION', "
                "?, ?, ?, ?, ?)",
                (
                    uuid.uuid4().hex,
                    account_id,
                    order_no,
                    int(order["quota_bytes"]),
                    utc_iso(starts),
                    utc_iso(expires),
                    f"{order_no}:PROVISION",
                    utc_iso(now),
                ),
            )
            reservation = pre["reservation"]
            if reservation["status"] == "PAID":
                ok = capacity.handover_paid_reservation(
                    conn, reservation["id"], account_id, now
                )
                if not ok:
                    raise RuntimeError("容量交接失败（预留状态异常）")
            handed = conn.execute(
                "SELECT handover_generation FROM capacity_reservations WHERE id=?",
                (reservation["id"],),
            ).fetchone()
            conn.execute(
                "UPDATE mail_accounts SET capacity_generation=? WHERE id=?",
                (
                    int(handed["handover_generation"])
                    if handed and handed["handover_generation"] is not None
                    else None,
                    account_id,
                ),
            )
            if not claims.convert_paid_to_account_claim(
                conn, order["normalized_address"], order_no, account_id, now
            ):
                raise RuntimeError("锁名转归属失败")
            conn.execute(
                "INSERT INTO notification_outbox (id, kind, recipient, "
                "payload_json, status, created_at) VALUES (?, "
                "'PROVISIONED_WELCOME', ?, ?, 'PENDING', ?)",
                (
                    uuid.uuid4().hex,
                    pre["identity"]["email"],
                    json.dumps(
                        {
                            "address": f"{order['normalized_address']}@{domain}",
                            "plan_code": order["plan_code"],
                            "starts_at": utc_iso(starts),
                            "expires_at": utc_iso(expires),
                            "login_url": LOGIN_URL,
                        }
                    ),
                    utc_iso(now),
                ),
            )
            # E2 运营通知（SALES-07）：开通收敛与欢迎信同一事务入队。
            telegram_notify.enqueue_ops_event(
                conn,
                event=telegram_notify.EVENT_PROVISIONED,
                order_no=order_no,
                address_local=order["normalized_address"],
                at=now,
                expires_on=expires.astimezone(JST).date().isoformat(),
                renewal=False,
            )
            # 恢复邮箱验证后移（2026-12-06 主人改令）：开通完成时，
            # 身份仍未验证才签发验证令牌——令牌只发恢复邮箱，新
            # 邮箱内标记信只有非凭据句柄（R5/M-01），与开通收尾
            # 同一事务。冷却冲突只
            # 出现在极短时间内重入本步的边角情形：既有未消费令牌的
            # 恢复邮箱信仍有效，吞掉冷却错误不拦开通收尾。
            if not verification.is_verified(pre["identity"]):
                try:
                    verification.start_verification(
                        conn,
                        pre["identity"]["id"],
                        now,
                        also_deliver_to=(
                            f"{order['normalized_address']}@{domain}"
                        ),
                    )
                except verification.CooldownError:
                    pass
        _ensure_preset_destroyed(conn, order_no, now)
        orders_mod.set_fulfillment(
            conn, order_no, "COMPLETED", now,
            order_status="COMPLETED", account_id=account_id,
        )
        cur = conn.execute(
            "UPDATE provisioning_jobs SET job_status='SUCCEEDED', "
            "current_step='DONE', lease_owner=NULL, lease_expires_at=NULL, "
            "last_error_code=NULL, updated_at=? WHERE job_id=? "
            "AND lease_owner=? AND execution_epoch=? AND job_status='RUNNING'",
            (utc_iso(now), job["job_id"], worker_id, epoch),
        )
        if cur.rowcount != 1:
            raise _LostExecution()
        conn.execute(
            "INSERT OR REPLACE INTO provisioning_steps (job_id, step_no, "
            "step_name, status, detail, at) VALUES (?, 6, ?, 'OK', ?, ?)",
            (
                job["job_id"],
                STEP_RECORD,
                json.dumps({"principal_id": principal_id}),
                utc_iso(now),
            ),
        )
        _audit(
            conn, "system", "PROVISIONING_SUCCEEDED", order_no,
            {"job_id": job["job_id"], "principal_id": principal_id}, now,
        )
    return account_id


def _converge_already_delivered(
    conn: sqlite3.Connection,
    job: dict,
    order: dict,
    worker_id: str,
    epoch: int,
    now: datetime,
) -> bool:
    """恢复入口的已交付识别（M-03）：订单已 COMPLETED 且账户行在，
    则任务只需收敛到 SUCCEEDED（同事务条件更新），不重跑开户前置，
    更不许改判失败。状态不一致（完成标记与账户行缺一）转人工。"""
    mail = conn.execute(
        "SELECT id FROM mail_accounts WHERE order_id=?", (order["order_no"],)
    ).fetchone()
    if order["fulfillment_status"] == "COMPLETED" and mail is not None:
        with immediate(conn):
            _guard(conn, job["job_id"], worker_id, epoch, now)
            cur = conn.execute(
                "UPDATE provisioning_jobs SET job_status='SUCCEEDED', "
                "current_step='DONE', lease_owner=NULL, lease_expires_at=NULL, "
                "updated_at=? WHERE job_id=? AND lease_owner=? "
                "AND execution_epoch=? AND job_status='RUNNING'",
                (utc_iso(now), job["job_id"], worker_id, epoch),
            )
            if cur.rowcount != 1:
                raise _LostExecution()
        return True
    if order["fulfillment_status"] == "COMPLETED" and mail is None:
        raise _ManualReview("DELIVERY_STATE_INCONSISTENT")
    return False


# ---- 执行器 ----


def _resolve_tick(now: datetime | None, clock):
    """执行时钟解析（M-01-R1-R1）：显式 clock 优先；显式传入 now 视为
    主动注入的固定时钟（仅测试/受控回放）；两者皆省略时默认真实
    UTC 时钟——正式入口绝不因省略参数退回固定启动时间模式。"""
    if clock is not None:
        return clock
    if now is not None:
        return lambda: now
    return utc_now


def run_job(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job_id: str,
    worker_id: str,
    now: datetime | None = None,
    domain: str = DEFAULT_DOMAIN,
    clock=None,
) -> str:
    """执行一个开户任务。返回任务最终/本次状态（含 LOST_EXECUTION）。

    时间口径（M-01-R1/R1-R1）：执行全程的栅栏/续租/写入一律经
    tick() 取当前时刻（见 _resolve_tick：默认真实时钟）。绝不全链
    复用启动时间判断租约有效性：租约在执行中真实过期时，本执行者
    必须停手（LOST_EXECUTION），任务留待重新领取，不许续租复活。
    """
    tick = _resolve_tick(now, clock)
    epoch = _claim_job(conn, job_id, worker_id, tick())
    if epoch is None:
        current = get_job(conn, job_id)
        return current["job_status"] if current else "UNKNOWN"
    job = get_job(conn, job_id)
    order = orders_mod.get_order(conn, job["order_id"])
    if order is None:
        return _failed(conn, job, worker_id, epoch, tick(), "ORDER_MISSING")
    try:
        if _converge_already_delivered(conn, job, order, worker_id, epoch, tick()):
            return "SUCCEEDED"
        _check_bindings(conn, order, domain)
        _record_step(conn, job_id, worker_id, epoch, 1, STEP_PRECONDITIONS, "OK", {}, tick())
        adopted = _step_authoritative(conn, client, job, order, domain)
        _record_step(
            conn, job_id, worker_id, epoch, 2, STEP_AUTHORITATIVE, "OK",
            {"adopted": adopted}, tick(),
        )
        if adopted is not None:
            principal_id = adopted
            if job.get("stalwart_principal_id") != principal_id:
                with immediate(conn):
                    _guard(conn, job_id, worker_id, epoch, tick())
                    conn.execute(
                        "UPDATE provisioning_jobs SET stalwart_principal_id=? "
                        "WHERE job_id=? AND lease_owner=? AND execution_epoch=?",
                        (principal_id, job_id, worker_id, epoch),
                    )
        else:
            # 首次远端创建前重读订单并复核交付资格（M-02-R1）
            fresh = orders_mod.get_order(conn, job["order_id"])
            _assert_snapshot_current(order, fresh)
            _check_bindings(conn, fresh, domain)
            principal_id = _step_create(
                conn, client, job, fresh, domain, worker_id, epoch, tick(), tick
            )
            order = fresh
        _record_step(
            conn, job_id, worker_id, epoch, 3, STEP_CREATE, "OK",
            {"principal_id": principal_id}, tick(),
        )
        _step_quota_and_verify(
            conn, client, job, order, domain, worker_id, epoch, tick(),
            principal_id, tick,
        )
        _record_step(conn, job_id, worker_id, epoch, 4, STEP_QUOTA, "OK", {}, tick())
        _record_step(conn, job_id, worker_id, epoch, 5, STEP_VERIFY, "OK", {}, tick())
        _renew_lease(conn, job_id, worker_id, epoch, tick())
        _step_record(conn, job, order, domain, worker_id, epoch, principal_id, tick())
    except _LostExecution:
        return "LOST_EXECUTION"
    except _ManualReview as exc:
        try:
            return _manual_review(conn, job, worker_id, epoch, tick(), exc.code)
        except _LostExecution:
            return "LOST_EXECUTION"
    except _Failed as exc:
        try:
            return _failed(conn, job, worker_id, epoch, tick(), exc.code)
        except _LostExecution:
            return "LOST_EXECUTION"
    except StalwartUnavailable as exc:
        fresh = get_job(conn, job_id)
        unknown = not (fresh and fresh.get("stalwart_principal_id"))
        try:
            return _fail_or_retry(
                conn, job, worker_id, epoch, tick(),
                f"UNAVAILABLE:{type(exc).__name__}", unknown=unknown,
            )
        except _LostExecution:
            return "LOST_EXECUTION"
    except StalwartRejected:
        try:
            return _failed(conn, job, worker_id, epoch, tick(), "STALWART_REJECTED")
        except _LostExecution:
            return "LOST_EXECUTION"
    except StalwartMethodError:
        try:
            return _fail_or_retry(conn, job, worker_id, epoch, tick(), "STALWART_METHOD_ERROR")
        except _LostExecution:
            return "LOST_EXECUTION"
    except Exception as exc:  # 单个毒任务不许拖垮队列：按可重试失败收敛
        try:
            return _fail_or_retry(
                conn, job, worker_id, epoch, tick(),
                f"UNEXPECTED:{type(exc).__name__}",
            )
        except _LostExecution:
            return "LOST_EXECUTION"
    return "SUCCEEDED"


def run_due_jobs(
    conn: sqlite3.Connection,
    client: StalwartClient,
    worker_id: str,
    now: datetime | None = None,
    domain: str = DEFAULT_DOMAIN,
    clock=None,
) -> list[tuple[str, str]]:
    """领取并执行全部到期任务，返回 [(job_id, 状态)]。

    逐个任务以 tick() 判断到期并领取（M-01-R1）：连续处理多个任务
    时不共享过时的起始时间；时钟解析同 _resolve_tick（默认真实
    时钟，M-01-R1-R1）。
    """
    tick = _resolve_tick(now, clock)
    rows = conn.execute(
        "SELECT job_id, job_status, next_retry_at, lease_expires_at "
        "FROM provisioning_jobs WHERE job_status IN "
        "('PENDING', 'RETRY_WAIT', 'UNKNOWN', 'RUNNING')"
    ).fetchall()
    results: list[tuple[str, str]] = []
    for row in rows:
        moment = tick()
        status = row["job_status"]
        if status in ("RETRY_WAIT", "UNKNOWN") and row["next_retry_at"]:
            if parse_iso(row["next_retry_at"]) > moment:
                continue
        if status == "RUNNING" and row["lease_expires_at"]:
            if parse_iso(row["lease_expires_at"]) > moment:
                continue
        results.append(
            (
                row["job_id"],
                # 传已解析的 tick 而非原始 clock（M-01-R1-R1-R1）：否则
                # run_job 会按 now=moment 解析成固定时钟，队列入口的
                # 实时时钟在下传时丢失，整个 Saga 退回固定时间模式。
                run_job(
                    conn, client, row["job_id"], worker_id, moment, domain,
                    clock=tick,
                ),
            )
        )
    return results


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
