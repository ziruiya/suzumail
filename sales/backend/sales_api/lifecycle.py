"""契约 §F / SALES-06：租期推进、续租锁价与经审批的删除。"""

from __future__ import annotations

import calendar
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import claims, orders, pricing, remote_ops, telegram_notify, verification
from .db import immediate, parse_iso, utc_iso
from .stalwart_client import (
    StalwartError,
    StalwartMethodError,
    StalwartRejected,
    StalwartUnavailable,
    account_restrictions,
    expiry_credentials,
)

GRACE_PERMISSIONS = frozenset({"emailSend"})
# Serialized Permission names from crates/registry/src/schema/enums.rs.
SUSPENDED_PERMISSIONS = GRACE_PERMISSIONS | frozenset({
    "emailReceive",
    "jmapPushSubscriptionGet",
    "jmapPushSubscriptionCreate",
    "jmapPushSubscriptionUpdate",
    "jmapPushSubscriptionDestroy",
    "jmapMailboxGet",
    "jmapMailboxChanges",
    "jmapMailboxQuery",
    "jmapMailboxQueryChanges",
    "jmapMailboxCreate",
    "jmapMailboxUpdate",
    "jmapMailboxDestroy",
    "jmapThreadGet",
    "jmapThreadChanges",
    "jmapEmailGet",
    "jmapEmailChanges",
    "jmapEmailQuery",
    "jmapEmailQueryChanges",
    "jmapEmailCreate",
    "jmapEmailUpdate",
    "jmapEmailDestroy",
    "jmapEmailCopy",
    "jmapEmailImport",
    "jmapEmailParse",
    "jmapSearchSnippetGet",
    "jmapIdentityGet",
    "jmapIdentityChanges",
    "jmapIdentityCreate",
    "jmapIdentityUpdate",
    "jmapIdentityDestroy",
    "jmapEmailSubmissionGet",
    "jmapEmailSubmissionChanges",
    "jmapEmailSubmissionQuery",
    "jmapEmailSubmissionQueryChanges",
    "jmapEmailSubmissionCreate",
    "jmapEmailSubmissionUpdate",
    "jmapEmailSubmissionDestroy",
    "jmapVacationResponseGet",
    "jmapVacationResponseCreate",
    "jmapVacationResponseUpdate",
    "jmapVacationResponseDestroy",
    "jmapSieveScriptGet",
    "jmapSieveScriptQuery",
    "jmapSieveScriptValidate",
    "jmapSieveScriptCreate",
    "jmapSieveScriptUpdate",
    "jmapSieveScriptDestroy",
    "jmapPrincipalGet",
    "jmapPrincipalQuery",
    "jmapPrincipalChanges",
    "jmapPrincipalQueryChanges",
    "jmapPrincipalGetAvailability",
    "jmapQuotaGet",
    "jmapQuotaChanges",
    "jmapQuotaQuery",
    "jmapQuotaQueryChanges",
    "jmapBlobGet",
    "jmapBlobCopy",
    "jmapBlobLookup",
    "jmapBlobUpload",
    "jmapAddressBookGet",
    "jmapAddressBookChanges",
    "jmapAddressBookCreate",
    "jmapAddressBookUpdate",
    "jmapAddressBookDestroy",
    "jmapContactCardGet",
    "jmapContactCardChanges",
    "jmapContactCardQuery",
    "jmapContactCardQueryChanges",
    "jmapContactCardCreate",
    "jmapContactCardUpdate",
    "jmapContactCardDestroy",
    "jmapContactCardCopy",
    "jmapContactCardParse",
    "jmapFileNodeGet",
    "jmapFileNodeChanges",
    "jmapFileNodeQuery",
    "jmapFileNodeQueryChanges",
    "jmapFileNodeCreate",
    "jmapFileNodeUpdate",
    "jmapFileNodeDestroy",
    "jmapFileNodeCopy",
    "jmapShareNotificationGet",
    "jmapShareNotificationChanges",
    "jmapShareNotificationQuery",
    "jmapShareNotificationQueryChanges",
    "jmapShareNotificationCreate",
    "jmapShareNotificationUpdate",
    "jmapShareNotificationDestroy",
    "jmapCalendarGet",
    "jmapCalendarChanges",
    "jmapCalendarCreate",
    "jmapCalendarUpdate",
    "jmapCalendarDestroy",
    "jmapCalendarEventGet",
    "jmapCalendarEventChanges",
    "jmapCalendarEventQuery",
    "jmapCalendarEventQueryChanges",
    "jmapCalendarEventCreate",
    "jmapCalendarEventUpdate",
    "jmapCalendarEventDestroy",
    "jmapCalendarEventCopy",
    "jmapCalendarEventParse",
    "jmapCalendarEventNotificationGet",
    "jmapCalendarEventNotificationChanges",
    "jmapCalendarEventNotificationQuery",
    "jmapCalendarEventNotificationQueryChanges",
    "jmapCalendarEventNotificationCreate",
    "jmapCalendarEventNotificationUpdate",
    "jmapCalendarEventNotificationDestroy",
    "jmapParticipantIdentityGet",
    "jmapParticipantIdentityChanges",
    "jmapParticipantIdentityCreate",
    "jmapParticipantIdentityUpdate",
    "jmapParticipantIdentityDestroy",
    "jmapCoreEcho",
    "jmapMetadataGet",
    "jmapMetadataSet",
    "jmapMetadataPrivate",
})

GRACE_DAYS = 7
DELETION_DAYS = 30
LOCK_MONTHS = 36
LEASE_SECONDS = 300
RETRY_BACKOFF_SECONDS = (30, 120, 300, 900, 1800)
MAX_ATTEMPTS = 5
LOGIN_URL = "https://login.nopei.com"
JST = ZoneInfo("Asia/Tokyo")
_PHASES = ("ACTIVE", "GRACE", "SUSPENDED", "DELETION_PENDING")


class _LostExecution(Exception):
    """任务租约已被接管。"""


def _add_months(dt: datetime, months: int) -> datetime:
    local = dt.astimezone(JST)
    year_offset, month_index = divmod(local.month - 1 + months, 12)
    year, month = local.year + year_offset, month_index + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day).astimezone(timezone.utc)


def _add_months_anchored(anchor: datetime, base: datetime, months: int) -> datetime:
    anchor, base = anchor.astimezone(JST), base.astimezone(JST)
    offset = (base.year - anchor.year) * 12 + base.month - anchor.month
    return _add_months(anchor, offset + months)


_audit = remote_ops.audit


def _latest_subscription(conn, account_id) -> dict | None:
    row = conn.execute(
        "SELECT * FROM subscriptions WHERE account_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    return dict(row) if row else None


def _enqueue_notice(conn, identity_email, kind, payload, now):
    conn.execute(
        "INSERT INTO notification_outbox (id, kind, recipient, payload_json, status, created_at) "
        "VALUES (?, ?, ?, ?, 'PENDING', ?)",
        (uuid.uuid4().hex, kind, identity_email, json.dumps(payload), utc_iso(now)),
    )


def _notify_account(conn, account, kind, payload, now) -> bool:
    identity = verification.get_identity(conn, account["recovery_identity_id"])
    if not verification.is_verified(identity):
        return False
    _enqueue_notice(conn, identity["email"], kind, payload, now)
    return True


def _order_quote(conn, order):
    return conn.execute(
        "SELECT * FROM pricing_quotes WHERE quote_id=?", (order.get("quote_id"),)
    ).fetchone()


def _lock_snapshot_for_order(conn, order) -> tuple[str, int, int, int] | None:
    snapshot = _order_quote(conn, order)
    if not order.get("quote_id"):
        term_code = order.get("term_code")
        if term_code is None:
            terms = conn.execute(
                "SELECT DISTINCT term_code FROM term_discounts WHERE months=? LIMIT 2",
                (order["duration_months"],),
            ).fetchall()
            term_code = terms[0]["term_code"] if len(terms) == 1 else None
        candidates = conn.execute(
            "SELECT * FROM pricing_quotes WHERE normalized_address=? AND term_code=? "
            "AND quoted_amount_minor=? AND term_months=?",
            (order["normalized_address"], term_code, order["amount_minor"], order["duration_months"]),
        )
        created = parse_iso(order["created_at"])
        matches = [row for row in candidates
                   if abs((parse_iso(row["created_at"]) - created).total_seconds()) <= 600]
        snapshot = matches[0] if len(matches) == 1 else None
    if snapshot is None:
        return None
    return (
        snapshot["pricing_version"], snapshot["base_monthly_minor"],
        snapshot["feature_multiplier_bps"], snapshot["monthly_minor"],
    )


def _lock_history(conn, account_id, event, order, now, snapshot=None, detail=None):
    conn.execute(
        "INSERT INTO price_lock_history (id, account_id, event, pricing_version, "
        "base_monthly_minor, feature_multiplier_bps, monthly_minor, order_id, detail_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, account_id, event, *(snapshot or (None,) * 4),
         order["order_no"], json.dumps(detail or {}), utc_iso(now)),
    )


def _saved_snapshot(lock):
    if not lock or lock["price_lock_status"] == "PENDING_VERIFICATION":
        return None
    return tuple(lock[name] for name in (
        "original_pricing_version", "locked_base_monthly_minor",
        "locked_feature_multiplier_bps", "locked_monthly_minor",
    ))


def get_price_lock(conn, account_id) -> dict | None:
    row = conn.execute("SELECT * FROM price_locks WHERE account_id=?", (account_id,)).fetchone()
    return dict(row) if row else None


def start_price_lock(conn, account_id, order, starts_at, now, *, event="STARTED") -> dict:
    with immediate(conn):
        snapshot = _lock_snapshot_for_order(conn, order)
        status = "ACTIVE" if snapshot else "PENDING_VERIFICATION"
        source = ("quote" if order.get("quote_id") else "historical_match") if snapshot else "unverified"
        start = utc_iso(starts_at)
        expiry = utc_iso(_add_months(starts_at, LOCK_MONTHS))
        conn.execute(
            "INSERT OR REPLACE INTO price_locks (account_id, original_pricing_version, "
            "locked_base_monthly_minor, locked_feature_multiplier_bps, locked_monthly_minor, "
            "price_lock_started_at, price_lock_expires_at, continuous_since, price_lock_status, "
            "renewal_quote_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (account_id, *(snapshot or ("", 0, 0, 0)), start, expiry, start, status,
             utc_iso(now), utc_iso(now)),
        )
        recorded_event = event if snapshot else status
        _lock_history(conn, account_id, recorded_event, order, now, snapshot, {"source": source})
        _audit(conn, "system", "PRICE_LOCK_" + recorded_event, account_id, {
            "order_id": order["order_no"],
            "snapshot_source": source,
            "price_lock_expires_at": expiry,
        }, now)
        return get_price_lock(conn, account_id)


def ensure_price_lock(conn, account_id, order, starts_at, now) -> dict:
    with immediate(conn):
        return get_price_lock(conn, account_id) or start_price_lock(conn, account_id, order, starts_at, now)


def phase_of(sub, at: datetime) -> str:
    expires = parse_iso(sub["expires_at"])
    if at < expires:
        return "ACTIVE"
    if at < expires + timedelta(days=GRACE_DAYS):
        return "GRACE"
    if at < expires + timedelta(days=DELETION_DAYS):
        return "RETENTION"
    return "DELETION_PENDING"


def lock_applies(conn, account_id, sub, at: datetime) -> bool:
    lock = get_price_lock(conn, account_id)
    return bool(
        sub and lock and lock["price_lock_status"] == "ACTIVE"
        and at < parse_iso(lock["price_lock_expires_at"])
        and phase_of(sub, at) in ("ACTIVE", "GRACE")
    )


def enqueue_renewal(conn, order_no, now) -> str:
    with immediate(conn):
        order = orders.get_order(conn, order_no)
        if not order or order["order_type"] != "RENEWAL" or not order["account_id"]:
            raise ValueError("续租订单缺少账户绑定")
        existing = conn.execute("SELECT job_id FROM renewal_jobs WHERE order_id=?", (order_no,)).fetchone()
        if existing:
            return existing["job_id"]
        job_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO renewal_jobs (job_id, order_id, account_id, job_status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'PENDING', ?, ?)",
            (job_id, order_no, order["account_id"], utc_iso(now), utc_iso(now)),
        )
        return job_id


def _claim_job(conn, job_id, worker_id, now):
    with immediate(conn):
        return conn.execute(
            "UPDATE renewal_jobs SET job_status='RUNNING', lease_owner=?, lease_expires_at=?, "
            "execution_epoch=execution_epoch+1, attempt_count=attempt_count+1, updated_at=? "
            "WHERE job_id=? AND (job_status='PENDING' OR "
            "(job_status IN ('RETRY_WAIT', 'UNKNOWN') AND next_retry_at <= ?) OR "
            "(job_status='RUNNING' AND lease_expires_at <= ?)) AND job_id=("
            "SELECT j.job_id FROM renewal_jobs j JOIN orders o ON o.order_no=j.order_id "
            "WHERE j.account_id=renewal_jobs.account_id AND "
            "j.job_status IN ('PENDING', 'RUNNING', 'RETRY_WAIT', 'UNKNOWN') "
            "ORDER BY o.paid_at, j.created_at, j.rowid LIMIT 1) RETURNING *",
            (worker_id, utc_iso(now + timedelta(seconds=LEASE_SECONDS)),
             utc_iso(now), job_id, utc_iso(now), utc_iso(now)),
        ).fetchone()


def _guard(conn, job, now):
    row = conn.execute(
        "SELECT 1 FROM renewal_jobs WHERE job_id=? AND job_status='RUNNING' "
        "AND lease_owner=? AND execution_epoch=? AND lease_expires_at>?",
        (job["job_id"], job["lease_owner"], job["execution_epoch"], utc_iso(now)),
    ).fetchone()
    if row is None:
        raise _LostExecution()


def _finish_job(conn, job, status, now, error=None, retry_at=None):
    changed = conn.execute(
        "UPDATE renewal_jobs SET job_status=?, lease_owner=NULL, lease_expires_at=NULL, "
        "next_retry_at=?, last_error_code=?, last_error_at=?, updated_at=? WHERE job_id=? "
        "AND job_status='RUNNING' AND lease_owner=? AND execution_epoch=?",
        (status, utc_iso(retry_at) if retry_at else None, error,
         utc_iso(now) if error else None, utc_iso(now),
         job["job_id"], job["lease_owner"], job["execution_epoch"]),
    )
    if changed.rowcount != 1:
        raise _LostExecution()


def _manual_review(conn, job, error, now, status="MANUAL_REVIEW"):
    _finish_job(conn, job, status, now, error)
    orders.set_fulfillment(conn, job["order_id"], "MANUAL_REVIEW", now)
    _audit(conn, job["lease_owner"], "RENEWAL_" + status, job["order_id"], {"reason": error}, now)
    # E3 运营通知（SALES-07 R2 / M-07）：续租执行失败/转人工是正式
    # 业务入口，R1 未接入——订单进 MANUAL_REVIEW 的同一事务入队。
    _order = orders.get_order(conn, job["order_id"])
    if _order is not None:
        telegram_notify.enqueue_ops_event(
            conn,
            event=telegram_notify.EVENT_MANUAL_REVIEW,
            order_no=job["order_id"],
            address_local=_order["normalized_address"],
            at=now,
            reason=f"RENEWAL_{status}:{error}",
        )


def _defer_job(conn, job, now, reason):
    conn.execute("UPDATE renewal_jobs SET attempt_count=attempt_count-1 WHERE job_id=?",
                 (job["job_id"],))
    status = "UNKNOWN" if reason == "REMOTE_OP_PENDING" else "RETRY_WAIT"
    _finish_job(conn, job, status, now, reason, now + timedelta(seconds=RETRY_BACKOFF_SECONDS[0]))


def _fail_or_retry(conn, job, exc, now):
    with immediate(conn):
        _guard(conn, job, now)
        error = type(exc).__name__
        op = remote_ops.pending(conn, job["account_id"])
        uncertain = op and op["op_ref"] == job["order_id"] and op["state"] == "UNKNOWN"
        if not uncertain and isinstance(exc, StalwartRejected):
            _manual_review(conn, job, error, now)
        elif not uncertain and job["attempt_count"] >= MAX_ATTEMPTS:
            _manual_review(conn, job, error, now, "FAILED")
        else:
            # Reconcile an uncertain final attempt before settling the job.
            step = min(job["attempt_count"], MAX_ATTEMPTS) - 1
            retry_at = now + timedelta(seconds=RETRY_BACKOFF_SECONDS[step])
            status = "UNKNOWN" if uncertain else "RETRY_WAIT"
            _finish_job(conn, job, status, now, error, retry_at)
            _audit(conn, job["lease_owner"], "RENEWAL_" + status, job["order_id"],
                   {"reason": error}, now)


def _converge_renewal(conn, job, order, account, sub, op, now, address):
    """Business convergence for a RENEWAL_APPLY op whose remote write
    is confirmed applied: finish the op, roll the subscription, the
    entitlement ledger, the price lock, and the order/job states.

    Shared by the renewal worker (its own write confirmed by readback
    in _apply_renewal) and by resolve_remote_op (an operator APPLIED
    resolution backed by a consumed termination record) — exactly one
    convergence path, so an evidence resolution cannot drift from the
    worker's semantics or merely close the op record.
    """
    _finish_restriction_op(conn, op, now)
    paid_at = parse_iso(order["paid_at"])
    phase = phase_of(sub, paid_at)
    continuity = phase in ("ACTIVE", "GRACE")
    months = order["duration_months"]
    if continuity:
        starts = parse_iso(sub["expires_at"])
        anchor = sub["anchor_jst"] or parse_iso(sub["starts_at"]).astimezone(JST).isoformat()
        expires = _add_months_anchored(parse_iso(anchor), starts, months)
    else:
        starts = now
        anchor = starts.astimezone(JST).isoformat()
        expires = _add_months(starts, months)

    ts = utc_iso(now)
    start_ts, expiry_ts = utc_iso(starts), utc_iso(expires)
    conn.execute(
        "INSERT OR IGNORE INTO entitlement_ledger (id, account_id, order_id, entry_type, "
        "quota_bytes, starts_at, expires_at, idempotency_key, created_at) "
        "VALUES (?, ?, ?, 'RENEWAL', ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, account["id"], job["order_id"], order["quota_bytes"], start_ts,
         expiry_ts, f"{job['order_id']}:RENEWAL", ts),
    )
    conn.execute(
        "UPDATE subscriptions SET lifecycle_status='SUPERSEDED', lifecycle_changed_at=? WHERE id=?",
        (ts, sub["id"]),
    )
    conn.execute(
        "INSERT INTO subscriptions (id, account_id, order_id, plan_code, plan_version, "
        "quota_bytes, starts_at, expires_at, status, created_at, anchor_jst, "
        "lifecycle_status, lifecycle_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, "
        "'ACTIVE', ?, ?, 'ACTIVE', ?)",
        (uuid.uuid4().hex, account["id"], job["order_id"], order["plan_code"],
         order["plan_version"], order["quota_bytes"], start_ts, expiry_ts, ts, anchor, ts),
    )
    conn.execute("UPDATE mail_accounts SET status='ACTIVE', updated_at=? WHERE id=?", (ts, account["id"]))
    lock = get_price_lock(conn, account["id"])
    if continuity and lock and lock["price_lock_status"] == "ACTIVE":
        if paid_at < parse_iso(lock["price_lock_expires_at"]):
            _lock_history(conn, account["id"], "PRESERVED", order, now, _saved_snapshot(lock))
            _audit(conn, job["lease_owner"], "RENEWAL_LOCK_PRESERVED", account["id"], {}, now)
        else:
            _lock_history(conn, account["id"], "EXPIRED", order, now, _saved_snapshot(lock))
            start_price_lock(conn, account["id"], order, paid_at, now, event="RELOCKED")
            _audit(conn, job["lease_owner"], "RENEWAL_LOCK_RELOCKED", account["id"], {}, now)
    else:
        if lock and not continuity:
            _lock_history(conn, account["id"], "BROKEN", order, now, _saved_snapshot(lock))
            _audit(conn, job["lease_owner"], "PRICE_LOCK_BROKEN", account["id"], {}, now)
        if not continuity or not lock:
            start_price_lock(conn, account["id"], order, starts, now)

    cancelled = conn.execute(
        "UPDATE deletion_cases SET status='CANCELLED' WHERE account_id=? "
        "AND status IN ('PENDING', 'APPROVED') RETURNING id", (account["id"],),
    ).fetchall()
    for case in cancelled:
        _audit(conn, job["lease_owner"], "DELETION_CANCELLED_BY_RENEWAL", case["id"],
               {"account_id": account["id"]}, now)
    orders.set_fulfillment(conn, job["order_id"], "COMPLETED", now,
                           order_status="COMPLETED", account_id=account["id"])
    notified = _notify_account(conn, account, "RENEWAL_APPLIED", {
        "event": "RENEWAL_APPLIED", "address": address, "starts_at": start_ts,
        "expires_at": expiry_ts, "login_url": LOGIN_URL,
    }, now)
    # E2 运营通知（SALES-07）：续租开通收敛同事务入队（renewal=True）。
    telegram_notify.enqueue_ops_event(
        conn,
        event=telegram_notify.EVENT_PROVISIONED,
        order_no=job["order_id"],
        address_local=account["normalized_address"],
        at=now,
        expires_on=expires.astimezone(JST).date().isoformat(),
        renewal=True,
    )
    _finish_job(conn, job, "SUCCEEDED", now)
    _audit(conn, job["lease_owner"], "RENEWAL_APPLIED", account["id"], {
        "phase": phase, "continuity": continuity, "old_expires_at": sub["expires_at"],
        "new_expires_at": expiry_ts, "notice_skipped": not notified,
    }, now)
    return True


def _apply_renewal(conn, client, job, now, domain):
    with immediate(conn):
        _guard(conn, job, now)
        order = orders.get_order(conn, job["order_id"])
        account_id = job["account_id"]
        if not order or (
            order["order_type"] != "RENEWAL" or order["payment_status"] != "PAID"
            or order["account_id"] != account_id or not order["paid_at"]
        ):
            _manual_review(conn, job, "INVALID_RENEWAL_ORDER", now)
            return False

        account = conn.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
        sub = _latest_subscription(conn, account_id)
        if not account or not sub or account["normalized_address"] != order["normalized_address"]:
            _manual_review(conn, job, "ACCOUNT_BINDING_MISMATCH", now)
            return False
        if account["status"] == "DELETED" or sub["lifecycle_status"] == "DELETED":
            _manual_review(conn, job, "RENEWAL_AFTER_DELETION", now)
            _audit(conn, job["lease_owner"], "RENEWAL_AFTER_DELETION", account_id, {
                "order_id": job["order_id"],
            }, now)
            return False

        quote = _order_quote(conn, order)
        if quote is not None:
            # R4 / M-08-R1: the deal boundary is bound to the ORIGINAL
            # quote. A payment that landed at or after that quote's
            # own expiry was not concluded on the quote — whatever the
            # lock or phase state says — so fulfillment is decided
            # manually and nothing is written remotely. (Payments that
            # arrive before the quote expiry are unaffected.)
            if parse_iso(order["paid_at"]) >= parse_iso(quote["quote_expires_at"]):
                _manual_review(conn, job, "QUOTE_VALIDITY_CROSSED", now)
                _audit(conn, job["lease_owner"], "RENEWAL_QUOTE_BOUNDARY_MANUAL",
                       account_id, {
                           "order_id": job["order_id"],
                           "paid_at": order["paid_at"],
                           "quote_id": quote["quote_id"],
                           "quote_expires_at": quote["quote_expires_at"],
                       }, now)
                return False

        lock = get_price_lock(conn, account_id)
        if lock and lock["price_lock_status"] == "ACTIVE":
            paid_at = parse_iso(order["paid_at"])
            if (
                quote is not None and quote["feature_kind"] == "locked"
                and (
                    paid_at >= parse_iso(lock["price_lock_expires_at"])
                    or phase_of(sub, paid_at) not in ("ACTIVE", "GRACE")
                )
            ):
                # R3 / M-08-R1: payment on an old locked quote that
                # arrives across the lock-expiry or continuity (grace)
                # boundary keeps its PAID fact, but the old snapshot
                # must not silently found a new 36-month lock and the
                # price must not be raised retroactively either:
                # fulfillment is decided manually.
                _manual_review(conn, job, "LOCKED_QUOTE_BOUNDARY_CROSSED", now)
                _audit(conn, job["lease_owner"], "RENEWAL_BOUNDARY_MANUAL", account_id, {
                    "order_id": job["order_id"], "paid_at": order["paid_at"],
                }, now)
                return False

        if conn.execute("SELECT 1 FROM subscriptions WHERE order_id=?", (job["order_id"],)).fetchone():
            orders.set_fulfillment(conn, job["order_id"], "COMPLETED", now,
                                   order_status="COMPLETED", account_id=account_id)
            _finish_job(conn, job, "SUCCEEDED", now)
            return True

        if remote_ops.deletion_in_execution(conn, account_id):
            _defer_job(conn, job, now, "DELETION_IN_EXECUTION")
            _audit(conn, job["lease_owner"], "REMOTE_OP_SKIPPED", account_id,
                   {"reason": "DELETION_IN_EXECUTION"}, now)
            return False

        address = f"{account['normalized_address']}@{domain}"
    op, result = _claim_restriction_op(
        conn, client, account, sub, "RENEWAL_APPLY", job["order_id"], job["lease_owner"],
        now, address, "ACTIVE", allow_write=job["attempt_count"] <= MAX_ATTEMPTS,
    )
    if result != "READY":
        with immediate(conn):
            _guard(conn, job, now)
            if result == "MANUAL":
                _manual_review(conn, job, "REMOTE_OP_MANUAL", now)
            else:
                _defer_job(conn, job, now, "REMOTE_OP_PENDING")
        return False

    with immediate(conn):
        _guard(conn, job, now)
        return _converge_renewal(conn, job, order, account, sub, op, now, address)


def run_due_renewals(conn, client, worker_id, now, domain="nopei.com") -> int:
    started = time.monotonic()
    jobs = conn.execute(
        "SELECT j.job_id FROM renewal_jobs j JOIN orders o ON o.order_no=j.order_id "
        "WHERE j.job_status IN ('PENDING', 'RETRY_WAIT', 'UNKNOWN', 'RUNNING') "
        "ORDER BY o.paid_at, j.created_at, j.rowid"
    ).fetchall()
    succeeded = 0
    for ref in jobs:
        tick = _worker_time(now, started)
        job = _claim_job(conn, ref["job_id"], worker_id, tick)
        if job is None:
            continue
        try:
            try:
                succeeded += _apply_renewal(conn, client, job, tick, domain)
            except StalwartError as exc:
                _fail_or_retry(conn, job, exc, tick)
            except (ValueError, pricing.NotQuotable):
                with immediate(conn):
                    _guard(conn, job, tick)
                    _manual_review(conn, job, "INVALID_RENEWAL_CONFIGURATION", tick)
        except (_LostExecution, remote_ops.LostExecution):
            continue
    return succeeded


def _check_principal(client, pid, address):
    remote = client.get_account(pid)
    if remote is None:
        raise StalwartMethodError("主体未找到")
    if str(remote.get("emailAddress") or "").casefold() != address.casefold():
        raise StalwartRejected("主体地址不符")
    return remote


def _restriction_record(conn, account_id):
    row = conn.execute(
        "SELECT applied_json FROM account_lifecycle_restrictions WHERE account_id=?", (account_id,),
    ).fetchone()
    if row:
        return json.loads(row["applied_json"])
    return {"owned": [], "inherited": False, "admin_holds": []}


def _permissions_projection(permissions):
    """Canonical, comparison-stable projection of a permissions object
    (type + the effectively disabled/enabled permission names), used
    for the M-09 state fingerprint: immune to key ordering, false
    entries and unrelated extra fields."""
    permissions = permissions or {}
    disabled = permissions.get("disabledPermissions") or {}
    enabled = permissions.get("enabledPermissions") or {}
    return {
        "type": permissions.get("@type"),
        "disabled": sorted(name for name, on in disabled.items() if on),
        "enabled": sorted(name for name, on in enabled.items() if on),
    }


def _credential_fingerprint(remote):
    """Identity fingerprint of the account's expiry-bearing
    credentials: {key: [type, expiresAt-normalized]}. Any independent
    change to the credential set — including the freeze marker on the
    main credential — changes this fingerprint."""
    credentials = expiry_credentials(remote.get("credentials") or {})
    fingerprint = {}
    for key, cred in credentials.items():
        expires = cred.get("expiresAt")
        fingerprint[key] = [
            cred.get("@type"),
            utc_iso(parse_iso(expires)) if expires else None,
        ]
    return fingerprint


def _save_restriction_record(conn, account_id, record, now):
    conn.execute(
        "INSERT INTO account_lifecycle_restrictions VALUES (?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET applied_json=excluded.applied_json, "
        "updated_at=excluded.updated_at",
        (account_id, json.dumps(record), utc_iso(now)),
    )


def _assert_no_restriction_write_in_flight(conn, account_id):
    """R7 / M-09-R1-R1-R1-R1-R1: hold registration/release and a
    restriction write on the same account are mutually exclusive for
    as long as an op with a committed plan is unresolved. RUNNING is
    the obvious case (a remote write is in flight), but UNKNOWN and
    MANUAL do not prove the old write terminated — that is exactly
    why M-03 resolution demands termination evidence plus a fresh
    readback. A hold registered (or released) while such an op is
    unresolved could still be overwritten by the op's late write,
    leaving the ledger and the remote state in disagreement. The
    mutation is refused until the op safely converges (leaves the
    pending set by completing, or by an evidence-backed resolution).
    An op without a committed plan has nothing in flight, so
    registration stays safe then."""
    op = remote_ops.pending(conn, account_id)
    if op is not None and op["state"] in ("RUNNING", "UNKNOWN", "MANUAL"):
        detail = json.loads(op["detail_json"] or "{}")
        if "plan" in detail:
            raise ValueError(
                "RESTRICTION_WRITE_IN_FLIGHT: hold registration is "
                "refused while a restriction operation with a "
                "committed plan is unresolved for this account; "
                "retry after the operation settles")

def add_admin_restriction_hold(conn, account_id, permission, *, actor, now):
    """Register an administrator's INDEPENDENT hold on a permission.

    R5 / M-09-R1-R1-R1 (source preservation): when an administrator
    independently decides a permission stays disabled — even the very
    permission the lifecycle itself disabled, with no observable
    change to the remote disabled set — the hold is recorded HERE, in
    the restriction ledger, as that decision's source. A later
    lifecycle restore then preserves the held permission instead of
    lifting it as lifecycle-owned. Registering a hold writes nothing
    remotely; it only records provenance. Returns False when the hold
    already stands.

    R6 / M-09-R1-R1-R1-R1: registration is the MANDATORY entry for any
    administrator restriction on a sales-managed account (controlled
    ops procedure: sales/docs/admin-restriction-holds-runbook.md) —
    an unregistered direct change in Stalwart Admin is
    indistinguishable from lifecycle state and may be lifted by a
    restore. Registration bumps the ledger holds_version (a plan
    computed from an older version is never written) and is refused
    while a restriction operation with a committed plan is
    unresolved on the account (RUNNING/UNKNOWN/MANUAL, R7).
    """
    if not actor or not actor.strip():
        raise ValueError("actor is required")
    if not permission or not permission.strip():
        raise ValueError("permission is required")
    permission = permission.strip()
    with immediate(conn):
        _assert_no_restriction_write_in_flight(conn, account_id)
        record = _restriction_record(conn, account_id)
        holds = set(record.get("admin_holds") or [])
        if permission in holds:
            return False
        holds.add(permission)
        record["admin_holds"] = sorted(holds)
        record["holds_version"] = int(record.get("holds_version") or 0) + 1
        record.setdefault("owned", [])
        record.setdefault("inherited", False)
        _save_restriction_record(conn, account_id, record, now)
        _audit(conn, actor, "ADMIN_RESTRICTION_HOLD_ADDED", account_id,
               {"permission": permission}, now)
    return True


def release_admin_restriction_hold(conn, account_id, permission, *, actor, now):
    """Withdraw an administrator hold. Only the provenance protection
    is removed: for a permission the lifecycle itself owns, the next
    restore may then lift it; remote state is never touched here.
    R6: a release is a ledger mutation like a registration — it bumps
    holds_version and is refused while a restriction operation
    with a committed plan is unresolved (RUNNING/UNKNOWN/MANUAL,
    R7), so a plan computed with the hold standing is never
    written after the hold was withdrawn."""
    if not actor or not actor.strip():
        raise ValueError("actor is required")
    if not permission or not permission.strip():
        raise ValueError("permission is required")
    permission = permission.strip()
    with immediate(conn):
        _assert_no_restriction_write_in_flight(conn, account_id)
        record = _restriction_record(conn, account_id)
        holds = set(record.get("admin_holds") or [])
        if permission not in holds:
            return False
        holds.discard(permission)
        record["admin_holds"] = sorted(holds)
        record["holds_version"] = int(record.get("holds_version") or 0) + 1
        _save_restriction_record(conn, account_id, record, now)
        _audit(conn, actor, "ADMIN_RESTRICTION_HOLD_RELEASED", account_id,
               {"permission": permission}, now)
    return True


def _permissions(remote):
    return remote.get("permissions") or {"@type": "Inherit"}


def _disabled(permissions):
    return {name for name, enabled in (permissions.get("disabledPermissions") or {}).items() if enabled}


def _expiry_snapshot(remote):
    credentials = expiry_credentials(remote.get("credentials") or {})
    try:
        return {
            key: utc_iso(parse_iso(cred["expiresAt"])) if cred.get("expiresAt") else None
            for key, cred in credentials.items()
        }
    except (ValueError, TypeError) as exc:
        raise StalwartMethodError("凭据过期时间非法") from exc


def _restriction_plan(conn, account, target, remote):
    permissions = _permissions(remote)
    current = _disabled(permissions)
    record = _restriction_record(conn, account["id"])
    owned = set(record["owned"])
    holds = set(record.get("admin_holds") or [])
    # R2 / SALES-07 M-02: ENFORCE sources (TIER/ABUSE) register their
    # main-credential freeze demands in account_freeze_holds. The
    # lifecycle must read them when planning: a restore that ignores
    # them would lift a freeze another source still demands, and a
    # SUSPENDED plan would snapshot the already-frozen value as its
    # restore target. Restriction state is a union of independent
    # demands, lifecycle-owned ones included.
    from . import enforcement as _enf_mod

    ext_holds = _enf_mod.external_freeze_holds(conn, account["id"])
    required = {"ACTIVE": frozenset(), "GRACE": GRACE_PERMISSIONS,
                "SUSPENDED": SUSPENDED_PERMISSIONS}[target]
    next_owned = required - (current - owned)
    desired = (current - owned) | required
    # R3 / M-02-R1：生命周期权限规划必须把 TIER/ABUSE 的完整权限
    # 需求一并纳入目标集——此前只读了冻结台账（凭据维度），权限
    # 维度漏了外部来源需求：生命周期先禁 emailSend、ABUSE 随后
    # 同禁、生命周期续租恢复时若不并入 ABUSE 需求，就会把仍被
    # ABUSE 要求的限制误解掉。需求并集不改变 owned 归属（并集只
    # 决定写什么，owned 只记 lifecycle 自己的需求）。
    for _ext_source in (_enf_mod.SOURCE_TIER, _enf_mod.SOURCE_ABUSE):
        desired |= set(
            _enf_mod.load_marks(conn, account["id"], _ext_source)["disabled"])
    if target == "ACTIVE":
        # R5 / M-09-R1-R1-R1: administrator-held permissions are
        # preserved BY SOURCE — a restore lifts only what the
        # lifecycle itself owns, never a permission an administrator
        # independently holds, even when both disabled the very same
        # permission and the remote disabled set never visibly
        # changed (the R3 counterexample).
        desired |= holds
    permission_type = permissions["@type"]
    inherited = permission_type == "Inherit" or record["inherited"]
    if permission_type == "Inherit" and desired:
        permission_type = "Merge"
    elif permission_type == "Merge" and inherited and not desired:
        permission_type = "Inherit"

    after = {"@type": permission_type}
    if permission_type != "Inherit":
        after = {**permissions, "@type": permission_type,
                 "disabledPermissions": {name: True for name in sorted(desired)}}
    credentials = expiry_credentials(remote.get("credentials") or {})
    password_key = next(
        key for key, cred in credentials.items() if cred["@type"] == "Password"
    )
    # R4 / M-09-R1: whether a lifecycle freeze marker is currently
    # outstanding on the main credential. Legacy records carry no
    # explicit flag; a stored expiry_before snapshot only exists when
    # a freeze was actually applied, so it implies the same.
    freeze_outstanding = bool(
        record.get("freeze_applied") or record.get("expiry_before") is not None
    )
    expiry_before = _expiry_snapshot(remote) if target != "GRACE" else None
    if target == "SUSPENDED" and freeze_outstanding and record.get("expiry_before"):
        # Re-applying a freeze that is already outstanding: keep the
        # ORIGINAL pre-freeze snapshot for the main credential instead
        # of capturing the already-frozen value as the restore target.
        expiry_before = {
            **expiry_before,
            password_key: record["expiry_before"].get(password_key),
        }
    if target == "SUSPENDED" and ext_holds and not record.get("expiry_before"):
        # R2 / M-02: an ENFORCE source froze first — adopt the union's
        # shared pre-freeze original as the restore target instead of
        # the frozen value the snapshot just captured.
        expiry_before = {
            **expiry_before,
            password_key: ext_holds[0]["original_expiry"],
        }
    # R3 / M-09-R1(B): restoring may only undo exactly what the lifecycle
    # itself applied. If the remote disabled set no longer equals the
    # set recorded at apply time, an independent decision has touched
    # the account during the freeze; auto-restore would risk lifting
    # that independent restriction, so the plan is marked conflicted
    # and the caller routes the op to MANUAL with everything preserved.
    # R5 / M-09-R1-R1-R1: the disabled-set comparison alone cannot see
    # an independent change that leaves the set identical, so the
    # restore additionally verifies the freeze marker and the
    # credential identity against the state fingerprint recorded at
    # apply time (full permissions projection + credential
    # fingerprint). Any mismatch — provenance not determinable —
    # conflicts the plan in exactly the same way.
    fingerprint = record.get("state_fingerprint") or {}
    cred_fp = fingerprint.get("credentials")
    cred_diverged = (cred_fp is not None
                     and cred_fp != _credential_fingerprint(remote))
    if cred_diverged and ext_holds:
        # R2 / M-02: a registered external freeze explains exactly one
        # credential difference — the main credential's expiry (the
        # freeze marker itself). Mask that field on both sides; any
        # remaining difference is a genuine divergence and still
        # conflicts the plan to MANUAL.
        def _mask(fp):
            masked = {k: list(v) for k, v in fp.items()}
            if password_key in masked:
                masked[password_key][1] = None
            return masked

        cred_diverged = _mask(cred_fp) != _mask(_credential_fingerprint(remote))
    fingerprint_diverged = target == "ACTIVE" and bool(fingerprint) and (
        (fingerprint.get("permissions") is not None
         and fingerprint["permissions"] != _permissions_projection(permissions))
        or cred_diverged
    )
    diverged = (
        target == "ACTIVE"
        and ((record.get("disabled_after") is not None
              and set(record["disabled_after"]) != current)
             or fingerprint_diverged)
    )
    return {
        "permissions_before": permissions, "permissions_after": after,
        "required": sorted(required), "owned_before": sorted(owned), "owned": sorted(next_owned),
        "inherited": inherited,
        # R6 / M-09-R1-R1-R1-R1(B): the ledger version this plan was
        # computed from. A hold registered or released after planning
        # bumps the version, and the executor refuses to write a plan
        # whose version is stale (see _claim_restriction_op).
        "holds_version": int(record.get("holds_version") or 0),
        "expiry_before": expiry_before,
        # R3 / M-01+M-09: the freeze marker is the main password
        # credential's expiresAt; ACTIVE restores that one key from the
        # snapshot taken before the freeze, nothing else is rewritten.
        # R4 / M-09-R1: the snapshot is only a valid restore target
        # while a lifecycle freeze is actually outstanding; without one
        # (e.g. a renewal paid during GRACE) the restore must not touch
        # credential expiries at all, so an independent expiry on the
        # main credential survives.
        "password_key": password_key,
        "freeze_outstanding": freeze_outstanding,
        # R2 / M-02: while an ENFORCE source's freeze demand stands,
        # the lifecycle restore must not write the credential expiry
        # at all (the freeze survives; its shared original lives in
        # account_freeze_holds), so no restore target is issued.
        "external_freeze": bool(ext_holds),
        "expiry_restore": record.get("expiry_before")
        if target == "ACTIVE" and freeze_outstanding and not ext_holds else None,
        "conflict": "RESTRICTION_DIVERGED" if diverged else None,
    }


def _restriction_reached(remote, plan, target, now):
    observed = _permissions(remote)
    disabled = _disabled(observed)
    desired = plan["permissions_after"]
    if (observed["@type"] != desired["@type"] or disabled != _disabled(desired)
            or (observed.get("enabledPermissions") or {}) != (desired.get("enabledPermissions") or {})):
        return False
    if target == "GRACE":
        return True
    if target == "ACTIVE":
        if plan.get("freeze_outstanding"):
            if plan.get("external_freeze"):
                # R2 / M-02: the expiry write was suppressed because an
                # ENFORCE source still demands the freeze; restore is
                # complete when permissions match and the main
                # credential is still frozen.
                snapshot = _expiry_snapshot(remote)
                current_expiry = snapshot.get(plan["password_key"])
                return (current_expiry is not None
                        and parse_iso(current_expiry) <= now)
            # R3 / M-09-R1(A): restore is complete only when the main
            # credential's expiry is back at its pre-freeze snapshot
            # value (which may itself be an independent expiry).
            restore = plan.get("expiry_restore") or {}
            snapshot = _expiry_snapshot(remote)
            return snapshot.get(plan["password_key"]) == restore.get(plan["password_key"])
        # R4 / M-09-R1: no lifecycle freeze marker is outstanding, so
        # the restore issued no credential-expiry write; the
        # permissions match above is the whole postcondition. (The R3
        # fallback — requiring EVERY credential to carry no expiry —
        # forced restores to clear independent expiries to converge.)
        return True
    # R3 / M-01: the account-level freeze marker is the main password
    # credential's expiry; the server enforces it at every entry point,
    # so secondary credentials no longer need to be expired as well.
    restrictions = account_restrictions(remote, now)
    return restrictions["login_expired"]


def reconcile_remote_ops(conn, client, op, now):
    """Read the intended postcondition before allowing replacement of an uncertain write."""
    if op["op_kind"] == "DELETION_EXECUTE":
        return settle_deletion(conn, client, op["op_ref"], now)
    if op["op_kind"] == "ENFORCE":
        # R2 / SALES-07 M-01: ENFORCE ops carry an enforcement plan,
        # not a lifecycle phase target; they reconcile through the
        # enforcement module's mirror of these same semantics.
        from . import enforcement as _enf_mod

        return _enf_mod.reconcile_enforce_op(conn, client, op, now)
    if op["op_kind"] == "TIER_SYNC":
        # SALES-08 R2 (D-1): tier-marker sync ops carry a tier plan;
        # they reconcile through the sending_tier mirror of the
        # enforcement semantics.
        from . import sending_tier as _tier_mod2

        return _tier_mod2.reconcile_tier_op(conn, client, op, now)
    if op["op_kind"] == "QUOTA_GRANT":
        # R4 / SALES-07 M-06: QUOTA_GRANT ops carry a quota plan,
        # not a lifecycle phase target either; they reconcile
        # through the ops_admin mirror of these same semantics.
        from . import ops_admin as _ops_mod

        return _ops_mod.reconcile_quota_grant_op(conn, client, op, now)
    detail = json.loads(op["detail_json"])
    plan = detail.get("plan")
    expired = op["lease_expires_at"] <= utc_iso(now)
    if op["state"] == "RUNNING" and not expired:
        return "WAIT"
    try:
        if plan:
            remote = _check_principal(client, detail["pid"], detail["address"])
            if _restriction_reached(remote, plan, detail["target"], now):
                # R5 / M-03-R1-R1-R1: a target-state readback is
                # convergence EVIDENCE, not a resolution. It proves the
                # remote state currently matches the plan; it does NOT
                # prove the previous executor has terminated, so the
                # protection must not lift here — this direct READY
                # return was the bypass R2/R3/R4 kept flagging. Record
                # the observation on the plan and park the op in
                # MANUAL: only an operator resolution that consumes a
                # registered termination record (resolve_remote_op)
                # may converge it, business state included.
                if not plan.get("target_observed_at"):
                    observed_plan = dict(plan)
                    observed_plan["target_observed_at"] = utc_iso(now)
                    observed_detail = {**detail, "plan": observed_plan}
                    with immediate(conn):
                        remote_ops.update(conn, op, "MANUAL", now, observed_detail)
                        _audit(conn, op["executor"], "REMOTE_OP_TARGET_OBSERVED",
                               op["id"], {"reason": "TARGET_REACHED_TERMINATION_UNPROVEN",
                                          "target": detail["target"]}, now)
                return "MANUAL"
            unchanged = _permissions(remote) == plan["permissions_before"] and (
                plan["expiry_before"] is None or _expiry_snapshot(remote) == plan["expiry_before"]
            )
        else:
            unchanged = True  # No write can start before the plan commits.
    except (StalwartError, ValueError, TypeError):
        unchanged = False
    if not expired:
        return "WAIT"
    if plan is None:
        # No plan was ever committed, and remote writes are only issued
        # after the plan is stored, so no write can be in flight: the
        # intent may safely pass to a new executor (epoch-fenced).
        with immediate(conn):
            remote_ops.update(conn, op, "INTENT", now, detail)
        return "RETRY"
    if op["state"] == "MANUAL":
        return "MANUAL"
    with immediate(conn):
        if unchanged:
            # R3 / M-03-R1: an unchanged readback proves only that no
            # change was observed at read time; it does NOT prove the
            # earlier write has terminated, so the op must not return
            # to INTENT for a new executor (the old write could still
            # land late and interleave). The op stays in UNKNOWN —
            # inside the account mutual-exclusion set — until a
            # target-state readback converges it (READY above) or an
            # operator resolves it with termination evidence.
            if op["state"] != "UNKNOWN":
                remote_ops.update(conn, op, "UNKNOWN", now)
            _audit(conn, op["executor"], "REMOTE_OP_UNKNOWN", op["id"],
                   {"reason": "RESTRICTION_OUTCOME_UNOBSERVED"}, now)
            return "WAIT"
        remote_ops.update(conn, op, "MANUAL", now)
        _audit(conn, op["executor"], "REMOTE_OP_MANUAL", op["id"],
               {"reason": "RESTRICTION_OUTCOME_UNCERTAIN"}, now)
    return "MANUAL"


def _claim_restriction_op(conn, client, account, sub, kind, ref, executor, now, address, target,
                          *, allow_write=True):
    aid = account["id"]
    pid = account["stalwart_principal_id"]
    detail = {"pid": pid, "address": address, "target": target}
    started = time.monotonic()
    existing = remote_ops.pending(conn, aid)
    if existing and (existing["op_kind"], existing["op_ref"]) == (kind, ref):
        if existing["state"] in ("UNKNOWN", "RUNNING"):
            outcome = reconcile_remote_ops(conn, client, existing, now)
            if outcome == "READY":
                return existing, outcome
            if outcome == "MANUAL":
                return None, outcome
    with immediate(conn):
        latest = _latest_subscription(conn, aid)
        if (not latest or latest["id"] != sub["id"]
                or latest["lifecycle_status"] != sub["lifecycle_status"]
                or remote_ops.deletion_in_execution(conn, aid)):
            _audit(conn, executor, "REMOTE_OP_SKIPPED", aid,
                   {"kind": kind, "ref": ref, "reason": "STATE_CHANGED"}, now)
            return None, "WAIT"
        if conn.execute(
            "SELECT 1 FROM account_remote_ops WHERE account_id=? AND op_kind=? AND op_ref=? "
            "AND state='MANUAL'", (aid, kind, ref),
        ).fetchone():
            return None, "MANUAL"
        if not allow_write:
            pending = remote_ops.pending(conn, aid)
            if pending and pending["op_ref"] == ref:
                if pending["state"] != "INTENT":
                    return None, "WAIT"
                remote_ops.update(conn, pending, "MANUAL", now)
                _audit(conn, executor, "REMOTE_OP_MANUAL", pending["id"],
                       {"reason": "RENEWAL_WRITE_ATTEMPTS_EXHAUSTED"}, now)
            return None, "MANUAL"
        op = remote_ops.claim(conn, aid, kind, ref, executor, now, detail)
    if not op:
        return None, "WAIT"
    if target == "DELETION_PENDING" or (target == "ACTIVE" and sub["lifecycle_status"] == "ACTIVE"):
        return op, "READY"
    try:
        remote = _check_principal(client, pid, address)
        plan = _restriction_plan(conn, account, target, remote)
        detail["plan"] = plan
        with immediate(conn):
            if not remote_ops.owns(conn, op, _worker_time(now, started)):
                raise remote_ops.LostExecution()
            op = remote_ops.update(conn, op, "RUNNING", now, detail)
        # R6 / M-09-R1-R1-R1-R1(B): the race the R5 verdict named — a
        # hold registered after this plan was computed (but before the
        # remote write) is not in the plan's desired set, so writing
        # the plan would lift a permission an administrator has just
        # independently held, while the ledger still records the
        # hold. The plan carries the holds_version it was computed
        # from; if the ledger has moved since, abort BEFORE any
        # remote write and park the op in MANUAL: a re-drive plans
        # from the fresh ledger, holds included.
        if int(_restriction_record(conn, aid).get("holds_version") or 0) \
                != int(plan.get("holds_version") or 0):
            with immediate(conn):
                if not remote_ops.owns(conn, op, _worker_time(now, started)):
                    raise remote_ops.LostExecution()
                remote_ops.update(conn, op, "MANUAL", now)
                _audit(conn, executor, "REMOTE_OP_MANUAL", op["id"],
                       {"reason": "ADMIN_HOLD_CHANGED_DURING_EXECUTION"}, now)
            return None, "MANUAL"
        if plan.get("conflict"):
            # R3 / M-09-R1(B): remote restriction state diverged from
            # what the lifecycle applied; do not write anything, keep
            # every restriction in place and let an operator resolve.
            with immediate(conn):
                if not remote_ops.owns(conn, op, _worker_time(now, started)):
                    raise remote_ops.LostExecution()
                remote_ops.update(conn, op, "MANUAL", now)
                _audit(conn, executor, "REMOTE_OP_MANUAL", op["id"],
                       {"reason": plan["conflict"]}, now)
            return None, "MANUAL"
        if target == "SUSPENDED":
            # R3 / M-01+M-09: freeze = expire ONLY the main password
            # credential (the server-side account freeze marker).
            # Secondary credentials keep their own independent expiry
            # settings; they are never rewritten by the lifecycle.
            # Stalwart compares integer epoch seconds using a strict inequality.
            client.set_credentials_expiry_map(
                pid, {plan["password_key"]: now - timedelta(seconds=1)})
        elif target == "ACTIVE":
            if plan.get("freeze_outstanding") and not plan.get("external_freeze"):
                # Restore the main credential's own pre-freeze expiry
                # from the snapshot (None clears it only if it had
                # none before the freeze).
                restore = plan.get("expiry_restore") or {}
                original = restore.get(plan["password_key"])
                client.set_credentials_expiry_map(
                    pid, {plan["password_key"]: parse_iso(original) if original else None})
            # R4 / M-09-R1: when the lifecycle never applied the freeze
            # marker (e.g. a renewal paid during GRACE), credential
            # expiries are not lifecycle state: no expiry write is
            # issued, so an independent expiry on the main credential
            # — and any overlapping security restriction recorded
            # outside the lifecycle — survives the restore untouched.
        if not remote_ops.owns(conn, op, _worker_time(now, started)):
            raise remote_ops.LostExecution()
        if plan["permissions_before"] != plan["permissions_after"]:
            client.set_account_permissions(pid, plan["permissions_after"])
        post = _check_principal(client, pid, address)
        if not _restriction_reached(post, plan, target, now):
            raise StalwartMethodError("生命周期限制读回未通过")
        # R5 / M-09: fingerprint the remote state this application
        # actually produced (permissions projection + credential
        # identity) and persist it on the plan; the restore plan
        # verifies the freeze marker and the credentials against it
        # before lifting anything.
        plan["observed_after"] = {
            "permissions": _permissions_projection(_permissions(post)),
            "credentials": _credential_fingerprint(post),
        }
        with immediate(conn):
            if not remote_ops.owns(conn, op, _worker_time(now, started)):
                raise remote_ops.LostExecution()
            op = remote_ops.update(conn, op, "RUNNING", now, detail)
    except StalwartError as exc:
        with immediate(conn):
            state = "UNKNOWN" if isinstance(exc, StalwartUnavailable) or "plan" in detail else "FAILED"
            remote_ops.update(conn, op, state, now)
            _audit(conn, executor, "REMOTE_OP_" + state, op["id"],
                   {"reason": type(exc).__name__}, now)
        raise
    return op, "READY"


def _finish_restriction_op(conn, op, now):
    remote_ops.update(conn, op, "DONE", now)
    detail = json.loads(op["detail_json"])
    if "plan" not in detail:
        return
    if detail["target"] == "ACTIVE":
        plan = detail["plan"]
        previous = _restriction_record(conn, op["account_id"])
        holds = sorted(previous.get("admin_holds") or [])
        if holds:
            # R5 / M-09: the lifecycle's own restrictions are lifted,
            # but administrator holds survive the restore BY SOURCE —
            # the record stays, holding only the holds, so the held
            # permissions remain disabled and their provenance is not
            # lost with the lifecycle state.
            kept = {
                "owned": [], "required": [],
                "inherited": previous.get("inherited", False),
                "admin_holds": holds,
                "holds_version": int(previous.get("holds_version") or 0),
                "disabled_after": sorted(_disabled(plan["permissions_after"])),
                "password_key": previous.get("password_key"),
            }
            if plan.get("observed_after"):
                kept["state_fingerprint"] = plan["observed_after"]
            _save_restriction_record(conn, op["account_id"], kept, now)
        else:
            conn.execute("DELETE FROM account_lifecycle_restrictions WHERE account_id=?", (op["account_id"],))
    else:
        plan = detail["plan"]
        previous = _restriction_record(conn, op["account_id"])
        applied = {key: plan[key] for key in ("owned", "required", "inherited")}
        # R5 / M-09: administrator holds and the state fingerprint are
        # provenance data, not lifecycle application state — carry
        # both across every application.
        applied["admin_holds"] = sorted(previous.get("admin_holds") or [])
        applied["holds_version"] = int(previous.get("holds_version") or 0)
        if plan.get("observed_after"):
            applied["state_fingerprint"] = plan["observed_after"]
        elif previous.get("state_fingerprint"):
            applied["state_fingerprint"] = previous["state_fingerprint"]
        # R3 / M-09: persist what restore will need later — the exact
        # disabled set applied (divergence check), the pre-freeze
        # credential expiry snapshot and the main credential's key.
        applied["disabled_after"] = sorted(_disabled(plan["permissions_after"]))
        if detail["target"] == "SUSPENDED":
            # This application set the freeze marker: record that,
            # with the pre-freeze expiry snapshot the plan captured.
            applied["freeze_applied"] = True
            applied["expiry_before"] = plan.get("expiry_before")
        else:
            # R4 / M-09-R1: a GRACE application must not erase a
            # freeze snapshot recorded by an earlier SUSPENDED
            # application; carry both fields over untouched.
            applied["freeze_applied"] = bool(
                previous.get("freeze_applied")
                or previous.get("expiry_before") is not None
            )
            applied["expiry_before"] = previous.get("expiry_before")
        applied["password_key"] = plan.get("password_key") or previous.get("password_key")
        conn.execute(
            "INSERT INTO account_lifecycle_restrictions VALUES (?, ?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET applied_json=excluded.applied_json, "
            "updated_at=excluded.updated_at",
            (op["account_id"], json.dumps(applied), utc_iso(now)),
        )


def _advance(conn, client, account, sub, target, now, domain):
    pid = account["stalwart_principal_id"]
    address = f"{account['normalized_address']}@{domain}"
    op, result = _claim_restriction_op(
        conn, client, account, sub, "LIFECYCLE_ADVANCE", f"{sub['id']}:{target}",
        "lifecycle", now, address, target,
    )
    if result != "READY":
        return False
    with immediate(conn):
        _finish_restriction_op(conn, op, now)
        return _record_advance(conn, account, sub, target, now, pid, address)


def _record_advance(conn, account, sub, target, now, pid, address):
    expires = parse_iso(sub["expires_at"])
    ts = utc_iso(now)
    payload = {"address": address, "expires_at": sub["expires_at"]}
    changed = conn.execute(
        "UPDATE subscriptions SET lifecycle_status=?, lifecycle_changed_at=? "
        "WHERE id=? AND lifecycle_status=?", (target, ts, sub["id"], sub["lifecycle_status"]),
    )
    if changed.rowcount != 1:
        return False
    conn.execute("UPDATE mail_accounts SET status=?, updated_at=? WHERE id=?", (target, ts, account["id"]))

    if target == "GRACE":
        payload.update(event="GRACE_START", grace_until=utc_iso(expires + timedelta(days=GRACE_DAYS)))
    elif target == "SUSPENDED":
        payload.update(event="SUSPENDED_START", deletion_at=utc_iso(expires + timedelta(days=DELETION_DAYS)))
    else:
        conn.execute(
            "INSERT INTO deletion_cases (id, account_id, normalized_address, stalwart_principal_id, "
            "status, created_at) SELECT ?, ?, ?, ?, 'PENDING', ? WHERE NOT EXISTS "
            "(SELECT 1 FROM deletion_cases WHERE account_id=? AND status IN ('PENDING', 'APPROVED'))",
            (uuid.uuid4().hex, account["id"], account["normalized_address"], pid, ts, account["id"]),
        )
        payload.update(event="DELETION_NOTICE", deletion_pending_since=ts)
    notified = _notify_account(conn, account, "LIFECYCLE_NOTICE", payload, now)
    _audit(conn, "system", "LIFECYCLE_" + target, account["id"], {
        **payload, "notice_skipped": not notified,
    }, now)
    return True


def _worker_time(now, started):
    # Preserve the injected time base while refreshing lease checks for each item.
    return now + timedelta(seconds=int(time.monotonic() - started))


def run_lifecycle(conn, client, now, domain="nopei.com") -> dict:
    counts = {"grace": 0, "suspended": 0, "deletion_pending": 0, "failed": 0}
    started = time.monotonic()
    accounts = conn.execute("SELECT id FROM mail_accounts WHERE status <> 'DELETED'").fetchall()
    # SALES-07-B：发信冷启动台账评估＋风险阻断同步（逐账户独立，
    # 失败只计数、不阻断生命周期主循环；远端同步经 enforcement
    # 来源 TIER 落盘，与本模块限制原语隔离）。
    from . import sending_tier as _tier_mod

    tier_counts = {"promoted": 0, "blocked": 0, "failed": 0}
    for ref in accounts:
        tick = _worker_time(now, started)
        try:
            outcome = _tier_mod.evaluate_account(conn, ref["id"], tick)
            if outcome in ("promoted", "blocked"):
                tier_counts[outcome] += 1
            account_row = conn.execute(
                "SELECT * FROM mail_accounts WHERE id=?", (ref["id"],)
            ).fetchone()
            if account_row is not None and client is not None:
                _tier_mod.sync_account_block(conn, client, account_row, tick)
                _tier_mod.sync_account_tier(
                    conn, client, account_row, tick, domain=domain)
        except Exception:
            tier_counts["failed"] += 1
    counts["tier"] = tier_counts
    for ref in accounts:
        account_id = ref["id"]
        tick = _worker_time(now, started)
        try:
            while True:
                tick = _worker_time(now, started)
                if remote_ops.deletion_in_execution(conn, account_id):
                    _audit(conn, "lifecycle", "REMOTE_OP_SKIPPED", account_id,
                           {"reason": "DELETION_IN_EXECUTION"}, tick)
                    op = remote_ops.pending(conn, account_id)
                    if op and op["op_kind"] == "DELETION_EXECUTE" and op["lease_expires_at"] <= utc_iso(tick):
                        reconcile_remote_ops(conn, client, op, tick)
                    break
                account = conn.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
                sub = _latest_subscription(conn, account_id)
                if not account or account["status"] == "DELETED" or not sub:
                    break
                current = sub["lifecycle_status"]
                if current not in _PHASES:
                    break
                if current in ("SUSPENDED", "DELETION_PENDING"):
                    applied = _restriction_record(conn, account_id)
                    if set(applied.get("required", ())) != SUSPENDED_PERMISSIONS:
                        address = f"{account['normalized_address']}@{domain}"
                        op, result = _claim_restriction_op(
                            conn, client, account, sub, "LIFECYCLE_ADVANCE",
                            f"{sub['id']}:R2_SUSPENDED", "lifecycle", tick, address, "SUSPENDED",
                        )
                        if result != "READY":
                            break
                        with immediate(conn):
                            _finish_restriction_op(conn, op, tick)
                phase = phase_of(sub, tick)
                target = "SUSPENDED" if phase == "RETENTION" else phase
                if _PHASES.index(current) >= _PHASES.index(target):
                    break
                next_phase = _PHASES[_PHASES.index(current) + 1]
                if not _advance(conn, client, account, sub, next_phase, tick, domain):
                    break
                counts[next_phase.lower()] += 1
        except remote_ops.LostExecution:
            continue
        except StalwartError as exc:
            with immediate(conn):
                _audit(conn, "system", "LIFECYCLE_ENFORCE_FAILED", account_id, {
                    "account_id": account_id, "error": type(exc).__name__,
                }, tick)
            counts["failed"] += 1
    return counts


def list_deletion_cases(conn, status=None) -> list[dict]:
    if status is None:
        rows = conn.execute("SELECT * FROM deletion_cases ORDER BY created_at, rowid")
    else:
        rows = conn.execute(
            "SELECT * FROM deletion_cases WHERE status=? ORDER BY created_at, rowid", (status,)
        )
    return [dict(row) for row in rows]


def _decide_deletion(conn, case_id, operator, now, status) -> bool:
    with immediate(conn):
        changed = conn.execute(
            "UPDATE deletion_cases SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='PENDING'",
            (status, operator, utc_iso(now), case_id),
        )
        if changed.rowcount != 1:
            return False
        _audit(conn, operator, "DELETION_" + status, case_id, {}, now)
        return True


def approve_deletion(conn, case_id, operator, now) -> bool:
    if not operator or not operator.strip():
        _audit(conn, "system", "DELETION_APPROVAL_REJECTED", case_id,
               {"reason": "OPERATOR_MISSING"}, now)
        return False
    return _decide_deletion(conn, case_id, operator, now, "APPROVED")


def reject_deletion(conn, case_id, operator, now) -> bool:
    return _decide_deletion(conn, case_id, operator, now, "REJECTED")


def _block_deletion(conn, case, reason, now) -> dict:
    conn.execute(
        "UPDATE deletion_cases SET status='BLOCKED', blocked_reason=? WHERE id=?",
        (reason, case["id"]),
    )
    _audit(conn, case["decided_by"], "DELETION_BLOCKED", case["id"], {"reason": reason}, now)
    return {"ok": False, "blocked_reason": reason}


def _has_unresolved_funds(conn, account) -> bool:
    return conn.execute(
        "SELECT 1 FROM orders o WHERE (o.account_id=? OR o.order_no=?) AND ("
        "o.payment_status IN ('UNKNOWN', 'REFUND_PENDING') OR o.refund_status IN ('PENDING', 'FAILED') "
        "OR o.order_status='LATE_PAYMENT_REVIEW' OR o.fulfillment_status='MANUAL_REVIEW' "
        "OR EXISTS (SELECT 1 FROM payment_attempts a WHERE a.order_no=o.order_no "
        "AND a.attempt_status IN ('UNKNOWN', 'SUBMITTED', 'SUBMITTING')) "
        "OR EXISTS (SELECT 1 FROM refunds r WHERE r.order_no=o.order_no "
        "AND r.refund_status IN ('PENDING_REVIEW', 'APPROVED', 'EXECUTING', 'FAILED', 'MANUAL_REVIEW'))) "
        "LIMIT 1",
        (account["id"], account["order_id"]),
    ).fetchone() is not None


def execute_deletion(conn, client, case_id, now, *, executor=None) -> dict:
    started = time.monotonic()
    with immediate(conn):
        case = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case_id,)).fetchone()
        if case and case["execution_state"] in ("EXECUTING", "UNKNOWN", "MANUAL"):
            return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}
        if (not case or case["status"] != "APPROVED"
                or not (case["decided_by"] or "").strip() or not case["decided_at"]):
            return {"ok": False, "blocked_reason": "CASE_NOT_APPROVED"}

        account_id = case["account_id"]
        account = conn.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
        sub = _latest_subscription(conn, account_id)
        if not account or account["status"] == "DELETED" or not sub or sub["lifecycle_status"] != "DELETION_PENDING":
            return _block_deletion(conn, case, "STATE_CHANGED", now)
        if _has_unresolved_funds(conn, account):
            return _block_deletion(conn, case, "UNRESOLVED_FUNDS", now)
        if conn.execute(
            "SELECT 1 FROM renewal_jobs WHERE account_id=? "
            "AND job_status IN ('PENDING', 'RUNNING', 'RETRY_WAIT', 'UNKNOWN')", (account_id,),
        ).fetchone():
            return _block_deletion(conn, case, "RENEWAL_IN_FLIGHT", now)

        pid = case["stalwart_principal_id"]
        name = case["normalized_address"]
        if account["stalwart_principal_id"] != pid or account["normalized_address"] != name:
            return _block_deletion(conn, case, "PRINCIPAL_MISMATCH", now)
        owner = claims.get_claim(conn, name)
        if not owner or owner["account_id"] != account_id or (
            owner["claim_type"], owner["claim_status"]
        ) not in (("ACCOUNT", "ACTIVE"), ("TOMBSTONE", "RELEASED")):
            raise RuntimeError("删户前锁名归属复核失败")

        notice = conn.execute(
            "SELECT detail_json FROM audit_events WHERE subject_ref=? "
            "AND event_type='LIFECYCLE_DELETION_PENDING' ORDER BY rowid DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        expected_email = json.loads(notice["detail_json"])["address"] if notice else f"{name}@nopei.com"
        detail = {"pid": pid, "address": expected_email}
        op = remote_ops.claim(conn, account_id, "DELETION_EXECUTE", case_id,
                              executor or case["decided_by"], now, detail)
        if op is None:
            return {"ok": False, "blocked_reason": "REMOTE_OP_PENDING"}
        conn.execute(
            "UPDATE deletion_cases SET execution_state='EXECUTING', executor=?, "
            "execution_epoch=?, execution_started_at=? WHERE id=?",
            (op["executor"], op["execution_epoch"], utc_iso(now), case_id),
        )

    try:
        remote = client.get_account(pid)
        if remote is not None:
            if not _deletion_principal_matches(remote, detail):
                with immediate(conn):
                    return _deletion_manual(conn, case, op, "PRINCIPAL_MISMATCH", now)
            if not remote_ops.owns(conn, op, _worker_time(now, started)):
                raise remote_ops.LostExecution()
            client.delete_account(pid)
            remote = client.get_account(pid)
        if remote is None:
            with immediate(conn):
                return _confirm_deletion(conn, case, account, sub, op, now)
        return _deletion_unknown(conn, case, op, "PURGE_UNVERIFIED", now)
    except StalwartError as exc:
        try:
            return _deletion_unknown(conn, case, op, type(exc).__name__, now)
        except remote_ops.LostExecution:
            return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}
    except remote_ops.LostExecution:
        return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}


def _deletion_principal_matches(remote, detail):
    remote_id = remote.get("id")
    return ((remote_id is None or str(remote_id) == detail["pid"])
            and str(remote.get("emailAddress") or "").casefold() == detail["address"].casefold())


def _deletion_unknown(conn, case, op, reason, now):
    with immediate(conn):
        remote_ops.update(conn, op, "UNKNOWN", now)
        conn.execute("UPDATE deletion_cases SET execution_state='UNKNOWN' WHERE id=?", (case["id"],))
        _audit(conn, op["executor"], "REMOTE_OP_UNKNOWN", op["id"], {"reason": reason}, now)
    return {"ok": False, "blocked_reason": reason}


def _deletion_manual(conn, case, op, reason, now):
    remote_ops.update(conn, op, "MANUAL", now)
    # R3 / M-04-R1: MANUAL must not release the deletion protection.
    # The case keeps a protected execution_state so renewal binding and
    # re-execution stay blocked until an operator resolves the case
    # with evidence that the old delete request has terminated.
    conn.execute("UPDATE deletion_cases SET execution_state='MANUAL' WHERE id=?", (case["id"],))
    _audit(conn, op["executor"], "REMOTE_OP_MANUAL", op["id"], {"reason": reason}, now)
    return _block_deletion(conn, case, reason, now)


def settle_deletion(conn, client, case_id, now):
    """Settle a committed deletion intent using the case-bound principal."""
    case = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case_id,)).fetchone()
    if not case or case["execution_state"] not in ("EXECUTING", "UNKNOWN"):
        return {"ok": bool(case and case["execution_state"] == "CONFIRMED"),
                "blocked_reason": None if case and case["execution_state"] == "CONFIRMED"
                else "CASE_NOT_IN_EXECUTION"}
    op = remote_ops.pending(conn, case["account_id"])
    if (not op or op["op_kind"] != "DELETION_EXECUTE" or op["op_ref"] != case_id
            or op["execution_epoch"] != case["execution_epoch"]):
        return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}
    detail = json.loads(op["detail_json"])
    expired = op["lease_expires_at"] <= utc_iso(now)
    try:
        remote = client.get_account(detail["pid"])
    except StalwartError:
        if not expired:
            return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}
        with immediate(conn):
            return _deletion_manual(conn, case, op, "PURGE_UNVERIFIED", now)
    with immediate(conn):
        account = conn.execute("SELECT * FROM mail_accounts WHERE id=?", (case["account_id"],)).fetchone()
        sub = _latest_subscription(conn, case["account_id"])
        if (not account or not sub or account["stalwart_principal_id"] != case["stalwart_principal_id"]
                or account["normalized_address"] != case["normalized_address"]
                or detail["pid"] != case["stalwart_principal_id"]
                or (remote is not None and not _deletion_principal_matches(remote, detail))):
            return _deletion_manual(conn, case, op, "PRINCIPAL_MISMATCH", now)
        if remote is None:
            return _confirm_deletion(conn, case, account, sub, op, now)
        if not expired:
            return {"ok": False, "blocked_reason": "CASE_IN_EXECUTION"}
        # R3 / M-04-R1: the principal still existing does not prove the
        # earlier delete request will not land late, so the case must
        # not reopen as re-executable or renewable. Keep the op and the
        # case in UNKNOWN (protected); only a principal-gone readback
        # (above) or an operator resolution backed by termination
        # evidence may lift the protection.
        if op["state"] != "UNKNOWN":
            remote_ops.update(conn, op, "UNKNOWN", now)
        conn.execute(
            "UPDATE deletion_cases SET execution_state='UNKNOWN' WHERE id=?", (case_id,),
        )
        _audit(conn, op["executor"], "REMOTE_OP_UNKNOWN", op["id"],
               {"reason": "PURGE_NOT_APPLIED"}, now)
        return {"ok": False, "blocked_reason": "PURGE_NOT_APPLIED"}


def resolve_deletion_case(conn, client, case_id, *, operator, executor,
                          execution_epoch, evidence, now):
    """Controlled release of a deletion case stuck in UNKNOWN/MANUAL.

    R4 / M-04-R1: settle_deletion only converges a case whose
    principal is already gone; a case whose delete outcome stays
    undetermined otherwise keeps its protection forever. This is the
    ONLY other way out, and it is a hard gate bound to the case's own
    execution generation:

    - operator: non-empty operator identity;
    - executor / execution_epoch: must equal the values recorded on
      the case when the delete was claimed (a resolution written
      against another generation is void);
    - evidence: {"principal_state": "ABSENT" | "PRESENT",
      "source": ..., "observed_at": ...} for ABSENT; for PRESENT,
      {"principal_state": "PRESENT",
       "termination_record_id": <id of a remote_op_termination_records
       row registered against this case's DELETION_EXECUTE op>} —
      R5 / M-04-R1-R1-R1: the PRESENT release reuses the M-03
      termination-evidence hard gate; a self-filled flag is not
      evidence. The record is consumed by the release.

    The evidence is always cross-checked against a FRESH principal
    readback before anything changes:

    - ABSENT + readback gone -> the deletion is confirmed through
      the normal _confirm_deletion path (tombstone, claim release).
    - PRESENT + readback present and matching + a registered,
      unconsumed termination record for the original delete
      operation -> protection is released: the remote op converges
      to FAILED, the case returns to APPROVED with execution_state
      NONE and may be re-executed under a new generation.

    Any gate failure or evidence/readback mismatch changes nothing
    and is audited; the case keeps blocking exactly as before.
    """
    with immediate(conn):
        case = conn.execute(
            "SELECT * FROM deletion_cases WHERE id=?", (case_id,),
        ).fetchone()

        def reject(reason):
            _audit(conn, operator if operator and operator.strip() else "system",
                   "DELETION_RESOLUTION_REJECTED", case_id, {"reason": reason}, now)
            return {"ok": False, "blocked_reason": reason}

        if case is None:
            return reject("CASE_NOT_FOUND")
        if case["execution_state"] not in ("UNKNOWN", "MANUAL"):
            return reject("CASE_NOT_UNRESOLVED")
        if not operator or not operator.strip():
            return reject("OPERATOR_MISSING")
        if executor != case["executor"]:
            return reject("EXECUTOR_MISMATCH")
        if int(execution_epoch) != int(case["execution_epoch"]):
            return reject("EPOCH_MISMATCH")
        if not isinstance(evidence, dict):
            return reject("EVIDENCE_MISSING")
        principal_state = evidence.get("principal_state")
        if principal_state not in ("ABSENT", "PRESENT"):
            return reject("EVIDENCE_PRINCIPAL_STATE_INVALID")
        # The ABSENT route is a readback attestation (source +
        # observed_at, cross-checked live below). The PRESENT route
        # instead requires a registered termination record (checked
        # in its branch) — R5 / M-04-R1-R1-R1.
        if principal_state == "ABSENT" and (
                not (isinstance(evidence.get("source"), str) and evidence["source"].strip())
                or not (isinstance(evidence.get("observed_at"), str)
                        and evidence["observed_at"].strip())):
            return reject("EVIDENCE_INCOMPLETE")
        op = remote_ops.pending(conn, case["account_id"])
        if (not op or op["op_kind"] != "DELETION_EXECUTE" or op["op_ref"] != case_id
                or op["execution_epoch"] != case["execution_epoch"]):
            return reject("CASE_IN_EXECUTION")
        try:
            remote = client.get_account(case["stalwart_principal_id"])
        except StalwartError:
            return reject("READBACK_UNAVAILABLE")
        resolution_note = {
            "operator": operator,
            "executor": executor,
            "execution_epoch": int(execution_epoch),
            "evidence": evidence,
            "resolved_at": utc_iso(now),
        }
        if principal_state == "ABSENT":
            if remote is not None:
                return reject("EVIDENCE_MISMATCH")
            account = conn.execute(
                "SELECT * FROM mail_accounts WHERE id=?", (case["account_id"],),
            ).fetchone()
            sub = _latest_subscription(conn, case["account_id"])
            if not account or not sub:
                return reject("CASE_STATE_CHANGED")
            result = _confirm_deletion(conn, case, account, sub, op, now)
            _audit(conn, operator, "DELETION_RESOLVED_CONFIRMED", case_id,
                   resolution_note, now)
            return {"ok": True, "resolution": "CONFIRMED_DELETED", **result}
        # PRESENT: protection may lift only with a REGISTERED
        # termination record for the original delete operation — the
        # same remote_op_termination_records hard gate as the generic
        # resolver (M-03) — cross-checked live against the fresh
        # principal readback. A self-filled "delete_terminated" flag
        # is not evidence (R5 / M-04-R1-R1-R1).
        record = remote_ops.find_op_termination_record(
            conn, evidence.get("termination_record_id"))
        if record is None:
            return reject("TERMINATION_EVIDENCE_MISSING")
        if not remote_ops.termination_record_matches(record, op):
            return reject("TERMINATION_RECORD_MISMATCH")
        detail = json.loads(op["detail_json"])
        if remote is None or not _deletion_principal_matches(remote, detail):
            return reject("EVIDENCE_MISMATCH")
        remote_ops.consume_op_termination_record(conn, record["id"], now)
        resolution_note["termination_record_id"] = record["id"]
        resolution_note["termination_kind"] = record["kind"]
        detail["manual_resolution"] = resolution_note
        remote_ops.update(conn, op, "FAILED", now, detail)
        conn.execute(
            "UPDATE deletion_cases SET status='APPROVED', execution_state='NONE' "
            "WHERE id=?",
            (case_id,),
        )
        _audit(conn, operator, "DELETION_PROTECTION_RELEASED", case_id,
               resolution_note, now)
        return {"ok": True, "resolution": "RELEASED"}


_ADVANCE_PREDECESSORS = {
    "GRACE": frozenset({"ACTIVE"}),
    "SUSPENDED": frozenset({"GRACE"}),
    "DELETION_PENDING": frozenset({"SUSPENDED"}),
    "ACTIVE": frozenset({"GRACE", "SUSPENDED"}),
}


def _claim_job_for_resolution(conn, job, operator, now):
    """Take a renewal job under the resolving operator so the shared,
    ownership-guarded convergence path (_converge_renewal /
    _finish_job) can run outside the worker loop."""
    changed = conn.execute(
        "UPDATE renewal_jobs SET job_status='RUNNING', lease_owner=?, "
        "lease_expires_at=?, execution_epoch=execution_epoch+1, updated_at=? "
        "WHERE job_id=? AND job_status IN "
        "('PENDING', 'UNKNOWN', 'RETRY_WAIT', 'MANUAL_REVIEW')",
        (operator, utc_iso(now + timedelta(seconds=LEASE_SECONDS)),
         utc_iso(now), job["job_id"]),
    )
    if changed.rowcount != 1:
        raise RuntimeError("续租任务状态已变化，无法由解除流程接管")
    return conn.execute(
        "SELECT * FROM renewal_jobs WHERE job_id=?", (job["job_id"],),
    ).fetchone()


def resolve_remote_op(conn, client, op_id, *, operator, executor, execution_epoch,
                      evidence, now, domain="nopei.com"):
    """Unified controlled resolution of an UNKNOWN/MANUAL remote op.

    R5 / M-03-R1-R1-R1. UNKNOWN and MANUAL share ONE way out, and it
    is an evidence hard gate in the SALES-05 discipline:

    - operator: non-empty operator identity;
    - executor / execution_epoch: must equal the op's recorded values
      (a resolution written against another generation is void);
    - evidence: {"terminal_state": "APPLIED" | "NOT_APPLIED",
      "termination_record_id": <id>} — the id must name a
      remote_op_termination_records row registered against THIS op,
      executor and generation (remote_ops.record_op_termination) and
      still unconsumed. Self-filled readback text is not evidence.
      The record is consumed in the same transaction, so one proof
      releases exactly one operation;
    - R6 / M-03-R1-R1-R1-R1: the claimed terminal_state is ADDITIONALLY
      cross-checked against a fresh principal readback before the
      record is consumed (dual verification — the termination record
      proves the executor ended, the readback proves what its write
      did). APPLIED requires the op's committed plan to be remotely
      reached; NOT_APPLIED requires the remote state to still equal
      the plan's before-state (or no plan at all: no write can precede
      the plan commit). Any mismatch, indeterminate state or failed
      readback rejects the resolution and consumes nothing. The
      verified readback is bound into the resolution record
      (remote_verification);
    - DELETION_EXECUTE ops are refused here: deletion protection is
      released only through resolve_deletion_case (M-04-R1-R1-R1);
    - APPLIED converges the BUSINESS state in the same transaction —
      restriction ledger + subscription advance for LIFECYCLE_ADVANCE
      (_finish_restriction_op + _record_advance), restriction ledger +
      the shared renewal convergence for RENEWAL_APPLY
      (_converge_renewal), enforcement marks + freeze-hold ledger for
      ENFORCE (enforcement._converge_enforce_resolution, R2 /
      SALES-07 M-01), and the quota_grants ledger reaching APPLIED
      for QUOTA_GRANT (R4 / SALES-07 M-06; its dual verification
      compares the remote disk quota against the plan's
      quota_before / quota_after, not permissions). Merely closing
      the op record is not a resolution;
    - NOT_APPLIED converges the op to FAILED; a renewal job parked in
      MANUAL_REVIEW returns to PENDING so the worker re-drives the
      renewal whose write provably never landed.

    Convergence feasibility is validated BEFORE the record is
    consumed: every rejection changes nothing (the record stays
    unconsumed, the op stays unresolved) and is audited.
    """
    with immediate(conn):
        def reject(reason):
            _audit(conn, operator if operator and operator.strip() else "system",
                   "REMOTE_OP_RESOLUTION_REJECTED", op_id, {"reason": reason}, now)
            return {"ok": False, "blocked_reason": reason}

        op = remote_ops.get_op(conn, op_id)
        if op is None:
            return reject("OP_NOT_FOUND")
        if op["op_kind"] == "DELETION_EXECUTE":
            return reject("DELETION_OP_REQUIRES_CASE_RESOLUTION")
        if op["state"] not in ("UNKNOWN", "MANUAL"):
            return reject("OP_NOT_UNRESOLVED")
        if not operator or not operator.strip():
            return reject("OPERATOR_MISSING")
        if executor != op["executor"]:
            return reject("EXECUTOR_MISMATCH")
        if int(execution_epoch) != int(op["execution_epoch"]):
            return reject("EPOCH_MISMATCH")
        if not isinstance(evidence, dict):
            return reject("EVIDENCE_MISSING")
        terminal = evidence.get("terminal_state")
        if terminal not in ("APPLIED", "NOT_APPLIED"):
            return reject("EVIDENCE_TERMINAL_STATE_INVALID")
        record = remote_ops.find_op_termination_record(
            conn, evidence.get("termination_record_id"))
        if record is None:
            return reject("TERMINATION_RECORD_NOT_FOUND")
        if not remote_ops.termination_record_matches(record, op):
            return reject("TERMINATION_RECORD_MISMATCH")

        detail = json.loads(op["detail_json"])
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?", (op["account_id"],),
        ).fetchone()
        if account is None:
            return reject("ACCOUNT_NOT_FOUND")
        sub = job = order = None
        if terminal == "APPLIED" and op["op_kind"] == "LIFECYCLE_ADVANCE":
            ref_sub_id, _, ref_target = op["op_ref"].rpartition(":")
            # GPT 全审 M1-28：run_lifecycle 的挂起修复 op 用 ref 后缀
            # "R2_SUSPENDED" 标识（与正常推进 op 的 "{sub}:SUSPENDED"
            # 区分，避免 claim 去重互撞），其 detail.target 是
            # "SUSPENDED"。解析侧须把该修复后缀归一到它命名的目标，
            # 否则 ref_target != target 恒成立、修复类 op 一旦
            # UNKNOWN 即永远 STATE_CHANGED 不可裁决（确定性逻辑错）。
            if ref_target == "R2_SUSPENDED":
                ref_target = "SUSPENDED"
            target = detail.get("target")
            sub = conn.execute(
                "SELECT * FROM subscriptions WHERE id=?", (ref_sub_id,),
            ).fetchone()
            latest = _latest_subscription(conn, op["account_id"])
            if (sub is None or latest is None or latest["id"] != sub["id"]
                    or ref_target != target
                    or (sub["lifecycle_status"] != target
                        and sub["lifecycle_status"] not in
                        _ADVANCE_PREDECESSORS.get(target, frozenset()))):
                return reject("STATE_CHANGED")
        if terminal == "APPLIED" and op["op_kind"] == "RENEWAL_APPLY":
            order = orders.get_order(conn, op["op_ref"])
            job = conn.execute(
                "SELECT * FROM renewal_jobs WHERE order_id=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (op["op_ref"],),
            ).fetchone()
            sub = _latest_subscription(conn, op["account_id"])
            if order is None or job is None or sub is None:
                return reject("CONVERGENCE_CONTEXT_MISSING")
            if job["job_status"] not in (
                    "PENDING", "UNKNOWN", "RETRY_WAIT", "MANUAL_REVIEW"):
                return reject("STATE_CHANGED")

        # R6 / M-03-R1-R1-R1-R1: dual verification, BEFORE the record
        # is consumed. The termination record proves the old executor
        # terminated or was isolated; it does NOT prove the remote
        # write landed (the R5 counterexample: executor terminated,
        # write never executed, operator claims APPLIED and the
        # business state converges on a claim). The claimed terminal
        # state must match a FRESH principal readback — the same
        # discipline resolve_deletion_case applies to deletion
        # evidence. A mismatch or an unavailable readback changes
        # nothing and consumes nothing.
        plan = detail.get("plan")
        try:
            remote = _check_principal(client, detail["pid"], detail["address"])
            if terminal == "APPLIED":
                # Provable only against a committed plan whose
                # postcondition the remote state now satisfies
                # (remote writes are issued only after the plan is
                # stored on the op, so no plan means no write).
                if plan is None:
                    return reject("REMOTE_RESULT_MISMATCH")
                if op["op_kind"] == "ENFORCE":
                    # R2 / SALES-07 M-01: ENFORCE ops resolve through
                    # this same gate; their postcondition is the
                    # enforcement plan's reached check, not a lifecycle
                    # phase target.
                    from . import enforcement as _enf_mod

                    reached = _enf_mod._enforce_reached(remote, plan, now)
                elif op["op_kind"] == "QUOTA_GRANT":
                    # R4 / SALES-07 M-06: a quota grant's postcondition
                    # is the remote disk quota equalling the plan's
                    # target — permissions/expiry are not its state.
                    reached = (client.disk_quota_of(remote)
                               == plan.get("quota_after"))
                elif op["op_kind"] == "TIER_SYNC":
                    # R3 / SALES-08 M-03: a tier sync's postcondition
                    # is the remote tier reaching the plan's target
                    # with the disabled set byte-identical to the
                    # plan's before-state — the same check
                    # reconcile_tier_op records as target-observed
                    # evidence. The lifecycle restriction check below
                    # is not its state.
                    from . import sending_tier as _tier_verify

                    _rb_perms = _permissions(remote)
                    _before = plan.get("permissions_before") or {}
                    reached = (
                        _tier_verify.tier_of_permissions(_rb_perms)
                        == plan.get("target")
                        and (_rb_perms.get("disabledPermissions") or {})
                        == (_before.get("disabledPermissions") or {}))
                else:
                    reached = _restriction_reached(
                        remote, plan, detail["target"], now)
                if not reached:
                    return reject("REMOTE_RESULT_MISMATCH")
                verification = {
                    "terminal_state": "APPLIED",
                    "verified_at": utc_iso(now),
                    "permissions": _permissions_projection(_permissions(remote)),
                    "credentials": _credential_fingerprint(remote),
                }
                if op["op_kind"] == "QUOTA_GRANT":
                    verification["quota_bytes"] = client.disk_quota_of(
                        remote)
            elif plan is None:
                # No plan was ever committed, so no remote write can
                # be in flight: NOT_APPLIED is proven by construction.
                verification = {
                    "terminal_state": "NOT_APPLIED",
                    "verified_at": utc_iso(now),
                    "basis": "NO_PLAN_COMMITTED",
                }
            elif op["op_kind"] == "QUOTA_GRANT":
                # R4 / SALES-07 M-06: NOT_APPLIED for a quota grant is
                # proven by the remote disk quota still equalling the
                # plan's pre-write reading — the permissions/expiry
                # comparison below is not its state.
                if client.disk_quota_of(remote) == plan.get("quota_before"):
                    verification = {
                        "terminal_state": "NOT_APPLIED",
                        "verified_at": utc_iso(now),
                        "basis": "REMOTE_UNCHANGED_VS_PLAN",
                        "quota_bytes": client.disk_quota_of(remote),
                    }
                else:
                    return reject("REMOTE_RESULT_MISMATCH")
            elif op["op_kind"] == "TIER_SYNC":
                # R3 / SALES-08 M-03: NOT_APPLIED for a tier sync is
                # proven by the remote permissions still equalling
                # the plan's before-state in full. A tier plan
                # carries no expiry snapshot, so the generic
                # permissions+expiry comparison below is not its
                # state (and would KeyError on expiry_before).
                _tier_before = plan["permissions_before"] or {
                    "@type": "Inherit"}
                if _permissions(remote) == _tier_before:
                    verification = {
                        "terminal_state": "NOT_APPLIED",
                        "verified_at": utc_iso(now),
                        "basis": "REMOTE_UNCHANGED_VS_PLAN",
                    }
                else:
                    return reject("REMOTE_RESULT_MISMATCH")
            elif (_permissions(remote) == plan["permissions_before"]
                  and (plan["expiry_before"] is None
                       or _expiry_snapshot(remote) == plan["expiry_before"])):
                verification = {
                    "terminal_state": "NOT_APPLIED",
                    "verified_at": utc_iso(now),
                    "basis": "REMOTE_UNCHANGED_VS_PLAN",
                }
            else:
                # The remote state is neither the plan's before-state
                # nor (as claimed) safely unexecuted: the outcome is
                # indeterminate and NOT_APPLIED is not provable.
                # Protection stays; the evidence is not consumed.
                return reject("REMOTE_RESULT_MISMATCH")
        except (StalwartError, ValueError, TypeError):
            return reject("READBACK_UNAVAILABLE")

        remote_ops.consume_op_termination_record(conn, record["id"], now)
        resolution = {
            "operator": operator,
            "executor": executor,
            "execution_epoch": int(execution_epoch),
            "terminal_state": terminal,
            "termination_record_id": record["id"],
            "termination_kind": record["kind"],
            "remote_verification": verification,
            "resolved_at": utc_iso(now),
        }
        detail["manual_resolution"] = resolution
        if terminal == "NOT_APPLIED":
            remote_ops.update(conn, op, "FAILED", now, detail)
            if op["op_kind"] == "RENEWAL_APPLY":
                conn.execute(
                    "UPDATE renewal_jobs SET job_status='PENDING', "
                    "last_error_code=NULL, last_error_at=NULL, updated_at=? "
                    "WHERE order_id=? AND job_status='MANUAL_REVIEW'",
                    (utc_iso(now), op["op_ref"]),
                )
            _audit(conn, operator, "REMOTE_OP_RESOLVED", op_id, resolution, now)
            return {"ok": True, "state": "FAILED",
                    "op": dict(remote_ops.get_op(conn, op_id))}

        # APPLIED: persist the resolution note on the op, then converge
        # the business state in this same transaction.
        remote_ops.update(conn, op, op["state"], now, detail)
        fresh = remote_ops.get_op(conn, op_id)
        if op["op_kind"] == "ENFORCE":
            # R2 / SALES-07 M-01: business convergence for ENFORCE is
            # the enforcement marks + freeze-hold ledger converging
            # to the plan, inside this same transaction.
            from . import enforcement as _enf_mod

            _enf_mod._converge_enforce_resolution(conn, fresh, detail, now)
        elif op["op_kind"] == "LIFECYCLE_ADVANCE":
            target = detail["target"]
            _finish_restriction_op(conn, fresh, now)
            if sub["lifecycle_status"] != target:
                if not _record_advance(conn, account, sub, target, now,
                                       detail["pid"], detail["address"]):
                    raise RuntimeError("生命周期业务收敛失败")
        elif op["op_kind"] == "QUOTA_GRANT":
            # R4 / SALES-07 M-06: business convergence for a quota
            # grant is the grant ledger reaching APPLIED on the
            # strength of the verified readback, inside this same
            # transaction, with the op itself closing — the account
            # protection releases only here, never at failure time.
            # (NOT_APPLIED needs no grant write: the ledger never
            # left PENDING_REMOTE while the op was unresolved, and
            # the generic path above converges the op to FAILED,
            # after which the grant may simply be re-applied.)
            conn.execute(
                "UPDATE quota_grants SET status='APPLIED', "
                "applied_at=? WHERE id=?",
                (utc_iso(now), detail["grant_id"]))
            remote_ops.update(conn, fresh, "DONE", now)
            _audit(conn, operator, "QUOTA_GRANT_APPLIED",
                   op["account_id"],
                   {"grant_id": detail["grant_id"],
                    "quota_bytes": plan["quota_after"],
                    "via": "REMOTE_OP_RESOLUTION"}, now)
        elif op["op_kind"] == "TIER_SYNC":
            # R3 / SALES-08 M-03: business convergence for a tier sync
            # is the op closing on the strength of the verified
            # readback, inside this same transaction. The ledger tier
            # already names the target — the sync exists to converge
            # the remote to it — so no further business state moves;
            # the closure plus its TIER_SYNCED audit are the
            # convergence. (NOT_APPLIED needs no tier write either:
            # the generic path above converges the op to FAILED and
            # the next lifecycle sweep re-drives the sync.)
            from . import sending_tier as _tier_conv

            remote_ops.update(conn, fresh, "DONE", now)
            _audit(conn, operator, "TIER_SYNCED", op["account_id"],
                   {"from": _tier_conv.tier_of_permissions(
                       plan["permissions_before"]),
                    "to": plan["target"],
                    "via": "REMOTE_OP_RESOLUTION"}, now)
        else:  # RENEWAL_APPLY
            claimed_job = _claim_job_for_resolution(conn, job, operator, now)
            existing = conn.execute(
                "SELECT 1 FROM subscriptions WHERE order_id=?", (op["op_ref"],),
            ).fetchone()
            if existing:
                _finish_restriction_op(conn, fresh, now)
                orders.set_fulfillment(conn, op["op_ref"], "COMPLETED", now,
                                       order_status="COMPLETED",
                                       account_id=op["account_id"])
                _finish_job(conn, claimed_job, "SUCCEEDED", now)
            else:
                _converge_renewal(conn, claimed_job, order, account, sub,
                                  fresh, now, detail["address"])
        _audit(conn, operator, "REMOTE_OP_RESOLVED", op_id, resolution, now)
        return {"ok": True, "state": "DONE",
                "op": dict(remote_ops.get_op(conn, op_id))}


def _confirm_deletion(conn, case, account, sub, op, now):
    # R3 / M-05-R1：权威删除登记不可绕过——路径在确认开始即解析
    # （env 优先，否则销售库同目录的默认权威文件），解析不出就
    # 拒绝确认删除（本函数在 immediate 事务内，抛错即整体回滚，
    # 删除不落定），绝不重演 R2「env 未配置就跳过登记」。
    from . import backup as _backup_mod

    _authority = _backup_mod.resolve_authority_path(conn)
    if not _authority:
        raise RuntimeError(
            "DELETION_AUTHORITY_UNRESOLVED：权威删除记录路径不可解析"
            "（env 未配置且销售库无文件路径），拒绝确认删除")
    remote_ops.update(conn, op, "DONE", now)
    case_id = case["id"]
    account_id = account["id"]
    name = case["normalized_address"]
    pid = case["stalwart_principal_id"]
    ts = utc_iso(now)
    epoch = account["ownership_epoch"]
    conn.execute(
        "INSERT INTO tombstones (id, normalized_address, former_account_id, "
        "former_principal_id, ownership_epoch, deleted_at, reason_code, reuse_allowed, "
        "purged_at, purge_verified_at, release_approved_at, deletion_case_id, operator) "
        "VALUES (?, ?, ?, ?, ?, ?, 'EXPIRED_UNRENEWED', 1, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, name, account_id, pid, epoch, ts, ts, ts,
         case["decided_at"], case_id, case["decided_by"]),
    )
    if not claims.convert_account_to_tombstone(conn, name, account_id, now):
        raise RuntimeError("删户后锁名转墓碑失败")
    conn.execute("UPDATE mail_accounts SET status='DELETED', updated_at=? WHERE id=?", (ts, account_id))
    conn.execute(
        "UPDATE subscriptions SET lifecycle_status='DELETED', lifecycle_changed_at=? WHERE id=?",
        (ts, sub["id"]),
    )
    conn.execute(
        "UPDATE deletion_cases SET status='EXECUTED', execution_state='CONFIRMED', executed_at=?, purge_verified_at=? WHERE id=?",
        (ts, ts, case_id),
    )
    # COMM-CAP-01：删除确认漏斗内终结该账户的 HANDED_OVER 预留
    # （同事务；原语自带 CAP-D01 全绑定硬门，抛错即整笔删除确认
    # 回滚——宁可删除不确认，不可确认了却漏释放）。放在权威账本
    # 登记之前：账本登记失败时本地释放随事务一并回滚（§4.8）。
    from . import capacity as _capacity_mod

    # CAP-D01-R1：释放前由漏斗签发权威守卫——签发即实际加载权威账本
    # （缺失/未初始化拒绝）并预核既有记录身份；原语只能在本事务内
    # 凭守卫执行，不再有可独立提交的释放路径。
    _guard = _capacity_mod.deletion_confirm_guard(
        conn, account_id=account_id, normalized_address=name,
        principal_id=pid, ownership_epoch=epoch, deletion_case_id=case_id)
    _capacity_mod.release_handed_over_for_deleted_account(
        conn, account_id, now, actor=case["decided_by"],
        deletion_case_id=case_id, source="DELETION_CONFIRM",
        authority_guard=_guard)
    _audit(conn, case["decided_by"], "ACCOUNT_DELETED", account_id, {
        "principal_id": pid, "ownership_epoch": epoch,
    }, now)
    # R2 / SALES-07 M-05 + R3 / M-05-R1: deletion completion is
    # registered in the INDEPENDENT authoritative deletion record
    # (separate file, never part of a sales-db snapshot) so a
    # restore of a pre-deletion backup can be reconciled against
    # it. Registration is unconditional: the path was resolved and
    # verified at the top of this function (fail-closed), so this
    # point always writes the record.
    # CAP-AUTH-R1：登记收尾经守卫复核——账本已有记录时 principal/
    # epoch/删除案件与当前删除事实完全一致才算合法幂等；冲突记录
    # 保持原样并抛错，本事务内的本地释放随之整体回滚。
    _capacity_mod.verify_and_register_authority(
        _guard, deleted_at=ts, actor=case["decided_by"])
    return {"ok": True, "blocked_reason": None}


def list_deletion_manifest(conn) -> list[dict]:
    # Backup restore must filter deleted principal IDs with this manifest.
    # A live restore drill belongs to joint acceptance.
    return [dict(row) for row in conn.execute(
        "SELECT * FROM tombstones ORDER BY deleted_at, normalized_address, ownership_epoch"
    )]


# ---------------------------------------------------------------------------
# COMM-CAP-01 历史修复编排（已确认删除账户的存量 HANDED_OVER 预留）。
#
# 与永久路径共用同一终结原语 capacity.release_handed_over_for_deleted_
# account（同一套守卫、同一套审计），本层只负责候选枚举、证据门、
# 冻结清单（CAP-D03）与逐账户独立事务的汇总报告。
#
# CAP-D02：证据门为全绑定核对——account_id、principal_id、
# ownership_epoch、deletion_case_id、purge_verified_at 必须在账户/
# 墓碑/案件/权威记录间一致；恢复过滤（backup.apply_restore_filter）
# 产生的未清除验证墓碑（purged_at/purge_verified_at 为 NULL）不得
# 作为释放依据。
# CAP-D04：回滚口径——dry-run 失败只切回原镜像；apply 失败靠各账户
# 事务自身回滚；部分已提交保留审计事实、按幂等重跑收敛；禁止无条件
# 快照覆盖。本函数不做任何快照恢复动作。
# ---------------------------------------------------------------------------


def _historical_release_evidence(conn, reservation, authority_by_id):
    """逐行证据门：返回 (ok, reason, deletion_case_id)。fail-closed。"""
    account_id = reservation["handover_account_id"]
    if not account_id:
        return False, "MISSING_HANDOVER_ACCOUNT_ID", None
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)
    ).fetchone()
    if account is None:
        return False, "ACCOUNT_NOT_FOUND", None
    if account["status"] != "DELETED":
        return False, "ACCOUNT_NOT_DELETED", None
    authority = authority_by_id.get(account_id)
    if authority is None:
        return False, "AUTHORITY_RECORD_MISSING", None
    if authority["principal_id"] != account["stalwart_principal_id"]:
        return False, "AUTHORITY_PRINCIPAL_MISMATCH", None
    if int(authority["ownership_epoch"]) != int(account["ownership_epoch"]):
        return False, "AUTHORITY_EPOCH_MISMATCH", None
    cases = conn.execute(
        "SELECT * FROM deletion_cases WHERE account_id=? "
        "AND status='EXECUTED' AND execution_state='CONFIRMED'",
        (account_id,),
    ).fetchall()
    for case in cases:
        if authority["deletion_case_id"] != case["id"]:
            continue
        if case["stalwart_principal_id"] != account["stalwart_principal_id"]:
            continue
        if not case["purge_verified_at"]:
            continue
        tomb = conn.execute(
            "SELECT * FROM tombstones WHERE former_account_id=? "
            "AND deletion_case_id=?",
            (account_id, case["id"]),
        ).fetchone()
        if tomb is None:
            continue
        if tomb["former_principal_id"] != account["stalwart_principal_id"]:
            continue
        if int(tomb["ownership_epoch"]) != int(account["ownership_epoch"]):
            continue
        if not tomb["purged_at"] or not tomb["purge_verified_at"]:
            # 恢复过滤中和出的墓碑恒属此类：只证明销售侧状态已中和，
            # 不证明远端清除——不得作为历史释放依据（CAP-D02 反例）。
            continue
        return True, "OK", case["id"]
    return False, "EVIDENCE_BINDING_MISMATCH", None


class _RepairTargetChanged(RuntimeError):
    """写事务内目标与冻结清单/证据门不一致（CAP-D02-R1/D03-R1/R2）。"""


def _verified_already_released(conn, row, frozen):
    """ALREADY_RELEASED 幂等复核（CAP-D03-R2）：仅状态字段不足以报
    成功——必须重验冻结身份（account_id/代次/quota/删除案件绑定）
    与既有释放审计（事件在位且 detail 与冻结身份一致）。"""
    import json as _json

    if row is None or row["status"] != "RELEASED":
        return False
    if row["handover_account_id"] != frozen["account_id"]:
        return False
    if int(row["handover_generation"]) != int(frozen["handover_generation"]):
        return False
    if int(row["quota_bytes"]) != int(frozen["quota_bytes"]):
        return False
    audits = conn.execute(
        "SELECT * FROM audit_events WHERE event_type=? AND subject_ref=?",
        (_capacity_event_type(), row["id"]),
    ).fetchall()
    if len(audits) != 1:
        return False
    try:
        detail = _json.loads(audits[0]["detail_json"])
    except (ValueError, TypeError):
        return False
    if detail.get("account_id") != frozen["account_id"]:
        return False
    if frozen.get("deletion_case_id") and \
            detail.get("deletion_case_id") != frozen["deletion_case_id"]:
        return False
    if int(detail.get("handover_generation", -1)) != int(frozen["handover_generation"]):
        return False
    if int(detail.get("quota_bytes", -1)) != int(frozen["quota_bytes"]):
        return False
    return True


def _capacity_event_type():
    from . import capacity as _capacity_mod

    return _capacity_mod.RELEASE_EVENT_TYPE


def repair_handed_over_releases(conn, now, *, operator, dry_run,
                                allowlist=None):
    """历史 HANDED_OVER 预留修复编排。

    allowlist（CAP-D03）：None 表示不限制（仅供隔离/演练）；生产
    --apply 必须传入冻结清单 [{reservation_id, account_id,
    handover_generation, quota_bytes, deletion_case_id}]。

    清单模式三段语义（CAP-D03-R2）：
    1. 结构校验：清单外候选、清单目标缺失或冻结字段不符 → 整批
       ABORTED、零写入；
    2. 全批预检：全部冻结目标通过完整证据门（已 RELEASED 目标须过
       冻结身份＋既有释放审计复核）才许开始任何写入；任一目标预检
       不符 → 整批 ABORTED、零写入；
    3. 逐目标独立事务执行：每笔事务内重读目标行与完整证据（账户/
       墓碑/案件＋重新加载的权威记录）重做四方绑定，并以冻结 ID
       集合约束原语实际释放集合（CAP-D02-R1/D03-R1）；执行中发现
       目标变化/异常 → 停止新增写入、保留此前合法提交，报告
       PARTIAL 并列明已释放/拒绝/未执行。

    无清单模式（隔离/演练）：逐行证据门＋事务内再验证的尽力修复，
    跳过行记 SKIPPED_<原因>、整批 PARTIAL，不作为生产路径。

    返回报告 dict：status 为 DRY_RUN / COMPLETE / PARTIAL /
    ABORTED，entries 逐行列明结果与拒绝原因；部分完成如实标注，
    绝不包装为整批成功。
    """
    from . import backup as _backup_mod
    from . import capacity as _capacity_mod

    if not operator:
        raise ValueError("OPERATOR_MISSING")
    authority_path = _backup_mod.resolve_authority_path(conn)
    if not authority_path:
        raise RuntimeError(
            "DELETION_AUTHORITY_UNRESOLVED：权威删除记录路径不可解析，"
            "历史修复整批中止")
    # 账本文件缺失/未初始化直接抛错整批中止，不降级为逐行跳过。
    authority_records = _backup_mod.load_authoritative_deletions(authority_path)
    authority_by_id = {r["account_id"]: r for r in authority_records}

    report = {
        "operator": operator,
        "dry_run": bool(dry_run),
        "allowlist_enforced": allowlist is not None,
        "entries": [],
        "released_reservation_ids": [],
        "rejected_reservation_ids": [],
        "not_executed_reservation_ids": [],
    }

    if allowlist is None:
        return _repair_scan_mode(
            conn, now, operator=operator, dry_run=dry_run,
            authority_by_id=authority_by_id, report=report)

    allowed = {e["reservation_id"]: e for e in allowlist}
    candidates = [dict(r) for r in conn.execute(
        "SELECT * FROM capacity_reservations WHERE status='HANDED_OVER' "
        "ORDER BY handover_generation, id")]
    report["candidate_count"] = len(candidates)
    by_id = {c["id"]: c for c in candidates}

    # ---- 阶段 1：结构校验（冻结清单与当前候选集合的静态一致性） ----
    problems = []
    for rid in sorted(set(by_id) - set(allowed)):
        problems.append(f"EXTRA_CANDIDATE:{rid}")
    for rid, entry in allowed.items():
        row = by_id.get(rid)
        if row is None:
            existing = conn.execute(
                "SELECT * FROM capacity_reservations WHERE id=?",
                (rid,)).fetchone()
            if existing is None:
                problems.append(f"TARGET_MISSING:{rid}")
            # 已 RELEASED 的目标在阶段 2 做幂等复核，不在此判缺失。
            continue
        if (row["handover_account_id"] != entry["account_id"]
                or int(row["handover_generation"]) != int(entry["handover_generation"])
                or int(row["quota_bytes"]) != int(entry["quota_bytes"])):
            problems.append(f"TARGET_FIELD_MISMATCH:{rid}")
    if problems:
        report["status"] = "ABORTED"
        report["phase"] = "STRUCTURAL_CHECK"
        report["problems"] = problems
        report["not_executed_reservation_ids"] = sorted(allowed)
        return report

    # ---- 阶段 2：全批预检（全部目标通过完整证据门才许开始写入） ----
    plan = []  # 每项目标的执行计划：{entry, frozen, case_id, already}
    precheck_failed = False
    for rid in sorted(allowed, key=lambda r: (
            int(allowed[r]["handover_generation"]), r)):
        frozen = allowed[rid]
        entry = {
            "reservation_id": rid,
            "account_id": frozen["account_id"],
            "handover_generation": frozen["handover_generation"],
            "quota_bytes": frozen["quota_bytes"],
        }
        row = by_id.get(rid)
        if row is None:
            existing = conn.execute(
                "SELECT * FROM capacity_reservations WHERE id=?",
                (rid,)).fetchone()
            if _verified_already_released(conn, existing, frozen):
                entry["result"] = "ALREADY_RELEASED"
                plan.append({"entry": entry, "frozen": frozen,
                             "case_id": frozen.get("deletion_case_id"),
                             "already": True})
            else:
                entry["result"] = "REJECTED_ALREADY_RELEASED_UNVERIFIED"
                precheck_failed = True
                plan.append({"entry": entry, "frozen": frozen,
                             "case_id": None, "already": False})
            report["entries"].append(entry)
            continue
        ok, reason, case_id = _historical_release_evidence(
            conn, row, authority_by_id)
        if not ok:
            entry["result"] = f"SKIPPED_{reason}"
            precheck_failed = True
            plan.append({"entry": entry, "frozen": frozen,
                         "case_id": None, "already": False})
            report["entries"].append(entry)
            continue
        if frozen.get("deletion_case_id") \
                and frozen["deletion_case_id"] != case_id:
            entry["result"] = "REJECTED_CASE_MISMATCH"
            precheck_failed = True
            plan.append({"entry": entry, "frozen": frozen,
                         "case_id": None, "already": False})
            report["entries"].append(entry)
            continue
        entry["deletion_case_id"] = case_id
        plan.append({"entry": entry, "frozen": frozen,
                     "case_id": case_id, "already": False})
        report["entries"].append(entry)

    if dry_run:
        for item in plan:
            if "result" not in item["entry"]:
                item["entry"]["result"] = "WOULD_RELEASE"
        report["status"] = "DRY_RUN"
        report["precheck_ok"] = not precheck_failed
        return report
    if precheck_failed:
        for item in plan:
            if "result" not in item["entry"]:
                item["entry"]["result"] = "NOT_EXECUTED"
        report["status"] = "ABORTED"
        report["phase"] = "PRECHECK"
        report["rejected_reservation_ids"] = [
            item["entry"]["reservation_id"] for item in plan
            if item["entry"].get("result", "").startswith(
                ("SKIPPED_", "REJECTED_"))]
        report["not_executed_reservation_ids"] = [
            item["entry"]["reservation_id"] for item in plan
            if item["entry"].get("result") == "NOT_EXECUTED"]
        return report

    # ---- 阶段 3：逐目标独立事务执行（事务内完整再验证） ----
    stopped = False
    for idx, item in enumerate(plan):
        entry = item["entry"]
        if item["already"]:
            continue  # 幂等复核已在预检通过，无写入
        if stopped:
            entry["result"] = "NOT_EXECUTED"
            report["not_executed_reservation_ids"].append(
                entry["reservation_id"])
            continue
        rid = entry["reservation_id"]
        frozen = item["frozen"]
        try:
            with immediate(conn):
                # CAP-D02-R1：事务内重读目标预留/账户/案件/墓碑，并以
                # 重新加载（完整性校验）的权威记录重做四方绑定；不得
                # 以事务外旧候选行作为写入依据。
                fresh_records = _backup_mod.load_authoritative_deletions(
                    authority_path)
                fresh_authority_by_id = {
                    r["account_id"]: r for r in fresh_records}
                fresh = conn.execute(
                    "SELECT * FROM capacity_reservations WHERE id=?",
                    (rid,)).fetchone()
                if fresh is None or fresh["status"] != "HANDED_OVER":
                    raise _RepairTargetChanged(
                        f"TARGET_STATE_CHANGED:{rid}")
                if (fresh["handover_account_id"] != frozen["account_id"]
                        or int(fresh["handover_generation"])
                        != int(frozen["handover_generation"])
                        or int(fresh["quota_bytes"])
                        != int(frozen["quota_bytes"])):
                    raise _RepairTargetChanged(
                        f"TARGET_FIELD_CHANGED:{rid}")
                ok, reason, case_id = _historical_release_evidence(
                    conn, dict(fresh), fresh_authority_by_id)
                if not ok:
                    raise _RepairTargetChanged(
                        f"EVIDENCE_CHANGED:{rid}:{reason}")
                if frozen.get("deletion_case_id") \
                        and frozen["deletion_case_id"] != case_id:
                    raise _RepairTargetChanged(
                        f"CASE_CHANGED:{rid}")
                account = conn.execute(
                    "SELECT * FROM mail_accounts WHERE id=?",
                    (frozen["account_id"],)).fetchone()
                guard = _capacity_mod.historical_repair_guard(
                    account_id=frozen["account_id"],
                    normalized_address=account["normalized_address"],
                    principal_id=account["stalwart_principal_id"],
                    ownership_epoch=int(account["ownership_epoch"]),
                    deletion_case_id=case_id,
                    authority_record=fresh_authority_by_id.get(
                        frozen["account_id"]))
                released = _capacity_mod.release_handed_over_for_deleted_account(
                    conn, frozen["account_id"], now,
                    actor=operator, deletion_case_id=case_id,
                    source="HISTORICAL_REPAIR", authority_guard=guard,
                    expected_reservation_ids=[rid])
                if released != [rid]:
                    raise _RepairTargetChanged(
                        f"RELEASE_SET_MISMATCH:{rid}:{released}")
        except Exception as exc:  # 本目标事务已回滚：停止新增写入
            entry["result"] = "FAILED_STOP"
            entry["error"] = f"{type(exc).__name__}: {exc}"
            report["rejected_reservation_ids"].append(rid)
            stopped = True
            continue
        entry["result"] = "RELEASED"
        entry["released_reservation_ids"] = released
        report["released_reservation_ids"].extend(released)

    if report["released_reservation_ids"]:
        with immediate(conn):
            _audit(conn, operator, "CAPACITY_HISTORICAL_REPAIR_APPLIED",
                   "COMM-CAP-01", {
                       "candidate_count": len(candidates),
                       "released_count": len(report["released_reservation_ids"]),
                       "released_reservation_ids": report["released_reservation_ids"],
                       "rejected_reservation_ids": report["rejected_reservation_ids"],
                       "not_executed_reservation_ids": report["not_executed_reservation_ids"],
                   }, now)
    results = [e["result"] for e in report["entries"]]
    if all(r in ("RELEASED", "ALREADY_RELEASED") for r in results):
        report["status"] = "COMPLETE"
    elif report["released_reservation_ids"] or \
            any(r == "ALREADY_RELEASED" for r in results):
        report["status"] = "PARTIAL"
        report["phase"] = "EXECUTION"
    else:
        report["status"] = "ABORTED"
        report["phase"] = "EXECUTION"
    return report


def _repair_scan_mode(conn, now, *, operator, dry_run, authority_by_id,
                      report):
    """无清单扫描模式（隔离/演练专用）：逐行证据门＋逐账户事务内
    再验证的尽力修复。生产 --apply 强制冻结清单，不走本模式。"""
    from . import backup as _backup_mod
    from . import capacity as _capacity_mod

    authority_path = _backup_mod.resolve_authority_path(conn)
    candidates = [dict(r) for r in conn.execute(
        "SELECT * FROM capacity_reservations WHERE status='HANDED_OVER' "
        "ORDER BY handover_generation, id")]
    report["candidate_count"] = len(candidates)
    seen_accounts = set()
    for row in candidates:
        entry = {
            "reservation_id": row["id"],
            "account_id": row["handover_account_id"],
            "handover_generation": row["handover_generation"],
            "quota_bytes": row["quota_bytes"],
        }
        ok, reason, case_id = _historical_release_evidence(
            conn, row, authority_by_id)
        if not ok:
            entry["result"] = f"SKIPPED_{reason}"
            report["entries"].append(entry)
            continue
        entry["deletion_case_id"] = case_id
        if dry_run:
            entry["result"] = "WOULD_RELEASE"
            report["entries"].append(entry)
            continue
        account_id = row["handover_account_id"]
        if account_id in seen_accounts:
            entry["result"] = "ALREADY_RELEASED"
            report["entries"].append(entry)
            continue
        seen_accounts.add(account_id)
        try:
            with immediate(conn):
                fresh_records = _backup_mod.load_authoritative_deletions(
                    authority_path)
                fresh_authority_by_id = {
                    r["account_id"]: r for r in fresh_records}
                fresh = conn.execute(
                    "SELECT * FROM capacity_reservations WHERE id=?",
                    (row["id"],)).fetchone()
                if fresh is None or fresh["status"] != "HANDED_OVER":
                    raise _RepairTargetChanged(
                        f"TARGET_STATE_CHANGED:{row['id']}")
                ok2, reason2, case_id2 = _historical_release_evidence(
                    conn, dict(fresh), fresh_authority_by_id)
                if not ok2 or case_id2 != case_id:
                    raise _RepairTargetChanged(
                        f"EVIDENCE_CHANGED:{row['id']}:{reason2}")
                account = conn.execute(
                    "SELECT * FROM mail_accounts WHERE id=?",
                    (account_id,)).fetchone()
                guard = _capacity_mod.historical_repair_guard(
                    account_id=account_id,
                    normalized_address=account["normalized_address"],
                    principal_id=account["stalwart_principal_id"],
                    ownership_epoch=int(account["ownership_epoch"]),
                    deletion_case_id=case_id,
                    authority_record=fresh_authority_by_id.get(account_id))
                released = _capacity_mod.release_handed_over_for_deleted_account(
                    conn, account_id, now,
                    actor=operator, deletion_case_id=case_id,
                    source="HISTORICAL_REPAIR", authority_guard=guard)
        except Exception as exc:
            entry["result"] = "FAILED"
            entry["error"] = f"{type(exc).__name__}: {exc}"
            report["entries"].append(entry)
            continue
        if released:
            entry["result"] = "RELEASED"
            entry["released_reservation_ids"] = released
            report["released_reservation_ids"].extend(released)
        else:
            entry["result"] = "ALREADY_RELEASED"
        report["entries"].append(entry)

    if not dry_run and report["released_reservation_ids"]:
        with immediate(conn):
            _audit(conn, operator, "CAPACITY_HISTORICAL_REPAIR_APPLIED",
                   "COMM-CAP-01", {
                       "candidate_count": len(candidates),
                       "released_count": len(report["released_reservation_ids"]),
                       "released_reservation_ids": report["released_reservation_ids"],
                   }, now)
    results = [e["result"] for e in report["entries"]]
    if dry_run:
        report["status"] = "DRY_RUN"
    elif all(r in ("RELEASED", "ALREADY_RELEASED") for r in results):
        report["status"] = "COMPLETE"
    else:
        report["status"] = "PARTIAL"
    return report
