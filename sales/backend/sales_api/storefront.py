"""店面服务层（SALES-04）：把 SALES-01～03 的模块能力编排成页面
所需的业务动作。纯函数＋conn 注入，HTTP 层（app.py）只做协议适配。

硬门不放松（前端不得绕过）：
- 价格一律后端引擎：展示走 pricing.compute_monthly / list_terms，
  建单走 pricing.quote 固化快照，金额不接受前端入参；
- 建单顺序：验名与可用性（投影新鲜）→恢复身份已验证→密码策略与
  哈希→报价快照→建单→锁名（预锁转正或正式锁）→容量准入预留→
  凭据预置；任一步失败整单回滚（关单＋销毁预置＋按资金安全口径
  释放锁与预留）；
- 订单状态对外只给页面展示映射（四组状态如实折叠），不泄露内部
  归属/占用类别；
- 找回/续租一律统一受理口径，不披露账户是否存在。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import account_access as access_mod
from . import availability as availability_mod
from . import capacity as capacity_mod
from . import claims as claims_mod
from . import credentials as credentials_mod
from . import orders as orders_mod
from . import payments as payments_mod
from . import pricing as pricing_mod
from . import verification as verification_mod
from .db import immediate, parse_iso, utc_iso
from .names import normalize_and_validate

DOMAIN = "nopei.com"
TERMS_VERSION = "2026-12-02.1"
PRIVACY_VERSION = "2026-12-02.1"
JST = timezone(timedelta(hours=9))

# 建单失败的对外原因（页面按 I-07 统一文案映射，不带内部细节）
ERR_OCCUPIED = "OCCUPIED"
ERR_STALE = "STALE"
ERR_INVALID_NAME = "INVALID_NAME"
ERR_PASSWORD_POLICY = "PASSWORD_POLICY"
ERR_PASSWORD_MISMATCH = "PASSWORD_MISMATCH"
ERR_RECOVERY_UNVERIFIED = "RECOVERY_UNVERIFIED"
ERR_CAPACITY = "CAPACITY"
ERR_SALES_CLOSED = "SALES_CLOSED"
ERR_TERM = "TERM"
ERR_SESSION = "SESSION"
ERR_NOT_FOUND = "NOT_FOUND"
ERR_STATE = "STATE"


class StorefrontError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------- 会话


def new_session(conn: sqlite3.Connection, now: datetime) -> str:
    session_id = secrets.token_urlsafe(32)
    ts = utc_iso(now)
    with immediate(conn):
        conn.execute(
            "INSERT INTO web_sessions (id, data_json, created_at, updated_at) "
            "VALUES (?, '{}', ?, ?)",
            (session_id, ts, ts),
        )
    return session_id


def get_session(conn: sqlite3.Connection, session_id: str | None) -> dict | None:
    if not session_id:
        return None
    row = conn.execute(
        "SELECT * FROM web_sessions WHERE id=?", (session_id,)
    ).fetchone()
    if row is None:
        return None
    data = json.loads(row["data_json"] or "{}")
    data["_id"] = row["id"]
    return data


def save_session(conn: sqlite3.Connection, session: dict, now: datetime) -> None:
    payload = {k: v for k, v in session.items() if not k.startswith("_")}
    with immediate(conn):
        conn.execute(
            "UPDATE web_sessions SET data_json=?, updated_at=? WHERE id=?",
            (json.dumps(payload), utc_iso(now), session["_id"]),
        )


# ------------------------------------------------------------------- 可用性


def availability_view(
    conn: sqlite3.Connection,
    raw_name: str,
    now: datetime,
    own_session_id: str | None = None,
) -> dict:
    """首页查名视图：状态枚举＋（可租时）月租与全部租期总价。

    own_session_id：本会话 id——名字仅被本会话自己的预锁占用时，对本人
    对本人仍报可租用（购买页回显）；被他人锁/保留/已有账户占用时一律
    occupied，不解释原因。
    """
    name = normalize_and_validate(raw_name)
    if name is None:
        return {"status": "invalid", "name": None}
    status = availability_mod.check_availability(conn, name, now)
    if status == availability_mod.OCCUPIED and own_session_id:
        claim = claims_mod.get_claim(conn, name)
        if (
            claim is not None
            and claim.get("checkout_session_id") == own_session_id
            and claim["claim_status"] == "ACTIVE"
            and not claim.get("funds_unresolved")
            and claim["expires_at"] is not None
            and parse_iso(claim["expires_at"]) > now
        ):
            status = availability_mod.AVAILABLE
    if status == availability_mod.INVALID:
        return {"status": "invalid", "name": name}
    if status == availability_mod.OCCUPIED:
        return {"status": "occupied", "name": name}
    if status == availability_mod.UNKNOWN_STALE:
        return {"status": "stale", "name": name}
    price = pricing_mod.compute_monthly(conn, name)
    terms = [
        {
            **t,
            "total_minor": pricing_mod.term_total(
                price.monthly_minor, t["months"], t["discount_bps"]
            ),
        }
        for t in pricing_mod.list_terms(conn)
    ]
    return {
        "status": "available",
        "name": name,
        "address": f"{name}@{DOMAIN}",
        "monthly_minor": price.monthly_minor,
        "feature_kind": price.feature_kind,
        "minimum_term_months": price.minimum_term_months,
        "terms": terms,
        "currency": pricing_mod.CURRENCY,
    }


# --------------------------------------------------------------------- 锁名


def start_preclaim(
    conn: sqlite3.Connection, session: dict, raw_name: str, now: datetime
) -> dict:
    """靓号卡/购买页预锁（PRE_CHECKOUT 5 分钟，§I-04）。

    同会话只许一个有效预锁：已有他名预锁先按归属释放。
    """
    name = normalize_and_validate(raw_name)
    if name is None:
        raise StorefrontError(ERR_INVALID_NAME)
    held = session.get("preclaim")
    if held and held["name"] != name:
        row = claims_mod.get_claim(conn, held["name"])
        if row is not None:
            claims_mod.release_claim(
                conn, held["name"], int(row["version"]), now,
                owner_ref=session["_id"],
            )
        session.pop("preclaim", None)
    result = claims_mod.create_claim(
        conn, name, now, phase="PRE_CHECKOUT", checkout_session_id=session["_id"]
    )
    if not result.ok:
        if result.reason == claims_mod.REASON_INVENTORY_STALE:
            raise StorefrontError(ERR_STALE)
        raise StorefrontError(ERR_OCCUPIED)
    session["preclaim"] = {
        "name": name,
        "version": int(result.claim["version"]),
        "expires_at": result.claim["expires_at"],
    }
    save_session(conn, session, now)
    return {"name": name, "expires_at": result.claim["expires_at"]}


def release_preclaim(conn: sqlite3.Connection, session: dict, now: datetime) -> None:
    held = session.get("preclaim")
    if not held:
        return
    row = claims_mod.get_claim(conn, held["name"])
    if row is not None:
        claims_mod.release_claim(
            conn, held["name"], int(row["version"]), now,
            owner_ref=session["_id"],
        )
    session.pop("preclaim", None)
    save_session(conn, session, now)


# ----------------------------------------------------------------- 恢复邮箱


def start_recovery_verification(
    conn: sqlite3.Connection, session: dict, email: str, now: datetime
) -> dict:
    """购买页恢复邮箱验证：建客户/身份并签发验证令牌（Outbox 待发）。

    不得用正在购买的 @nopei.com 地址作恢复邮箱（§G）。
    """
    email_norm = (email or "").strip().lower()
    if not email_norm or "@" not in email_norm or email_norm.endswith(f"@{DOMAIN}"):
        raise StorefrontError(ERR_RECOVERY_UNVERIFIED)
    customer_id = session.get("customer_id")
    if not customer_id:
        customer_id = verification_mod.create_customer(conn, now)
        session["customer_id"] = customer_id
    identity = verification_mod.get_or_create_identity(conn, customer_id, email_norm, now)
    session["recovery_identity_id"] = identity["id"]
    save_session(conn, session, now)
    if verification_mod.is_verified(identity):
        return {"identity_id": identity["id"], "verified": True}
    try:
        verification_mod.start_verification(conn, identity["id"], now)
    except verification_mod.CooldownError:
        raise StorefrontError(ERR_STATE)
    return {"identity_id": identity["id"], "verified": False}


def confirm_recovery_verification(
    conn: sqlite3.Connection, session: dict, token: str, now: datetime
) -> dict:
    identity_id = verification_mod.confirm_verification(conn, token, now)
    if identity_id is None:
        raise StorefrontError(ERR_STATE)
    if session.get("recovery_identity_id") not in (None, identity_id):
        raise StorefrontError(ERR_SESSION)
    session["recovery_identity_id"] = identity_id
    identity = verification_mod.get_identity(conn, identity_id)
    if identity is not None:
        session["customer_id"] = identity["customer_id"]
    save_session(conn, session, now)
    return {"identity_id": identity_id, "verified": True}


# --------------------------------------------------------------------- 建单


def _rollback_order(
    conn: sqlite3.Connection, order_no: str, name: str, now: datetime
) -> None:
    """建单中途失败的整单回滚：关单（销毁预置）＋释放容量预留＋释放锁。

    锁的释放走资金安全口径：本单从未建支付尝试、资金状态 UNPAID，
    funds_safe 裁决成立（无任何资金事件可能迟到）。
    """
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        return
    reservation_id = order.get("capacity_reservation_id")
    if not reservation_id:
        row = conn.execute(
            "SELECT id FROM capacity_reservations WHERE order_id=? "
            "AND status='RESERVED'",
            (order_no,),
        ).fetchone()
        reservation_id = row["id"] if row is not None else None
    if reservation_id:
        capacity_mod.release_capacity(conn, reservation_id, now)
    orders_mod.cancel_order(conn, order_no, now)
    claim = claims_mod.get_claim(conn, name)
    if (
        claim is not None
        and claim["claim_status"] == "ACTIVE"
        and claim.get("order_id") == order_no
    ):
        claims_mod.release_claim(
            conn, name, int(claim["version"]), now,
            owner_ref=order_no, funds_safe=True,
        )


def create_purchase_order(
    conn: sqlite3.Connection,
    session: dict,
    *,
    raw_name: str,
    term_code: str,
    password: str,
    password_confirm: str,
    recovery_identity_id: str,
    idempotency_key: str,
    terms_accepted: bool,
    admission: tuple[capacity_mod.DiskProbe, capacity_mod.AdmissionInputs],
    now: datetime,
) -> dict:
    """购买建单全链（见模块头注的顺序与回滚口径）。"""
    name = normalize_and_validate(raw_name)
    if name is None:
        raise StorefrontError(ERR_INVALID_NAME)
    if not terms_accepted:
        raise StorefrontError(ERR_STATE)
    if password != password_confirm:
        raise StorefrontError(ERR_PASSWORD_MISMATCH)
    try:
        credentials_mod.validate_password(password)
    except credentials_mod.PasswordPolicyError:
        raise StorefrontError(ERR_PASSWORD_POLICY)
    identity = verification_mod.get_identity(conn, recovery_identity_id)
    if identity is None or not verification_mod.is_verified(identity):
        raise StorefrontError(ERR_RECOVERY_UNVERIFIED)
    if session.get("recovery_identity_id") != recovery_identity_id:
        raise StorefrontError(ERR_SESSION)
    prior = conn.execute(
        "SELECT order_no FROM orders WHERE idempotency_key=?",
        (idempotency_key,),
    ).fetchone()
    if prior is not None:
        # 幂等重提：同键已建过单，直接返回原单视图，不重复锁名/预置
        # （须在可用性检查之前——首单的锁会让重提误判已被占用）
        return order_view(conn, str(prior["order_no"]), now)
    status = availability_mod.check_availability(conn, name, now)
    held = session.get("preclaim")
    own_preclaim = bool(
        held and held["name"] == name
        and claims_mod.get_claim(conn, name) is not None
        and claims_mod.get_claim(conn, name)["checkout_session_id"] == session["_id"]
    )
    if status == availability_mod.UNKNOWN_STALE:
        raise StorefrontError(ERR_STALE)
    if status == availability_mod.OCCUPIED and not own_preclaim:
        raise StorefrontError(ERR_OCCUPIED)
    customer_id = identity["customer_id"]
    session["customer_id"] = customer_id

    phc = credentials_mod.hash_password(password)
    try:
        quote = pricing_mod.quote(conn, name, term_code, now)
    except pricing_mod.BelowMinimumTerm:
        raise StorefrontError(ERR_TERM)
    except (pricing_mod.NotQuotable, ValueError):
        raise StorefrontError(ERR_OCCUPIED)

    order_no = orders_mod.create_order(
        conn,
        customer_id=customer_id,
        normalized_address=name,
        plan_code=quote.plan_code,
        plan_version=quote.plan_version,
        duration_months=quote.term_months,
        amount_minor=quote.quoted_amount_minor,
        currency=quote.currency,
        quota_bytes=quote.quota_bytes,
        idempotency_key=idempotency_key,
        now=now,
        order_type="PURCHASE",
        checkout_session_id=session["_id"],
        recovery_identity_id=recovery_identity_id,
        terms_version=TERMS_VERSION,
        privacy_version=PRIVACY_VERSION,
        payment_deadline=now + timedelta(seconds=claims_mod.CHECKOUT_TTL_SECONDS),
    )

    try:
        claim = claims_mod.get_claim(conn, name)
        if own_preclaim and claim is not None:
            converted = claims_mod.convert_precheckout_to_checkout(
                conn, name, session["_id"], order_no, int(claim["version"]), now
            )
            if not converted:
                raise StorefrontError(ERR_OCCUPIED)
        else:
            result = claims_mod.create_claim(
                conn, name, now, phase="CHECKOUT", order_id=order_no
            )
            if not result.ok:
                raise StorefrontError(ERR_OCCUPIED)
        disk, inputs = admission
        result, reservation_id = capacity_mod.admit_and_reserve(
            conn, name, quote.quota_bytes, disk, inputs, now, order_id=order_no
        )
        if not result.admitted or reservation_id is None:
            raise StorefrontError(
                ERR_SALES_CLOSED
                if result.reason == capacity_mod.REASON_SALES_DISABLED
                else ERR_CAPACITY
            )
        conn.execute(
            "UPDATE orders SET capacity_reservation_id=? WHERE order_no=?",
            (reservation_id, order_no),
        )
        credentials_mod.store_preset(conn, order_no, phc, now)
    except StorefrontError:
        _rollback_order(conn, order_no, name, now)
        raise
    except Exception:
        _rollback_order(conn, order_no, name, now)
        raise
    session.pop("preclaim", None)
    save_session(conn, session, now)
    return order_view(conn, order_no, now)


# ----------------------------------------------------------------- 订单视图


def _display_state(order: dict) -> str:
    """四组状态 → 页面状态（I-01/I-07 口径，如实折叠不掩盖）。"""
    if order["refund_status"] == "REFUND_PENDING":
        return "refund_pending"
    if order["refund_status"] == "REFUNDED":
        return "refunded"
    if order["order_status"] == "COMPLETED" or order["fulfillment_status"] == "COMPLETED":
        return "active"
    if order["fulfillment_status"] in ("FAILED", "MANUAL_REVIEW") or (
        order["order_status"] in ("PROVISION_FAILED", "MANUAL_REVIEW")
    ):
        return "provision_failed"
    if order["payment_status"] == "PAID":
        return "provisioning"
    if order["order_status"] in ("PAYMENT_EXPIRED",):
        return "expired"
    if order["order_status"] == "CANCELLED":
        return "cancelled"
    if order["order_status"] == "LATE_PAYMENT_REVIEW":
        return "provisioning"
    return "unpaid"


def order_view(conn: sqlite3.Connection, order_no: str, now: datetime) -> dict:
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise StorefrontError(ERR_NOT_FOUND)
    view = {
        "order_no": order["order_no"],
        "order_type": order["order_type"],
        "name": order["normalized_address"],
        "address": f"{order['normalized_address']}@{DOMAIN}",
        "amount_minor": int(order["amount_minor"]),
        "currency": order["currency"],
        "duration_months": int(order["duration_months"]),
        "state": _display_state(order),
        "order_status": order["order_status"],
        "payment_status": order["payment_status"],
        "fulfillment_status": order["fulfillment_status"],
        "refund_status": order["refund_status"],
        "payment_deadline": order["payment_deadline"],
        "paid_at": order["paid_at"],
    }
    if order.get("account_id"):
        sub = conn.execute(
            "SELECT starts_at, expires_at, status FROM subscriptions "
            "WHERE account_id=? ORDER BY created_at DESC LIMIT 1",
            (order["account_id"],),
        ).fetchone()
        if sub is not None:
            view["service_starts_at"] = sub["starts_at"]
            view["service_expires_at"] = sub["expires_at"]
            view["service_expires_jst"] = parse_iso(sub["expires_at"]).astimezone(JST).strftime(
                "%Y-%m-%d %H:%M JST"
            )
    attempts = payments_mod.list_attempts(conn, order_no)
    if attempts:
        latest = attempts[-1]
        view["attempt"] = {
            "status": latest["attempt_status"],
            "payment_type": latest["payment_type"],
            "pay_kind": latest["pay_kind"],
            "pay_target": latest["pay_target"],
        }
    claim = claims_mod.get_claim(conn, order["normalized_address"])
    if (
        claim is not None
        and claim["claim_status"] == "ACTIVE"
        and claim.get("order_id") == order_no
        and claim["expires_at"]
    ):
        view["claim_expires_at"] = claim["expires_at"]
    return view


def start_payment_attempt(
    conn: sqlite3.Connection,
    order_no: str,
    payment_type: str,
    client_ip: str,
    client: payments_mod.CilipayClient,
    now: datetime,
) -> dict:
    """建/复用支付尝试并向网关下单（尝试与下单语义全走 SALES-03）。"""
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise StorefrontError(ERR_NOT_FOUND)
    try:
        attempt = payments_mod.create_attempt(conn, order_no, payment_type, client_ip, now)
        attempt = payments_mod.submit_attempt(conn, client, attempt["id"], now)
    except ValueError as exc:
        raise StorefrontError(ERR_STATE) from exc
    return {
        "attempt_id": attempt["id"],
        "status": attempt["attempt_status"],
        "pay_kind": attempt["pay_kind"],
        "pay_target": attempt["pay_target"],
        "out_trade_no": attempt["out_trade_no"],
    }


# --------------------------------------------------------------------- 续租


def _local_part(raw_address: str) -> str | None:
    """完整地址 → 本地名（页面按 §G 输入完整地址；只剥本域后缀）。"""
    text = (raw_address or "").strip().lower()
    suffix = f"@{DOMAIN}"
    if text.endswith(suffix):
        text = text[: -len(suffix)]
    return normalize_and_validate(text)


def _account_and_identity(
    conn: sqlite3.Connection, raw_address: str
) -> tuple[dict, dict] | None:
    name = _local_part(raw_address)
    if name is None:
        return None
    account = access_mod.account_for_address(conn, name)
    if account is None or not account.get("recovery_identity_id"):
        return None
    identity = verification_mod.get_identity(conn, account["recovery_identity_id"])
    if identity is None or not verification_mod.is_verified(identity):
        return None
    return account, identity


def request_renewal_access(
    conn: sqlite3.Connection, raw_address: str, client_ip: str, now: datetime
) -> str:
    """续租身份确认请求：统一受理（不披露账户是否存在）；超限回
    'rate_limited'，其余一律 'accepted'。"""
    name = _local_part(raw_address) or ""
    for bucket, subject, limits in (
        ("renewal_addr", name, access_mod.RESET_LIMITS_ADDR),
        ("renewal_ip", client_ip, access_mod.RESET_LIMITS_IP),
    ):
        if not access_mod.within_limits(conn, bucket, subject, limits, now):
            return "rate_limited"
    found = _account_and_identity(conn, raw_address)
    if found is not None:
        account, identity = found
        last = access_mod.last_event_at(conn, "renewal_addr", name)
        if last is None or (now - last).total_seconds() >= access_mod.RESEND_COOLDOWN_SECONDS:
            access_mod.issue_token(
                conn,
                account_id=account["id"],
                recovery_identity_id=identity["id"],
                ownership_epoch=int(account["ownership_epoch"]),
                purpose=access_mod.PURPOSE_RENEWAL_ACCESS,
                recipient_email=identity["email"],
                address=f"{name}@{DOMAIN}",
                now=now,
            )
    access_mod.record_event(conn, "renewal_addr", name, now)
    access_mod.record_event(conn, "renewal_ip", client_ip, now)
    return "accepted"


def bind_renewal_token(
    conn: sqlite3.Connection, session: dict, token: str, now: datetime
) -> dict:
    row = access_mod.find_token(conn, token, access_mod.PURPOSE_RENEWAL_ACCESS)
    state = access_mod.token_state(row, now)
    if row is None or state != access_mod.STATE_VALID:
        raise StorefrontError(ERR_STATE)
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (row["account_id"],)
    ).fetchone()
    if account is None or int(account["ownership_epoch"]) != int(row["ownership_epoch"]):
        raise StorefrontError(ERR_STATE)
    access_mod.consume_token(conn, row["id"], now)
    session["renewal_account_id"] = row["account_id"]
    session["renewal_grant_expires_at"] = utc_iso(now + timedelta(minutes=30))
    save_session(conn, session, now)
    return renewal_info(conn, session, now)


def renewal_info(conn: sqlite3.Connection, session: dict, now: datetime) -> dict:
    account_id = session.get("renewal_account_id")
    grant = session.get("renewal_grant_expires_at")
    if not account_id or not grant or parse_iso(grant) <= now:
        raise StorefrontError(ERR_SESSION)
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (account_id,)
    ).fetchone()
    if account is None:
        raise StorefrontError(ERR_NOT_FOUND)
    account = dict(account)
    sub = conn.execute(
        "SELECT * FROM subscriptions WHERE account_id=? ORDER BY created_at DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    name = account["normalized_address"]
    price = pricing_mod.compute_monthly(conn, name)
    terms = [
        {
            **t,
            "total_minor": pricing_mod.term_total(
                price.monthly_minor, t["months"], t["discount_bps"]
            ),
        }
        for t in pricing_mod.list_terms(conn)
    ]
    info = {
        "name": name,
        "address": f"{name}@{DOMAIN}",
        "monthly_minor": price.monthly_minor,
        # 锁价字段（§F U-13）随 SALES-06 落库；在那之前如实标示按
        # 现行价表报价，不冒充已锁价。
        "price_lock_status": "not_locked_yet",
        "terms": terms,
        "currency": pricing_mod.CURRENCY,
        "subscription_status": dict(sub)["status"] if sub else None,
        "service_expires_at": dict(sub)["expires_at"] if sub else None,
        "service_expires_jst": (
            parse_iso(dict(sub)["expires_at"]).astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
            if sub
            else None
        ),
        "in_grace": bool(
            sub and parse_iso(dict(sub)["expires_at"]) <= now
            and now < parse_iso(dict(sub)["expires_at"]) + timedelta(days=7)
        ),
    }
    return info


def create_renewal_order(
    conn: sqlite3.Connection,
    session: dict,
    *,
    term_code: str,
    idempotency_key: str,
    now: datetime,
) -> dict:
    """续租建单（order_type=RENEWAL）：价格快照与支付链与购买共用；
    付款后的权益延期执行归 SALES-06（开通绑定校验对非 PURCHASE
    订单走人工核实，不会误建新户）。"""
    info = renewal_info(conn, session, now)
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (session["renewal_account_id"],)
    ).fetchone()
    account = dict(account)
    try:
        quote = pricing_mod.quote(conn, info["name"], term_code, now)
    except (pricing_mod.NotQuotable, pricing_mod.BelowMinimumTerm, ValueError):
        raise StorefrontError(ERR_TERM)
    order_no = orders_mod.create_order(
        conn,
        customer_id=account["customer_id"],
        normalized_address=info["name"],
        plan_code=quote.plan_code,
        plan_version=quote.plan_version,
        duration_months=quote.term_months,
        amount_minor=quote.quoted_amount_minor,
        currency=quote.currency,
        quota_bytes=quote.quota_bytes,
        idempotency_key=idempotency_key,
        now=now,
        order_type="RENEWAL",
        checkout_session_id=session["_id"],
        recovery_identity_id=account["recovery_identity_id"],
        terms_version=TERMS_VERSION,
        privacy_version=PRIVACY_VERSION,
        payment_deadline=now + timedelta(seconds=claims_mod.CHECKOUT_TTL_SECONDS),
    )
    conn.execute(
        "UPDATE orders SET account_id=? WHERE order_no=?",
        (account["id"], order_no),
    )
    return order_view(conn, order_no, now)


# ----------------------------------------------------------------- 找回密码


def request_password_reset(
    conn: sqlite3.Connection, raw_address: str, client_ip: str, now: datetime
) -> str:
    """找回密码请求（§G）：统一受理；超限回 'rate_limited'。

    令牌只发给「账户存在且有已验证恢复邮箱」的情况；三种场景对
    外同一文案（页面统一返回语）。
    """
    name = _local_part(raw_address) or ""
    found = _account_and_identity(conn, raw_address)
    email_subject = found[1]["email"] if found else "-"
    checks = (
        ("reset_addr", name, access_mod.RESET_LIMITS_ADDR),
        ("reset_email", email_subject, access_mod.RESET_LIMITS_EMAIL),
        ("reset_ip", client_ip, access_mod.RESET_LIMITS_IP),
    )
    for bucket, subject, limits in checks:
        if not access_mod.within_limits(conn, bucket, subject, limits, now):
            return "rate_limited"
    if found is not None:
        account, identity = found
        last = access_mod.last_event_at(conn, "reset_addr", name)
        if last is None or (now - last).total_seconds() >= access_mod.RESEND_COOLDOWN_SECONDS:
            access_mod.issue_token(
                conn,
                account_id=account["id"],
                recovery_identity_id=identity["id"],
                ownership_epoch=int(account["ownership_epoch"]),
                purpose=access_mod.PURPOSE_PASSWORD_RESET,
                recipient_email=identity["email"],
                address=f"{name}@{DOMAIN}",
                now=now,
            )
    for bucket, subject, _limits in checks:
        access_mod.record_event(conn, bucket, subject, now)
    return "accepted"


def reset_token_view(conn: sqlite3.Connection, token: str, now: datetime) -> dict:
    row = access_mod.find_token(conn, token, access_mod.PURPOSE_PASSWORD_RESET)
    state = access_mod.token_state(row, now)
    return {
        "state": state.lower(),
        "address": (
            f"{conn.execute('SELECT normalized_address FROM mail_accounts WHERE id=?', (row['account_id'],)).fetchone()['normalized_address']}@{DOMAIN}"
            if row is not None and state == access_mod.STATE_VALID
            else None
        ),
    }


def confirm_password_reset(
    conn: sqlite3.Connection,
    token: str,
    password: str,
    password_confirm: str,
    changer,
    now: datetime,
) -> dict:
    """确认重置：验令牌/归属/epoch → 改密（受控管理 API）→ 消费令牌。

    changer(principal_id, phc_hash) 由 HTTP 层注入（生产/测试均为
    StalwartClient.set_password_hash）。会话与令牌撤销的完整实证
    归 SALES-05；本批保证改密本身与令牌一次性。
    """
    row = access_mod.find_token(conn, token, access_mod.PURPOSE_PASSWORD_RESET)
    state = access_mod.token_state(row, now)
    if row is None or state != access_mod.STATE_VALID:
        raise StorefrontError(ERR_STATE)
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE id=?", (row["account_id"],)
    ).fetchone()
    if account is None or int(account["ownership_epoch"]) != int(row["ownership_epoch"]):
        raise StorefrontError(ERR_STATE)
    account = dict(account)
    if password != password_confirm:
        access_mod.register_failed_attempt(conn, row["id"], now)
        raise StorefrontError(ERR_PASSWORD_MISMATCH)
    try:
        credentials_mod.validate_password(password)
    except credentials_mod.PasswordPolicyError:
        access_mod.register_failed_attempt(conn, row["id"], now)
        raise StorefrontError(ERR_PASSWORD_POLICY)
    phc = credentials_mod.hash_password(password)
    changer(account["stalwart_principal_id"], phc)
    access_mod.consume_token(conn, row["id"], now)
    with immediate(conn):
        conn.execute(
            "INSERT INTO audit_events (id, actor, event_type, subject_ref, "
            "detail_json, created_at) VALUES (?, 'storefront', "
            "'PASSWORD_RESET_COMPLETED', ?, ?, ?)",
            (
                uuid.uuid4().hex,
                account["id"],
                json.dumps({"address": account["normalized_address"]}),
                utc_iso(now),
            ),
        )
    return {"address": f"{account['normalized_address']}@{DOMAIN}"}


def session_view(conn: sqlite3.Connection, session: dict) -> dict:
    view: dict = {"authenticated_checkout": bool(session.get("customer_id"))}
    identity_id = session.get("recovery_identity_id")
    if identity_id:
        identity = verification_mod.get_identity(conn, identity_id)
        if identity is not None:
            view["recovery_identity_id"] = identity_id
            view["recovery_email"] = identity["email"]
            view["recovery_verified"] = verification_mod.is_verified(identity)
    if session.get("preclaim"):
        view["preclaim"] = session["preclaim"]
    return view


def idempotency_fingerprint(session_id: str, *parts: str) -> str:
    return hashlib.sha256(":".join([session_id, *parts]).encode()).hexdigest()
