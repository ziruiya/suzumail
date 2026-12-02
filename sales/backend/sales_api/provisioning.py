"""自动开户链（契约 §E 12 步 Saga；§J SALES-02 验收：可重试、可对账、
不覆盖已有账户、不泄露密码）。

形态：provisioning_jobs 任务队列＋单执行者租约。付款确认事件经
enqueue_provisioning 幂等入队（order_id UNIQUE，重复投递不重复建户）；
run_due_jobs 领取到期任务执行。步骤全部幂等，靠三条硬规则保安全：

1. 建户前最终权威查重（直查 Stalwart，不信投影）：地址被他人主体
   占用 → MANUAL_REVIEW，绝不覆盖、绝不动他人凭据；
2. 我方主体可核验标记：建户 description 写 `suzumail-sales order
   <order_no>`；写请求结果未知（超时）时，下轮靠标记认领自己建的
   主体（接管），认不了 → 人工核实，绝不盲目重建；
3. 权益只记一次：mail_accounts / subscriptions / entitlement_ledger /
   容量交接 / 锁名转归属 / 预置销毁在同一个 BEGIN IMMEDIATE 事务内
   落地，entitlement 以 '<order_no>:PROVISION' 唯一键兜底。

重试：传输类失败按 30s/2m/5m/15m/30m 退避、最多 5 次重试（共 6 次
执行）；配置/权限类被拒不盲重试，直接 FAILED 并写告警审计；
结果未知进 UNKNOWN，靠对账接管恢复。密码与哈希不进日志/审计/步骤
detail（detail 只记主体 id、配额、错误码等脱敏摘要）。
"""

from __future__ import annotations

import calendar
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import capacity, claims, credentials, orders as orders_mod, verification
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


def order_marker(order_no: str) -> str:
    """建户主体上的可核验归属标记（§E 受控单写入入口＋主体记录保归属）。"""
    return f"suzumail-sales order {order_no}"


def _add_months(dt: datetime, months: int) -> datetime:
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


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


def _record_step(
    conn: sqlite3.Connection,
    job_id: str,
    step_no: int,
    step_name: str,
    status: str,
    detail: dict | None,
    now: datetime,
) -> None:
    with immediate(conn):
        conn.execute(
            "INSERT OR REPLACE INTO provisioning_steps (job_id, step_no, "
            "step_name, status, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, step_no, step_name, status, json.dumps(detail or {}), utc_iso(now)),
        )
        conn.execute(
            "UPDATE provisioning_jobs SET current_step=?, updated_at=? WHERE job_id=?",
            (step_name, utc_iso(now), job_id),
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
    """付款确认事件 → 幂等入队。重复投递返回既有 job_id，不重复建任务。

    前置：订单存在且 payment_status=PAID（资金事实已持久化后才许入队）。
    """
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise ValueError("订单不存在")
    if order["payment_status"] != "PAID":
        raise ValueError("订单未确认付款，不得入队开户")
    existing = get_job_by_order(conn, order_no)
    if existing is not None:
        return str(existing["job_id"])
    job_id = uuid.uuid4().hex
    ts = utc_iso(now)
    with immediate(conn):
        conn.execute(
            "INSERT INTO provisioning_jobs (job_id, order_id, operation_id, "
            "target_address, job_status, created_at, updated_at) "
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
        _audit(conn, "system", "PROVISIONING_ENQUEUED", order_no, {}, now)
    orders_mod.set_fulfillment(
        conn, order_no, "PROVISIONING", now, order_status="PROVISIONING"
    )
    return job_id


def _set_job_state(
    conn: sqlite3.Connection,
    job_id: str,
    status: str,
    now: datetime,
    *,
    error_code: str | None = None,
    next_retry_at: datetime | None = None,
) -> None:
    with immediate(conn):
        conn.execute(
            "UPDATE provisioning_jobs SET job_status=?, last_error_code=?, "
            "last_error_at=?, next_retry_at=?, lease_owner=NULL, "
            "lease_expires_at=NULL, updated_at=? WHERE job_id=?",
            (
                status,
                error_code,
                utc_iso(now) if error_code else None,
                utc_iso(next_retry_at) if next_retry_at else None,
                utc_iso(now),
                job_id,
            ),
        )


def _fail_or_retry(
    conn: sqlite3.Connection,
    job: dict,
    now: datetime,
    error_code: str,
    *,
    unknown: bool = False,
) -> str:
    """传输类失败的统一处置：未用尽重试 → RETRY_WAIT/UNKNOWN＋退避；
    用尽 → FAILED＋订单 PROVISION_FAILED＋告警审计。返回最终状态。"""
    attempt = int(job["attempt_count"])
    if attempt < MAX_ATTEMPTS:
        delay = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
        status = "UNKNOWN" if unknown else "RETRY_WAIT"
        _set_job_state(
            conn,
            job["job_id"],
            status,
            now,
            error_code=error_code,
            next_retry_at=now + timedelta(seconds=delay),
        )
        return status
    _set_job_state(conn, job["job_id"], "FAILED", now, error_code=error_code)
    orders_mod.set_fulfillment(conn, job["order_id"], "PROVISION_FAILED", now)
    with immediate(conn):
        _audit(
            conn,
            "system",
            "PROVISIONING_ALERT",
            job["order_id"],
            {"job_id": job["job_id"], "error_code": error_code, "outcome": "FAILED"},
            now,
        )
    return "FAILED"


def _manual_review(
    conn: sqlite3.Connection, job: dict, now: datetime, code: str
) -> str:
    _set_job_state(conn, job["job_id"], "MANUAL_REVIEW", now, error_code=code)
    orders_mod.set_fulfillment(conn, job["order_id"], "MANUAL_REVIEW", now)
    with immediate(conn):
        _audit(
            conn,
            "system",
            "PROVISIONING_ALERT",
            job["order_id"],
            {"job_id": job["job_id"], "error_code": code, "outcome": "MANUAL_REVIEW"},
            now,
        )
    return "MANUAL_REVIEW"


def _failed(conn: sqlite3.Connection, job: dict, now: datetime, code: str) -> str:
    _set_job_state(conn, job["job_id"], "FAILED", now, error_code=code)
    orders_mod.set_fulfillment(conn, job["order_id"], "PROVISION_FAILED", now)
    with immediate(conn):
        _audit(
            conn,
            "system",
            "PROVISIONING_ALERT",
            job["order_id"],
            {"job_id": job["job_id"], "error_code": code, "outcome": "FAILED"},
            now,
        )
    return "FAILED"


# ---- 各步骤（全部幂等） ----


def _step_preconditions(
    conn: sqlite3.Connection, job: dict, order: dict
) -> dict:
    """验地址归属与容量预留（§E 步 2）：锁、预留、恢复邮箱三样齐备。"""
    claim = claims.get_claim(conn, order["normalized_address"])
    if (
        claim is None
        or claim["claim_type"] != "PAID_PROVISIONING"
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
    if reservation is None or reservation["status"] not in ("PAID", "HANDED_OVER"):
        raise _ManualReview("CAPACITY_RESERVATION_MISSING")
    if int(reservation["quota_bytes"]) != int(order["quota_bytes"]):
        raise _ManualReview("CAPACITY_QUOTA_MISMATCH")
    identity = verification.get_identity(conn, order.get("recovery_identity_id") or "")
    if not verification.is_verified(identity):
        raise _ManualReview("RECOVERY_EMAIL_UNVERIFIED")
    return {"claim": claim, "reservation": reservation, "identity": identity}


def _step_authoritative(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
) -> str | None:
    """最终权威查重＋接管判定。返回已归属的主体 id（我方既有）或 None（可建）。

    他人主体 → _ManualReview；我方主体（job 已记 id／本订单 mail_accounts
    行／description 标记相符）→ 接管继续，绝不重建。
    """
    full_address = f"{order['normalized_address']}@{domain}"
    owner = client.find_address_owner(full_address)
    if owner is None:
        return None
    if job.get("stalwart_principal_id") == owner.principal_id:
        return owner.principal_id
    row = conn.execute(
        "SELECT stalwart_principal_id FROM mail_accounts WHERE order_id=?",
        (order["order_no"],),
    ).fetchone()
    if row is not None and row["stalwart_principal_id"] == owner.principal_id:
        return owner.principal_id
    if owner.kind in ("account", "account_alias"):
        account = client.get_account(owner.principal_id)
        if account is not None and account.get("description") == order_marker(
            order["order_no"]
        ):
            return owner.principal_id
    raise _ManualReview("ADDRESS_OWNED_BY_OTHER")


def _step_create(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
    now: datetime,
) -> str:
    """建户并导入预置哈希；建成（或被拒后查实已建）立即落主体 id。"""
    phc = credentials.take_preset_for_import(conn, order["order_no"], now)
    if phc is None:
        # 首试已取用（崩溃恢复）：哈希仍在（销毁前）则复用同一材料重试，
        # 地址归属已由权威查重把关，不会导入到他人主体。
        phc = credentials.peek_preset_hash(conn, order["order_no"])
    if phc is None:
        raise _Failed("CREDENTIAL_PRESET_MISSING")
    domain_id = client.domain_id_for(domain)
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
        conn.execute(
            "UPDATE provisioning_jobs SET stalwart_principal_id=?, updated_at=? "
            "WHERE job_id=?",
            (principal_id, utc_iso(now), job["job_id"]),
        )
    return principal_id


def _step_quota_and_verify(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job: dict,
    order: dict,
    domain: str,
    principal_id: str,
) -> dict:
    """配额读回一致（§E 步 6）＋账户可用条件核验（步 10）。"""
    account = client.get_account(principal_id)
    if account is None:
        raise StalwartUnavailable("建户后读回不到主体")
    quota = client.disk_quota_of(account)
    if quota != int(order["quota_bytes"]):
        client.set_disk_quota(principal_id, int(order["quota_bytes"]))
        account = client.get_account(principal_id)
        if account is None:
            raise StalwartUnavailable("配额修正后读回不到主体")
        quota = client.disk_quota_of(account)
    if quota != int(order["quota_bytes"]):
        raise _ManualReview("QUOTA_READBACK_MISMATCH")
    expected_email = f"{order['normalized_address']}@{domain}"
    if str(account.get("emailAddress") or "").lower() != expected_email:
        raise _ManualReview("ACCOUNT_ADDRESS_MISMATCH")
    roles = account.get("roles") or {}
    if roles.get("@type") == "Admin":
        raise _ManualReview("ACCOUNT_ROLE_UNEXPECTED")
    if not account.get("credentials"):
        raise _ManualReview("ACCOUNT_CREDENTIAL_MISSING")
    return account


def _step_record(
    conn: sqlite3.Connection,
    job: dict,
    order: dict,
    pre: dict,
    principal_id: str,
    now: datetime,
    domain: str,
) -> str:
    """权益落账（§E 步 9/11）：单事务内写账户/订阅/账本/交接/锁/通知。

    重复执行（恢复重跑）凭 order 既有行与 entitlement 唯一键幂等收敛，
    权益只记一次。
    """
    order_no = order["order_no"]
    starts = now
    expires = _add_months(now, int(order["duration_months"]))
    with immediate(conn):
        existing = conn.execute(
            "SELECT * FROM mail_accounts WHERE order_id=?", (order_no,)
        ).fetchone()
        if existing is not None:
            account_id = str(existing["id"])
        else:
            account_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO mail_accounts (id, normalized_address, "
                "stalwart_principal_id, customer_id, order_id, "
                "recovery_identity_id, quota_bytes, capacity_generation, "
                "ownership_epoch, sending_tier, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, 'L1', 'ACTIVE', ?, ?)",
                (
                    account_id,
                    order["normalized_address"],
                    principal_id,
                    order["customer_id"],
                    order_no,
                    order.get("recovery_identity_id"),
                    int(order["quota_bytes"]),
                    utc_iso(now),
                    utc_iso(now),
                ),
            )
            conn.execute(
                "INSERT INTO subscriptions (id, account_id, order_id, plan_code, "
                "plan_version, quota_bytes, starts_at, expires_at, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)",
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
                ),
            )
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
        # 预置销毁与订单完成都只许在落账齐全后发生（同事务）
        credentials.destroy_preset(conn, order_no, now)
        orders_mod.set_fulfillment(
            conn, order_no, "COMPLETED", now,
            order_status="COMPLETED", account_id=account_id,
        )
        _audit(
            conn,
            "system",
            "PROVISIONING_SUCCEEDED",
            order_no,
            {"job_id": job["job_id"], "principal_id": principal_id},
            now,
        )
    return account_id


# ---- 执行器 ----


def run_job(
    conn: sqlite3.Connection,
    client: StalwartClient,
    job_id: str,
    worker_id: str,
    now: datetime,
    domain: str = DEFAULT_DOMAIN,
) -> str:
    """执行一个开户任务（单执行者租约）。返回任务最终/本次状态。"""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError("任务不存在")
    if job["job_status"] in ("SUCCEEDED", "FAILED", "MANUAL_REVIEW"):
        return job["job_status"]
    if job["job_status"] in ("RETRY_WAIT", "UNKNOWN") and job["next_retry_at"]:
        if parse_iso(job["next_retry_at"]) > now:
            return job["job_status"]
    if job["job_status"] == "RUNNING" and job["lease_expires_at"]:
        if parse_iso(job["lease_expires_at"]) > now and job["lease_owner"] != worker_id:
            return "RUNNING"
    # 取租约（单执行者）：epoch 递增，旧持有者的迟到写入以 epoch 为界
    with immediate(conn):
        conn.execute(
            "UPDATE provisioning_jobs SET job_status='RUNNING', lease_owner=?, "
            "lease_expires_at=?, execution_epoch=execution_epoch+1, "
            "attempt_count=attempt_count+1, updated_at=? WHERE job_id=?",
            (
                worker_id,
                utc_iso(now + timedelta(seconds=LEASE_SECONDS)),
                utc_iso(now),
                job_id,
            ),
        )
    job = get_job(conn, job_id)
    order = orders_mod.get_order(conn, job["order_id"])
    if order is None:
        return _failed(conn, job, now, "ORDER_MISSING")
    try:
        pre = _step_preconditions(conn, job, order)
        _record_step(conn, job_id, 1, STEP_PRECONDITIONS, "OK", {}, now)
        adopted = _step_authoritative(conn, client, job, order, domain)
        _record_step(
            conn, job_id, 2, STEP_AUTHORITATIVE, "OK",
            {"adopted": adopted}, now,
        )
        if adopted is not None:
            principal_id = adopted
            if job.get("stalwart_principal_id") != principal_id:
                with immediate(conn):
                    conn.execute(
                        "UPDATE provisioning_jobs SET stalwart_principal_id=? "
                        "WHERE job_id=?",
                        (principal_id, job_id),
                    )
        else:
            principal_id = _step_create(conn, client, job, order, domain, now)
        _record_step(
            conn, job_id, 3, STEP_CREATE, "OK", {"principal_id": principal_id}, now
        )
        _step_quota_and_verify(conn, client, job, order, domain, principal_id)
        _record_step(conn, job_id, 4, STEP_QUOTA, "OK", {}, now)
        _record_step(conn, job_id, 5, STEP_VERIFY, "OK", {}, now)
        _step_record(conn, job, order, pre, principal_id, now, domain)
        _record_step(conn, job_id, 6, STEP_RECORD, "OK", {}, now)
    except _ManualReview as exc:
        return _manual_review(conn, job, now, exc.code)
    except _Failed as exc:
        return _failed(conn, job, now, exc.code)
    except StalwartUnavailable as exc:
        # 结果未知只可能发生在写路径（建户）：标 UNKNOWN 走对账接管；
        # 读路径的不可用按普通可重试失败处理。
        unknown = job.get("stalwart_principal_id") is None and get_job(
            conn, job_id
        ).get("stalwart_principal_id") is None
        return _fail_or_retry(
            conn, job, now, f"UNAVAILABLE:{type(exc).__name__}", unknown=unknown
        )
    except StalwartRejected:
        return _failed(conn, job, now, "STALWART_REJECTED")
    except StalwartMethodError:
        return _fail_or_retry(conn, job, now, "STALWART_METHOD_ERROR")
    _set_job_state(conn, job_id, "SUCCEEDED", now)
    return "SUCCEEDED"


def run_due_jobs(
    conn: sqlite3.Connection,
    client: StalwartClient,
    worker_id: str,
    now: datetime,
    domain: str = DEFAULT_DOMAIN,
) -> list[tuple[str, str]]:
    """领取并执行全部到期任务，返回 [(job_id, 状态)]。"""
    rows = conn.execute(
        "SELECT job_id, job_status, next_retry_at, lease_expires_at "
        "FROM provisioning_jobs WHERE job_status IN "
        "('PENDING', 'RETRY_WAIT', 'UNKNOWN', 'RUNNING')"
    ).fetchall()
    results: list[tuple[str, str]] = []
    for row in rows:
        status = row["job_status"]
        if status == "RETRY_WAIT" and row["next_retry_at"]:
            if parse_iso(row["next_retry_at"]) > now:
                continue
        if status == "UNKNOWN" and row["next_retry_at"]:
            if parse_iso(row["next_retry_at"]) > now:
                continue
        if status == "RUNNING" and row["lease_expires_at"]:
            if parse_iso(row["lease_expires_at"]) > now:
                continue
        results.append(
            (row["job_id"], run_job(conn, client, row["job_id"], worker_id, now, domain))
        )
    return results


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
