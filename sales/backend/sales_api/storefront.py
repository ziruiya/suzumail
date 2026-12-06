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
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import account_access as access_mod
from . import availability as availability_mod
from . import capacity as capacity_mod
from . import claims as claims_mod
from . import credentials as credentials_mod
from . import inventory as inventory_mod
from . import lifecycle, remote_ops
from . import orders as orders_mod
from . import payments as payments_mod
from . import pricing as pricing_mod
from . import risk as risk_mod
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
ERR_RATE_LIMITED = "RATE_LIMITED"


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


SESSION_TTL_SECONDS = 7 * 24 * 3600  # 与 Cookie max_age 一致（M-08）


def get_session(
    conn: sqlite3.Connection, session_id: str | None, now: datetime | None = None
) -> dict | None:
    if not session_id:
        return None
    row = conn.execute(
        "SELECT * FROM web_sessions WHERE id=?", (session_id,)
    ).fetchone()
    if row is None:
        return None
    if now is not None:
        # 服务端实际执行会话有效期（M-08）：过期会话视同不存在并清理
        updated = parse_iso(row["updated_at"])
        if (now - updated).total_seconds() > SESSION_TTL_SECONDS:
            with immediate(conn):
                conn.execute(
                    "DELETE FROM web_sessions WHERE id=?", (session_id,)
                )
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
    # 本人预锁仅在可用性引擎内豁免其自身占用来源，其余硬门（保留名、
    # 精品政策、权威库存占用、新鲜度）照常判定（M-05-R1-R1）
    status = availability_mod.check_availability(
        conn, name, now, ignore_session_claim=own_session_id
    )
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
    # 释放旧锁＋建新锁＋保存会话在同一事务内原子编排（M-05）：同会话
    # 并发请求不得产生多个有效预锁或互相覆盖会话记录。事务内先重读
    # 库内最新会话再决策，不用事务外传入的旧快照（M-05-R1）。
    with immediate(conn):
        fresh = get_session(conn, session["_id"], now)
        if fresh is not None:
            for key in list(session.keys()):
                if key != "_id":
                    session.pop(key, None)
            session.update(
                {k: v for k, v in fresh.items() if k != "_id"}
            )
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
            conn, name, now, phase="PRE_CHECKOUT",
            checkout_session_id=session["_id"],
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
    with immediate(conn):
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
    if verification_mod.is_verified(identity):
        session["customer_verified"] = True
    save_session(conn, session, now)
    if verification_mod.is_verified(identity):
        return {"identity_id": identity["id"], "verified": True}
    try:
        verification_mod.start_verification(conn, identity["id"], now)
    except verification_mod.CooldownError:
        raise StorefrontError(ERR_STATE)
    return {"identity_id": identity["id"], "verified": False}


_RECOVERY_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_recovery_email(email: str, purchased_address: str | None = None) -> str:
    """恢复邮箱格式校验（2026-12-06 改令后的购买时唯一校验）：
    格式合法、不得是 @nopei.com 域地址、不得等于正在购买的地址。
    返回规范化邮箱；不合法抛 ERR_RECOVERY_UNVERIFIED（沿用既有
    错误码，前端文案已对应「请填写有效的恢复邮箱」）。"""
    email_norm = (email or "").strip().lower()
    if (
        not email_norm
        or not _RECOVERY_EMAIL_RE.match(email_norm)
        or email_norm.endswith(f"@{DOMAIN}")
        or (purchased_address is not None and email_norm == purchased_address.lower())
    ):
        raise StorefrontError(ERR_RECOVERY_UNVERIFIED)
    return email_norm


def register_recovery_email(
    conn: sqlite3.Connection, session: dict, email: str, now: datetime
) -> dict:
    """购买页恢复邮箱登记（2026-12-06 主人改令）：只登记不验证、
    不签发令牌。验证后移到开通完成时签发（provisioning 收尾），
    用户在邮箱界面顶部横幅或验证邮件链接完成确认。"""
    email_norm = validate_recovery_email(email)
    customer_id = session.get("customer_id")
    if not customer_id:
        customer_id = verification_mod.create_customer(conn, now)
        session["customer_id"] = customer_id
    identity = verification_mod.get_or_create_identity(conn, customer_id, email_norm, now)
    session["recovery_identity_id"] = identity["id"]
    if verification_mod.is_verified(identity):
        session["customer_verified"] = True
    else:
        session.pop("customer_verified", None)
    save_session(conn, session, now)
    return {
        "identity_id": identity["id"],
        "verified": verification_mod.is_verified(identity),
    }


def resend_recovery_confirmation(
    conn: sqlite3.Connection,
    marker_id: str,
    now: datetime,
    *,
    account_email: str | None = None,
) -> dict:
    """横幅「重新发送」：按标记句柄（非凭据）定位身份，重签令牌——
    新令牌只发恢复邮箱，新标记信（新句柄）发新邮箱。已确认则直接
    回 confirmed。冷却中抛 ERR_STATE（横幅按「稍后再试」提示）。

    A03（GPT 全审 M6-4）：横幅声称的发现账户 account_email 给定
    时，先以服务端 outbox 登记（预定投递对象）核验句柄归属（verification.
    marker_belongs_to_account），不符按句柄无效同口径拒绝——
    伪造标记信（同 From/同主题/抄来的句柄）在错误账户里触发
    不了重发。"""
    if account_email and not verification_mod.marker_belongs_to_account(
        conn, marker_id, account_email
    ):
        raise StorefrontError(ERR_STATE)
    identity = verification_mod.identity_for_marker(conn, marker_id)
    if identity is None:
        raise StorefrontError(ERR_STATE)
    if verification_mod.is_verified(identity):
        return {"state": "confirmed", "email": identity["email"]}
    inbox = _inbox_address_for_identity(conn, identity["id"])
    try:
        verification_mod.start_verification(
            conn, identity["id"], now, also_deliver_to=inbox
        )
    except verification_mod.CooldownError:
        raise StorefrontError(ERR_STATE)
    # GPT 全审 M6-5：把权威后继句柄随应答回给横幅（句柄是非凭据
    # 标记、与标记信同级，本端点本就以旧句柄持有为据），横幅据此
    # 精确接续，不再从邮箱里猜「任意不同句柄」。
    return {
        "state": "pending",
        "email": identity["email"],
        "marker_id": verification_mod.latest_marker_id(conn, identity["id"]),
    }


def _inbox_address_for_identity(
    conn: sqlite3.Connection, identity_id: str
) -> str | None:
    """该恢复身份名下最近一笔已开通订单的邮箱地址（横幅标记信的
    投递目标）；无已开通账户返回 None（只发恢复邮箱一份）。"""
    row = conn.execute(
        """
        SELECT normalized_address FROM mail_accounts
        WHERE recovery_identity_id=? AND status <> 'DELETED'
        ORDER BY created_at DESC LIMIT 1
        """,
        (identity_id,),
    ).fetchone()
    if row is None:
        return None
    return f"{row['normalized_address']}@{DOMAIN}"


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
        # 已验证身份才构成订单授权的客户绑定（M-01-R1）
        session["customer_verified"] = True
    save_session(conn, session, now)
    return {"identity_id": identity_id, "verified": True}


# --------------------------------------------------------------------- 建单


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
    client_ip: str | None = None,
) -> dict:
    """购买建单全链：幂等核验、可用性、报价、建单、锁名转正、容量
    预留、凭据预置、会话更新全部在同一个 immediate() 事务内原子
    提交（SALES-04 返工 M-03，取代旧补偿回滚）；任一步失败整体回滚，
    不存在可支付的半成品订单。幂等重提须核验归属与请求一致性
    （M-01）：同键跨客户/跨业务/不同标的直接拒绝，不返回他人订单。
    """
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
    if identity is None:
        raise StorefrontError(ERR_RECOVERY_UNVERIFIED)
    # 2026-12-06 主人改令：付款前不再要求恢复邮箱已验证；只要求
    # 已登记、格式合法、且不是正在购买的地址本身。验证在开通后
    # 经邮箱横幅/验证邮件完成，未确认前不得用于找回密码。
    validate_recovery_email(identity["email"], f"{name}@{DOMAIN}")
    if session.get("recovery_identity_id") != recovery_identity_id:
        raise StorefrontError(ERR_SESSION)
    customer_id = identity["customer_id"]
    phc = credentials_mod.hash_password(password)

    with immediate(conn):
        try:
            quote = pricing_mod.quote(conn, name, term_code, now)
        except pricing_mod.BelowMinimumTerm:
            raise StorefrontError(ERR_TERM)
        except (pricing_mod.NotQuotable, ValueError):
            raise StorefrontError(ERR_OCCUPIED)
        prior = conn.execute(
            "SELECT * FROM orders WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if prior is not None:
            prior = dict(prior)
            if (
                prior["customer_id"] != customer_id
                or prior["order_type"] != "PURCHASE"
                or prior["normalized_address"] != name
                or int(prior["duration_months"]) != int(quote.term_months)
            ):
                raise StorefrontError(ERR_STATE)
            # 幂等重提：归属与请求一致，返回原单（须在可用性检查
            # 之前——首单的锁会让重提误判已被占用）
            return order_view(conn, prior["order_no"], now, session=session)
        # 硬顶复核（SALES-07 R2 / M-03）：与建单同一写事务内复核
        # 限购硬顶——并发建单被写锁串行化，后到者读到先到者已落
        # 账的计数与订单，事务外 admit 先行门的快照不再是唯一防
        # 线。幂等重提已在上方返回，不经此处、不重复接受判定；
        # 被拒即整事务回滚，不留半成品订单也不落限购计数。
        caps = risk_mod.enforce_purchase_caps(
            conn, ip=client_ip,
            recovery_identity_id=recovery_identity_id,
            session_id=session["_id"], address=name, now=now)
        if not caps.allowed:
            raise StorefrontError(ERR_RATE_LIMITED)
        status = availability_mod.check_availability(
            conn, name, now, ignore_session_claim=session["_id"]
        )
        held = session.get("preclaim")
        claim = claims_mod.get_claim(conn, name)
        own_preclaim = bool(
            held and held["name"] == name
            and claim is not None
            and claim.get("checkout_session_id") == session["_id"]
            and claim.get("claim_type") == "CHECKOUT"
            and claim.get("claim_phase") == "PRE_CHECKOUT"
            and claim["claim_status"] == "ACTIVE"
            and claim["expires_at"] is not None
            and parse_iso(claim["expires_at"]) > now
        )
        if status == availability_mod.UNKNOWN_STALE:
            raise StorefrontError(ERR_STALE)
        if status == availability_mod.OCCUPIED:
            # 引擎已豁免本人预锁自身占用：此处的 OCCUPIED 必来自其他
            # 硬门（保留名/精品政策/他人占用），转正不得绕过（M-05-R1-R1）
            raise StorefrontError(ERR_OCCUPIED)

        order_no = orders_mod.create_order(
            conn,
            customer_id=customer_id,
            normalized_address=name,
            plan_code=quote.plan_code,
            plan_version=quote.plan_version,
            duration_months=quote.term_months,
            quote_id=quote.quote_id,
            term_code=quote.term_code,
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
            # R4 / M-08-R1: payment deadline inherits the quote's
            # validity (see the renewal site for the same rule).
            payment_deadline=min(
                now + timedelta(seconds=claims_mod.CHECKOUT_TTL_SECONDS),
                parse_iso(quote.quote_expires_at),
            ),
            client_ip=client_ip,
        )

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
        # 风控限购落账（SALES-07-A）：真实建单路径同事务计数，幂等
        # 重提走上方 prior 返回、不经此处，不重复耗额度（§H）。
        risk_mod.record_outcome(
            conn, "purchase_created", ip=client_ip, now=now)
        session["customer_id"] = customer_id
        # customer_verified 只反映恢复身份的真实验证状态（续租授权
        # 分支以此为准）；未验证购买不得把会话标成已验证。
        if verification_mod.is_verified(identity):
            session["customer_verified"] = True
        else:
            session.pop("customer_verified", None)
        session.pop("preclaim", None)
        save_session(conn, session, now)
    return order_view(conn, order_no, now, session=session)


# ----------------------------------------------------------------- 订单视图


def _display_state(order: dict, attempt_unresolved: bool = False) -> str:
    """四组状态 → 页面状态（SALES-04 返工 M-07：按 SALES-03 实际枚举
    建矩阵，如实折叠不掩盖）。

    枚举正本：orders.refund_status ∈ NONE/PENDING/REFUNDED/FAILED；
    payment_status ∈ UNPAID/PAID/PARTIALLY_REFUNDED/REFUNDED/
    REFUND_PENDING；fulfillment_status ∈ NOT_STARTED/PROVISIONING/
    COMPLETED/PROVISION_FAILED/MANUAL_REVIEW；attempt_status 含
    UNKNOWN（资金结果未确认）。
    """
    if order["refund_status"] == "PENDING" or order["payment_status"] == "REFUND_PENDING":
        return "refund_pending"
    if order["refund_status"] == "FAILED":
        return "refund_failed"
    if order["payment_status"] == "PARTIALLY_REFUNDED":
        return "partially_refunded"
    if (
        order["refund_status"] == "REFUNDED"
        or order["payment_status"] == "REFUNDED"
        or order["order_status"] == "REFUNDED"
    ):
        return "refunded"
    if order["order_status"] == "LATE_PAYMENT_REVIEW":
        return "late_payment_review"
    if order["order_status"] == "COMPLETED" or order["fulfillment_status"] == "COMPLETED":
        return "active"
    if order["fulfillment_status"] in ("PROVISION_FAILED", "MANUAL_REVIEW") or (
        order["order_status"] in ("PROVISION_FAILED", "MANUAL_REVIEW")
    ):
        return "provision_failed"
    if order["payment_status"] == "PAID":
        # 续租已付款但权益延期尚未执行（归 SALES-06）：不得显示为
        # 正在开通邮箱（M-07）
        if order["order_type"] == "RENEWAL" and order["fulfillment_status"] == "NOT_STARTED":
            return "renewal_pending"
        return "provisioning"
    if attempt_unresolved or order["payment_status"] == "UNKNOWN":
        # 资金结果未确认（任一尝试 UNKNOWN/SUBMITTING 或订单级
        # UNKNOWN，M-07-R1）：冻结文案，禁止诱导重复支付
        return "confirming"
    if order["order_status"] in ("PAYMENT_EXPIRED",):
        return "expired"
    if order["order_status"] == "CANCELLED":
        return "cancelled"
    return "unpaid"


def _session_owns_order(
    session: dict | None, order: dict, now: datetime | None = None
) -> bool:
    """订单访问授权（M-01／M-01-R1）：会话须以建单会话、已验证客户
    或有效期内续租授权绑定之一命中订单归属；session=None 是内部
    调用（不受限）。仅登记过未验证恢复身份的 customer_id 不构成
    授权——customer 分支要求会话带 customer_verified 标记。"""
    if session is None:
        return True
    if (
        order.get("checkout_session_id")
        and order["checkout_session_id"] == session.get("_id")
    ):
        return True
    if (
        session.get("customer_verified")
        and session.get("customer_id")
        and order.get("customer_id") == session["customer_id"]
    ):
        return True
    if (
        session.get("renewal_account_id")
        and order.get("account_id")
        and order["account_id"] == session["renewal_account_id"]
    ):
        # 续租授权分支执行 30 分钟有效期（M-01-R1）：过期即不授权
        grant = session.get("renewal_grant_expires_at")
        if grant and now is not None and parse_iso(grant) > now:
            return True
        if grant and now is None:
            return True
    return False


def order_view(
    conn: sqlite3.Connection,
    order_no: str,
    now: datetime,
    session: dict | None = None,
) -> dict:
    order = orders_mod.get_order(conn, order_no)
    if order is None or not _session_owns_order(session, order, now):
        # 未归属一律按不存在处理，不泄露订单存在性（M-01）
        raise StorefrontError(ERR_NOT_FOUND)
    attempts = payments_mod.list_attempts(conn, order_no)
    attempt_unresolved = any(
        a["attempt_status"] in ("UNKNOWN", "SUBMITTING") for a in attempts
    )
    view = {
        "order_no": order["order_no"],
        "order_type": order["order_type"],
        "name": order["normalized_address"],
        "address": f"{order['normalized_address']}@{DOMAIN}",
        "amount_minor": int(order["amount_minor"]),
        "currency": order["currency"],
        "duration_months": int(order["duration_months"]),
        "state": _display_state(order, attempt_unresolved),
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
    session: dict,
    order_no: str,
    payment_type: str,
    client_ip: str,
    client: payments_mod.CilipayClient,
    now: datetime,
) -> dict:
    """建/复用支付尝试并向网关下单（尝试与下单语义全走 SALES-03）。

    先核订单归属（M-01），再核建单完整性（M-03）：未完成建单硬门
    （容量预留/凭据预置/锁名绑定缺一）的订单不得向网关发起支付。
    """
    order = orders_mod.get_order(conn, order_no)
    if order is None or not _session_owns_order(session, order, now):
        raise StorefrontError(ERR_NOT_FOUND)
    if order["order_type"] == "RENEWAL":
        binding_error = remote_ops.renewal_binding_error(conn, order)
        if binding_error == "ACCOUNT_BINDING_MISMATCH":
            raise StorefrontError(ERR_NOT_FOUND)
        deadline = order.get("payment_deadline")
        if binding_error or (deadline and parse_iso(deadline) <= now):
            raise StorefrontError(ERR_STATE)
    if order["order_type"] == "PURCHASE":
        # 核真实行状态与完整归属绑定（M-03-R1／M-03-R1-R1）：预留行须
        # 真实存在、RESERVED，且 order_id/地址/配额与本单逐项一致；
        # 凭据预置须仍 STORED；锁名须为正式 CHECKOUT 支付锁
        # （type=CHECKOUT、phase=CHECKOUT）、ACTIVE、绑定本单且在
        # 有效期内——不得以其他订单的有效预留满足本单付款硬门
        reservation = None
        if order.get("capacity_reservation_id"):
            reservation = conn.execute(
                "SELECT status, order_id, normalized_address, quota_bytes "
                "FROM capacity_reservations WHERE id=?",
                (order["capacity_reservation_id"],),
            ).fetchone()
        preset = conn.execute(
            "SELECT state FROM credential_presets WHERE order_id=?",
            (order_no,),
        ).fetchone()
        claim = claims_mod.get_claim(conn, order["normalized_address"])
        complete = bool(
            reservation is not None
            and reservation["status"] == "RESERVED"
            and reservation["order_id"] == order_no
            and reservation["normalized_address"]
            == order["normalized_address"]
            and int(reservation["quota_bytes"]) == int(order["quota_bytes"])
            and preset is not None
            and preset["state"] == "STORED"
            and claim is not None
            and claim.get("order_id") == order_no
            and claim.get("claim_type") == "CHECKOUT"
            and claim.get("claim_phase") == "CHECKOUT"
            and claim["claim_status"] == "ACTIVE"
            and (
                claim["expires_at"] is None
                or parse_iso(claim["expires_at"]) > now
            )
        )
        if not complete:
            raise StorefrontError(ERR_STATE)
    # 原子硬顶复核（R3 / M-03-R1）：路由层 admit 是事务外先行门，
    # 并发重发可同时读到未耗尽的快照各自通过；占用（建尝试）前
    # 必须在同一 immediate 事务内复核硬顶并落账，写锁串行化后
    # 到者读到已提交的尝试行，硬顶不可穿透。payments 层
    # create_attempt 保持纯记账语义（内部调用方/对账补建不经
    # 此门），硬顶只在面向用户的重发路由占用点执法。
    try:
        with immediate(conn):
            caps = risk_mod.enforce_payment_attempt_caps(
                conn, order_no, now)
            if not caps.allowed:
                raise StorefrontError(ERR_RATE_LIMITED)
            attempt = payments_mod.create_attempt(
                conn, order_no, payment_type, client_ip, now)
        attempt = payments_mod.submit_attempt(
            conn, client, attempt["id"], now)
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


def _email_bucket_subject(found, name: str) -> str:
    """恢复邮箱限流主体：账户存在时用其恢复邮箱；不存在时用地址的
    确定性伪主体——使单地址探测下「存在/不存在」的限流行为不可区分
    （SALES-04 返工 M-06，不再用全站共享的 \"-\" 桶）。"""
    if found is not None:
        return found[1]["email"]
    digest = hashlib.sha256(f"reset:{name}".encode("utf-8")).hexdigest()
    return f"addr:{digest}"


def _account_and_identity_any(
    conn: sqlite3.Connection, raw_address: str
) -> tuple[dict, dict] | None:
    """同 _account_and_identity 但不要求恢复身份已验证。

    仅供内部记账/审计区分账户与身份的绑定关系；绝不用于公开
    接口的响应差异（R5/M-02：公开找回响应不得按账户存在性或
    验证状态区分）。"""
    name = _local_part(raw_address)
    if name is None:
        return None
    account = access_mod.account_for_address(conn, name)
    if account is None or not account.get("recovery_identity_id"):
        return None
    identity = verification_mod.get_identity(conn, account["recovery_identity_id"])
    if identity is None:
        return None
    return account, identity


def _access_request(
    conn: sqlite3.Connection,
    *,
    prefix: str,
    purpose: str,
    raw_address: str,
    client_ip: str,
    now: datetime,
) -> str:
    """找回/续租统一受理编排（M-06／M-06-R1）：单一事务内完成限流
    核查、记账与令牌签发。

    - 公开额度（地址桶、IP 桶）决定对外结果：超限回 'rate_limited'。
    - 隐藏恢复邮箱额度与重发冷却只决定内部是否真发，绝不改变对外
      受理结果——跨地址请求无法从 429 差异推断账户/邮箱关联。
    - 账户不存在、恢复邮箱未确认等情形一律不改变对外受理结果
      （R5/M-02 防枚举：公开接口不得区分账户存在性与验证状态；
      未确认时内部不真发由 _account_and_identity 的已验证要求
      保证，「先完成确认」的提示只出现在通用页面文案与已登录
      邮箱横幅里，不经本接口按账户状态下发）。
    """
    name = _local_part(raw_address) or ""
    found = _account_and_identity(conn, raw_address)
    public_checks = [
        (f"{prefix}_addr", name, access_mod.RESET_LIMITS_ADDR),
        (f"{prefix}_ip", client_ip, access_mod.RESET_LIMITS_IP),
    ]
    email_subject = _email_bucket_subject(found, name)
    with immediate(conn):
        for bucket, subject, limits in public_checks:
            if not access_mod.within_limits(conn, bucket, subject, limits, now):
                return "rate_limited"
        may_issue = access_mod.within_limits(
            conn, f"{prefix}_email", email_subject,
            access_mod.RESET_LIMITS_EMAIL, now,
        )
        if may_issue:
            last = access_mod.last_event_at(conn, f"{prefix}_addr", name)
            if (
                last is not None
                and (now - last).total_seconds()
                < access_mod.RESEND_COOLDOWN_SECONDS
            ):
                may_issue = False
        for bucket, subject, _limits in public_checks:
            access_mod.record_event(conn, bucket, subject, now)
        if found is not None and may_issue:
            account, identity = found
            access_mod.issue_token(
                conn,
                account_id=account["id"],
                recovery_identity_id=identity["id"],
                ownership_epoch=int(account["ownership_epoch"]),
                purpose=purpose,
                recipient_email=identity["email"],
                address=f"{name}@{DOMAIN}",
                now=now,
            )
            access_mod.record_event(
                conn, f"{prefix}_email", email_subject, now
            )
    return "accepted"


def request_renewal_access(
    conn: sqlite3.Connection, raw_address: str, client_ip: str, now: datetime
) -> str:
    """续租身份确认请求：统一受理（不披露账户是否存在）；公开额度
    超限回 'rate_limited'，其余一律 'accepted'。"""
    return _access_request(
        conn,
        prefix="renewal",
        purpose=access_mod.PURPOSE_RENEWAL_ACCESS,
        raw_address=raw_address,
        client_ip=client_ip,
        now=now,
    )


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
    if account["recovery_identity_id"] != row["recovery_identity_id"]:
        # 令牌绑定的恢复身份已不是账户当前恢复身份（M-02）
        raise StorefrontError(ERR_STATE)
    # 原子领取一次性执行权：领取事务内重新核验令牌状态与账户当前
    # 绑定（epoch/恢复身份/凭据代次），失败者不得建立续租授权（M-02-R1）
    if not access_mod.claim_for_execution(conn, row["id"], now):
        raise StorefrontError(ERR_STATE)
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
    sub = lifecycle._latest_subscription(conn, account_id)
    name = account["normalized_address"]
    lock = lifecycle.get_price_lock(conn, account_id)
    locked = lifecycle.lock_applies(conn, account_id, sub, now)
    if locked:
        monthly = lock["locked_monthly_minor"]
        minimum_term = pricing_mod.locked_minimum_term(conn, name)
        version = lock["original_pricing_version"]
    else:
        # R4 / M-06-R1: the sitting tenant's renewal display must not
        # consult the public sales-visibility policy either.
        price = pricing_mod.compute_monthly(conn, name, tenant_renewal=True)
        monthly = price.monthly_minor
        minimum_term = price.minimum_term_months
        version = pricing_mod.CURRENT_PRICING_VERSION
    if locked:
        lock_status = "locked"
    elif lock and lock["price_lock_status"] == "ACTIVE" and now >= parse_iso(lock["price_lock_expires_at"]):
        lock_status = "expired"
    elif lock and lock["price_lock_status"] == "PENDING_VERIFICATION":
        lock_status = "pending_verification"
    elif lock:
        lock_status = "broken"
    else:
        lock_status = "none"
    terms = [
        {
            "term_code": code,
            "months": months,
            "discount_bps": discount,
            "total_minor": pricing_mod.term_total(monthly, months, discount),
        }
        for code, (months, discount) in pricing_mod.term_discount_map(conn, version).items()
    ]
    phase = lifecycle.phase_of(sub, now) if sub else None
    deletion_case = conn.execute(
        "SELECT execution_state FROM deletion_cases WHERE account_id=? "
        "AND execution_state IN ('EXECUTING', 'UNKNOWN', 'MANUAL') "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    info = {
        "name": name,
        "address": f"{name}@{DOMAIN}",
        "monthly_minor": monthly,
        "minimum_term_months": minimum_term,
        "price_lock_status": lock_status,
        "terms": terms,
        "currency": pricing_mod.CURRENCY,
        "subscription_status": sub["status"] if sub else None,
        "lifecycle_status": sub["lifecycle_status"] if sub else None,
        "service_anchor_at": (sub["anchor_jst"] or sub["starts_at"]) if sub else None,
        "service_expires_at": sub["expires_at"] if sub else None,
        "service_expires_jst": (
            parse_iso(sub["expires_at"]).astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
            if sub else None
        ),
        "in_grace": phase == "GRACE",
        "in_retention": phase == "RETENTION",
        "deletion_pending": phase == "DELETION_PENDING",
        # R5 / SALES06 UI: a deletion case in EXECUTING / UNKNOWN /
        # MANUAL is an unresolved irreversible operation — the renew
        # page must say renewal is unavailable right now and disable
        # the payment entry (the payment-side binding gate in
        # payments/start_payment_attempt already refuses as well).
        "deletion_blocked": deletion_case is not None,
        "deletion_execution_state": (
            deletion_case["execution_state"] if deletion_case else None
        ),
        # R5 / SALES06 UI: for a SUSPENDED account the renewal term
        # starts at payment confirmation (non-continuity apply), so
        # the page shows the expected restore start — "now, if you
        # pay now" — as an explicit timestamp.
        "restore_starts_jst": (
            now.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
            if sub and sub["lifecycle_status"] == "SUSPENDED" else None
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
    """契约 §F / SALES-06：生成续租报价并绑定原账户。"""
    with immediate(conn):
        account_id = session.get("renewal_account_id")
        grant = session.get("renewal_grant_expires_at")
        if not account_id or not grant or parse_iso(grant) <= now:
            raise StorefrontError(ERR_SESSION)
        account = conn.execute("SELECT * FROM mail_accounts WHERE id=?", (account_id,)).fetchone()
        if account is None:
            raise StorefrontError(ERR_NOT_FOUND)
        sub = lifecycle._latest_subscription(conn, account_id)
        if account["status"] == "DELETED" or (sub and sub["lifecycle_status"] == "DELETED"):
            raise StorefrontError(ERR_STATE)
        name = account["normalized_address"]
        try:
            if lifecycle.lock_applies(conn, account_id, sub, now):
                lock = lifecycle.get_price_lock(conn, account_id)
                # SALES-06 R3 / M-08-R1: the locked quote's validity must
                # not cross the lock expiry or the continuity (grace)
                # boundary, whichever comes first.
                valid_until = min(
                    parse_iso(lock["price_lock_expires_at"]),
                    parse_iso(sub["expires_at"]) + timedelta(days=lifecycle.GRACE_DAYS),
                )
                quote = pricing_mod.quote_locked(
                    conn, name, term_code, now,
                    locked_monthly_minor=lock["locked_monthly_minor"],
                    locked_base_monthly_minor=lock["locked_base_monthly_minor"],
                    locked_multiplier_bps=lock["locked_feature_multiplier_bps"],
                    lock_pricing_version=lock["original_pricing_version"],
                    valid_until=valid_until,
                )
            else:
                # R4 / M-06-R1: non-locked renewals are tenant renewals,
                # not public sales — the public inventory-visibility
                # policy must not block them (pricing.tenant_renewal).
                quote = pricing_mod.quote(conn, name, term_code, now, tenant_renewal=True)
        except (pricing_mod.NotQuotable, pricing_mod.BelowMinimumTerm, ValueError):
            raise StorefrontError(ERR_TERM)
        prior = conn.execute(
            "SELECT * FROM orders WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if prior is not None:
            prior = dict(prior)
            if (
                prior["order_type"] != "RENEWAL"
                or prior.get("account_id") != account["id"]
                or prior["normalized_address"] != name
                or int(prior["duration_months"]) != int(quote.term_months)
            ):
                # 同键跨业务/跨账户复用：拒绝，绝不改动他人订单（M-01）
                raise StorefrontError(ERR_STATE)
            return order_view(conn, prior["order_no"], now, session=session)
        order_no = orders_mod.create_order(
            conn,
            customer_id=account["customer_id"],
            normalized_address=name,
            plan_code=quote.plan_code,
            plan_version=quote.plan_version,
            duration_months=quote.term_months,
            quote_id=quote.quote_id,
            term_code=quote.term_code,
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
            # R4 / M-08-R1: the order's payment deadline inherits the
            # quote's own validity — it may end earlier than the
            # checkout window, never later than the quote it binds.
            payment_deadline=min(
                now + timedelta(seconds=claims_mod.CHECKOUT_TTL_SECONDS),
                parse_iso(quote.quote_expires_at),
            ),
        )
        created = orders_mod.get_order(conn, order_no)
        if (
            created is None
            or created["normalized_address"] != name
            or created["order_type"] != "RENEWAL"
            or (
                created.get("account_id")
                and created["account_id"] != account["id"]
            )
        ):
            # 建单原语按同键返回了他人订单：拒绝绑定（M-01-R1）
            raise StorefrontError(ERR_STATE)
        conn.execute(
            "UPDATE orders SET account_id=? WHERE order_no=?",
            (account["id"], order_no),
        )
    return order_view(conn, order_no, now, session=session)


# ----------------------------------------------------------------- 找回密码


def request_password_reset(
    conn: sqlite3.Connection, raw_address: str, client_ip: str, now: datetime
) -> str:
    """找回密码请求（§G）：公开额度超限回 'rate_limited'，其余
    一律统一受理 'accepted'（R5/M-02 防枚举：不区分账户不存在、
    恢复邮箱未确认等情形）。

    令牌内部只发给「账户存在且恢复邮箱已确认」的情况
    （_account_and_identity 的已验证要求）：未确认前恢复邮箱不被
    用于找回密码的安全口径不变，只是不再经公开响应泄露状态；
    「先完成确认」的提示由找回页通用文案与邮箱横幅承担。
    """
    return _access_request(
        conn,
        prefix="reset",
        purpose=access_mod.PURPOSE_PASSWORD_RESET,
        raw_address=raw_address,
        client_ip=client_ip,
        now=now,
    )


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


def _write_audit(
    conn: sqlite3.Connection,
    actor: str,
    event_type: str,
    subject_ref: str,
    detail: dict,
    now: datetime,
) -> None:
    with immediate(conn):
        conn.execute(
            "INSERT INTO audit_events (id, actor, event_type, "
            "subject_ref, detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                actor,
                event_type,
                subject_ref,
                json.dumps(detail),
                utc_iso(now),
            ),
        )


def confirm_password_reset(
    conn: sqlite3.Connection,
    token: str,
    password: str,
    password_confirm: str,
    changer,
    now: datetime,
    *,
    revoker=None,
) -> dict:
    """确认重置：验令牌/归属/epoch/当前恢复身份 → 原子消费取得一次性
    执行权 → 改密（受控管理 API）→ 会话撤销步 → 安全通知。

    changer(principal_id, phc_hash) 由 HTTP 层注入（生产/测试均为
    StalwartClient.set_password_hash，指针 patch 只换主密码 secret，
    TOTP/通行密钥保全）。消费先行（M-02）：并发请求最多一个取得
    执行权；远端改密结果未知时令牌已消费、不得无保护重演，用户须
    重新申请链接。

    revoker(account, new_password)（SALES-05；R2 按 GPT 裁决
    M-01/M-05 重构）：改密落定后的会话撤销步——删除二级凭据
    （应用密码/API 密钥）并读回核验删除结果，以新密码做一次
    用户认证触发服务器侧令牌缓存重建（登录核验四分类
    SUCCESS/MFA_REQUIRED/AUTH_FAILED/SERVICE_ERROR 分开记录）；
    原生即时失效面（OAuth 访问/刷新令牌、主密码既有会话）由
    p0 活体实证背书（见 research/sales-05-live-evidence）。
    撤销责任与改密收敛、PASSWORD_CHANGED 通知同事务落盘
    （password_reset_revocations），撤销步失败不回滚已落定的
    改密（密码已变是事实）；责任行保持 PENDING/FAILED，
    run_pending_revocations 在进程重启后可重跑（不依赖明文
    密码），DONE 的唯一标准＝二级凭据删除已读回核验。案件
    回填按 token_id 精确绑定：撤销未完成停 AWAITING_REVOCATION，
    完成后才 COMPLETED。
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
    # M-04-R1-R1：案件识别独立于候选身份是否与当前身份相同——
    # 先按 token_id 查案件绑定（联系邮箱恰为当前恢复邮箱时
    # candidate==当前身份，案件仍须被识别并推进）
    case_binding = conn.execute(
        "SELECT * FROM recovery_cases WHERE token_id=? AND "
        "account_id=? AND ownership_epoch=? AND status='EXECUTED'",
        (row["id"], account["id"], int(row["ownership_epoch"])),
    ).fetchone()
    if case_binding is not None:
        case_binding = dict(case_binding)
        if case_binding["candidate_identity_id"] \
                != row["recovery_identity_id"]:
            raise StorefrontError(ERR_STATE)
    elif account["recovery_identity_id"] != row["recovery_identity_id"]:
        # 令牌绑定的恢复身份已不是账户当前恢复身份（M-02）
        raise StorefrontError(ERR_STATE)
    if password != password_confirm:
        access_mod.register_failed_attempt(conn, row["id"], now)
        raise StorefrontError(ERR_PASSWORD_MISMATCH)
    try:
        credentials_mod.validate_password(password)
    except credentials_mod.PasswordPolicyError:
        access_mod.register_failed_attempt(conn, row["id"], now)
        raise StorefrontError(ERR_PASSWORD_POLICY)
    phc = credentials_mod.hash_password(password)
    # 原子领取一次性执行权：以领取时实际时间核验（不用请求入口的
    # 固定 now，M-02-R1-R1）；领取事务内重新核验令牌状态与账户当前
    # 绑定，并原子推进凭据代次建立账户级执行保护——哈希期间或领取
    # 前签发的其他令牌在领取瞬间全部失效（M-02-R1／M-02-R1-R1）
    exec_now = max(now, datetime.now(timezone.utc))
    if not access_mod.claim_for_execution(
        conn, row["id"], exec_now, advance_generation=True
    ):
        raise StorefrontError(ERR_STATE)
    try:
        changer(account["stalwart_principal_id"], phc)
    except Exception as exc:
        # 远端结果未知：单一事务内完成执行身份核验、转 UNKNOWN 持久
        # 保护、凭据代次递增与未知审计（M-02-R1-R1-R1-R1）——不自动
        # 开放重试，仅受控人工核实解除；与普通无效链接严格区分
        # 责任（M-02-R1）；令牌已消费不重演
        access_mod.finalize_password_reset_unknown(
            conn, account["id"], row["id"], exec_now,
            error_name=type(exc).__name__,
        )
        raise StorefrontError(ERR_STATE) from exc
    # 改密成功：单一事务内完成执行身份核验、最终代次递增、解除
    # 保护与成功审计（M-02-R1-R1-R1-R1）——执行期间签发的令牌在
    # 解除保护的同一事务内同步失效；执行身份已不匹配的迟到收敛
    # 不得冒报成功
    # ---- SALES-05 R2 / M-01：改密收敛、持久化撤销责任、安全通知
    # 与邮箱控制权证明在同一事务内落盘——进程在收敛后、撤销执行
    # 前崩溃，责任与通知都已持久化可恢复，不会永久漏发/漏撤 ----
    address = f"{account['normalized_address']}@{DOMAIN}"
    obligation_id: str | None = None
    with immediate(conn):
        if not access_mod.finalize_password_reset_success(
            conn, account["id"], row["id"], exec_now
        ):
            raise StorefrontError(ERR_STATE)
        current = conn.execute(
            "SELECT credential_generation FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()
        obligation_id = access_mod.register_revocation_obligation(
            conn,
            account_id=account["id"],
            token_id=row["id"],
            ownership_epoch=int(row["ownership_epoch"]),
            credential_generation=int(current["credential_generation"]),
            now=exec_now,
        )
        # M-03-R1：案件令牌确认＝邮箱控制权证明成立——同一事务
        # 内把候选身份正式切换为账户恢复身份，并同步把案件推进
        # AWAITING_REVOCATION（M-04-R1：与撤销责任登记同事务，
        # 无崩溃断层）；普通令牌沿用当前身份
        from . import recovery as recovery_mod

        if case_binding is not None:
            effective_identity_id = case_binding[
                "candidate_identity_id"]
            conn.execute(
                "UPDATE mail_accounts SET recovery_identity_id=?, "
                "updated_at=? WHERE id=?",
                (effective_identity_id, utc_iso(exec_now),
                 account["id"]),
            )
            recovery_mod.mark_case_awaiting_revocation(
                conn,
                token_id=row["id"],
                account_id=account["id"],
                ownership_epoch=int(row["ownership_epoch"]),
                now=exec_now,
            )
        else:
            effective_identity_id = account["recovery_identity_id"]
        identity = conn.execute(
            "SELECT email, verified_at FROM recovery_identities "
            "WHERE id=?",
            (effective_identity_id,),
        ).fetchone()
        identity_verified = False
        if identity is not None:
            identity_verified = identity["verified_at"] is not None
            if not identity_verified:
                # M-03 控制权证明：重置令牌只投递到该邮箱，持有人
                # 完成本次确认即证明邮箱控制权——此时才标记已验证
                conn.execute(
                    "UPDATE recovery_identities SET verified_at=?, "
                    "updated_at=? WHERE id=?",
                    (utc_iso(exec_now), utc_iso(exec_now),
                     effective_identity_id),
                )
                identity_verified = True
        if identity is not None and identity_verified:
            conn.execute(
                "INSERT INTO notification_outbox (id, kind, recipient, "
                "payload_json, status, created_at, token_id) VALUES "
                "(?, 'PASSWORD_CHANGED', ?, ?, 'PENDING', ?, NULL)",
                (
                    uuid.uuid4().hex,
                    identity["email"],
                    json.dumps({"address": address}),
                    utc_iso(exec_now),
                ),
            )
    # ---- 撤销执行（事务外，远端调用）：结果按 M-05 分开记录 ----
    revocation = _attempt_revocation(
        conn, obligation_id, account, revoker, password, exec_now
    )
    # 案件关案已并入 _attempt_revocation 的栅栏结算事务
    # （M-04-R1）；revoker 缺失/未完成时案件停 AWAITING_REVOCATION
    return {"address": address}


def _attempt_revocation(
    conn: sqlite3.Connection,
    obligation_id: str | None,
    account: dict,
    revoker,
    new_password: str | None,
    now: datetime,
    *,
    executor: str | None = None,
) -> dict:
    """执行一次撤销尝试并结算持久化责任（M-01/M-05＋栅栏）。

    流程：以每次尝试独立的执行身份原子领取（R4：不再用进程级
    固定身份）→ 代次核验（ownership_epoch 与
    credential_generation 与登记时一致才可执行；旧代次任务
    安全处置为 SUPERSEDED——不执行删除、不冒报 DONE，关联
    案件保持 AWAITING_REVOCATION 待后续有效责任覆盖）→ 二级
    凭据键快照（首次尝试落盘，写入失败即中止）→ 执行前再次
    核验领取权仍归本执行者 → 执行 → 栅栏结算（只有当前领取
    者能落结算，迟到结果丢弃）＋案件同事务关案（DONE 时含
    被覆盖案件的随同关案）。

    revoker(account, new_password|None) 返回分开记录的三项：
    secondary_credentials_revoked、secondary_deletion_verified、
    login_check。DONE 的唯一标准＝删除已读回核验且新密码未被
    明确拒绝。revoker 未注入时责任保持 PENDING 待重跑。
    """
    if executor is None:
        # 每次执行尝试独立身份（M-01-R1-R1）：租约/接管后旧尝试
        # 与新尝试不得共用 claimed_by
        executor = f"exec-{uuid.uuid4().hex}"
    if obligation_id is None:
        return {"status": "PENDING"}
    if revoker is None:
        return {"status": "PENDING", "obligation_id": obligation_id}
    obligation = conn.execute(
        "SELECT * FROM password_reset_revocations WHERE id=?",
        (obligation_id,),
    ).fetchone()
    if obligation is None:
        return {"status": "PENDING", "obligation_id": obligation_id}
    obligation = dict(obligation)
    if not access_mod.claim_revocation_obligation(
        conn, obligation_id, executor=executor, now=now
    ):
        # 已被其他执行者领取且租约未过期——本次不重复执行
        return {"status": "IN_PROGRESS", "obligation_id": obligation_id}
    from . import recovery as recovery_mod

    def _settle(status: str, detail: dict) -> bool:
        """栅栏结算＋案件同事务推进（M-04-R1/R1-R1）：DONE 才
        关案（本案＋被本责任覆盖的 SUPERSEDED 关联案件）；
        SUPERSEDED 不关案——案件保持 AWAITING_REVOCATION，
        等后续有效责任 DONE 时随同关案。"""
        with immediate(conn):
            settled = access_mod.settle_revocation_obligation(
                conn, obligation_id, done=(status == "DONE"),
                detail=detail, now=now, executor=executor,
                status=status,
            )
            if settled and status == "DONE":
                recovery_mod.complete_case_in_txn(
                    conn,
                    token_id=obligation["token_id"],
                    account_id=obligation["account_id"],
                    ownership_epoch=int(obligation["ownership_epoch"]),
                    revocation_result={"status": status, **detail},
                    now=now,
                )
                recovery_mod.complete_covered_cases_in_txn(
                    conn,
                    account_id=obligation["account_id"],
                    covered_by_obligation_id=obligation_id,
                    now=now,
                )
            return settled

    # ---- 代次核验：旧代次任务不得作用于现状 ----
    current = conn.execute(
        "SELECT ownership_epoch, credential_generation FROM "
        "mail_accounts WHERE id=?",
        (obligation["account_id"],),
    ).fetchone()
    stale_reason = None
    if current is None:
        stale_reason = "account_missing"
    elif int(current["ownership_epoch"]) != int(
        obligation["ownership_epoch"]
    ):
        stale_reason = "ownership_epoch_changed"
    elif int(current["credential_generation"]) != int(
        obligation["credential_generation"]
    ):
        stale_reason = "credential_generation_changed"
    if stale_reason is not None:
        detail = {"superseded_reason": stale_reason}
        if not _settle("SUPERSEDED", detail):
            return {"status": "IN_PROGRESS",
                    "obligation_id": obligation_id}
        _write_audit(
            conn, "system", "PASSWORD_RESET_REVOCATION_SUPERSEDED",
            obligation["account_id"], detail, now,
        )
        return {"status": "SUPERSEDED", "obligation_id": obligation_id,
                **detail}
    # ---- 二级凭据键快照（首次尝试落盘） ----
    snapshot: list | None = None
    prev_detail: dict = {}
    if obligation.get("detail_json"):
        try:
            prev_detail = json.loads(obligation["detail_json"]) or {}
        except ValueError:
            prev_detail = {}
    if hasattr(revoker, "list_secondary_keys"):
        if "secondary_keys" in prev_detail:
            snapshot = prev_detail["secondary_keys"]
        else:
            snapshot = list(revoker.list_secondary_keys(account))
            merged = {**prev_detail, "secondary_keys": snapshot}
            with immediate(conn):
                cur = conn.execute(
                    "UPDATE password_reset_revocations SET "
                    "detail_json=? WHERE id=? AND status='RUNNING' "
                    "AND claimed_by=?",
                    (json.dumps(merged), obligation_id, executor),
                )
            if cur.rowcount != 1:
                # 快照写入失败（领取权已失）——不得继续执行
                return {"status": "IN_PROGRESS",
                        "obligation_id": obligation_id}
    # ---- 执行前栅栏复核：领取权仍归本执行者才可发远端操作 ----
    held = conn.execute(
        "SELECT status, claimed_by FROM "
        "password_reset_revocations WHERE id=?",
        (obligation_id,),
    ).fetchone()
    if held is None or held["status"] != "RUNNING" \
            or held["claimed_by"] != executor:
        return {"status": "IN_PROGRESS", "obligation_id": obligation_id}
    # ---- 执行 ----
    try:
        if getattr(revoker, "supports_key_filter", False) \
                and snapshot is not None:
            result = dict(revoker(account, new_password,
                                  only_keys=snapshot))
        else:
            result = dict(revoker(account, new_password))
    except Exception as exc:  # noqa: BLE001 — 失败必须落盘可重跑
        detail = {"error": type(exc).__name__}
        if snapshot is not None:
            # 快照必须跨失败保留：重跑只删快照内键的保证靠它
            detail = {"secondary_keys": snapshot, **detail}
        if not _settle("FAILED", detail):
            return {"status": "IN_PROGRESS",
                    "obligation_id": obligation_id}
        _write_audit(
            conn, "system", "PASSWORD_RESET_REVOCATION_FAILED",
            account["id"], detail, now,
        )
        return {"status": "FAILED", "obligation_id": obligation_id,
                **detail}
    done = bool(result.get("secondary_deletion_verified")) \
        and result.get("login_check") != "AUTH_FAILED"
    settle_detail = result
    if snapshot is not None:
        settle_detail = {**result, "secondary_keys": snapshot}
    if not _settle("DONE" if done else "FAILED", settle_detail):
        # 领取已被接管：迟到结果丢弃，不覆盖新执行者的结算
        return {"status": "IN_PROGRESS", "obligation_id": obligation_id}
    _write_audit(
        conn, "system",
        "PASSWORD_RESET_SESSIONS_REVOKED" if done
        else "PASSWORD_RESET_REVOCATION_FAILED",
        account["id"], {"revocation": result}, now,
    )
    return {
        "status": "DONE" if done else "FAILED",
        "obligation_id": obligation_id,
        **result,
    }


def run_pending_revocations(
    conn: sqlite3.Connection, revoker, now: datetime, limit: int = 100,
) -> list[dict]:
    """撤销责任重跑入口（M-01＋R4）：进程重启后发现未终结责任
    并安全继续。PENDING/FAILED 以独立执行身份领取执行；
    RUNNING 且租约未过期＝他人在途，跳过；RUNNING 且租约过期
    ＝领取者失联但远端结果未知——绝不直接接管执行，转
    UNKNOWN 保护态（结果记 UNKNOWN）待运营核实释放。重跑只
    做二级凭据删除与读回核验（login_check=NOT_RUN），不依赖
    用户明文密码。返回每次处理的结果列表。"""
    from datetime import timedelta

    stale_before = now - timedelta(
        seconds=access_mod.REVOCATION_LEASE_SECONDS)
    results: list[dict] = []
    for obligation in access_mod.pending_revocations(conn, limit):
        if obligation["status"] == "RUNNING":
            if access_mod.mark_revocation_unknown(
                conn, obligation["id"], stale_before=stale_before,
                now=now,
            ):
                _write_audit(
                    conn, "system",
                    "PASSWORD_RESET_REVOCATION_UNKNOWN",
                    obligation["account_id"],
                    {"obligation_id": obligation["id"],
                     "claimed_by": obligation.get("claimed_by")},
                    now,
                )
                results.append({
                    "status": "UNKNOWN",
                    "obligation_id": obligation["id"],
                })
            continue
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (obligation["account_id"],),
        ).fetchone()
        account_dict = dict(account) if account is not None else {
            "id": obligation["account_id"]
        }
        result = _attempt_revocation(
            conn, obligation["id"], account_dict, revoker, None, now,
        )
        results.append(result)
    return results


def release_revocation_unknown(
    conn: sqlite3.Connection,
    obligation_id: str,
    *,
    operator_id: str,
    resolution: str,
    now: datetime,
    expected_executor: str | None = None,
    executor_termination_evidence_ref: str | None = None,
    revocation_evidence_ref: str | None = None,
) -> bool:
    """UNKNOWN 撤销责任的运营核实释放（M-01-R1-R1；R5 证据硬门
    M-01-R1-R1-R1）：运营先在服务器侧核实旧执行者的实际结果，
    再按核实结论释放——
    REQUEUE＝撤销未完成，责任回 PENDING 由后续领取重新执行
    （领取时仍有代次核验与键快照保护）；
    DONE＝核实撤销已实际完成（结算 DONE 并同事务关案）；
    SUPERSEDED＝核实该责任已被更新代次覆盖（案件保持
    AWAITING 待覆盖关案，不在此冒报完成）。
    非 UNKNOWN 状态不得释放。

    释放硬门（与 SALES-03 的 release_resubmit_guard /
    adjudicate_refund 及改密执行锁的终止记录机制同源）：
    - expected_executor 必须与当前失联执行者（claimed_by）一致，
      不符即拒绝——释放只能针对那一个已核实的失联执行者；
    - REQUEUE 的证明必须是经 account_access.
      record_revocation_termination 登记的终止/隔离记录 id
      （executor_termination_evidence_ref 传记录 id）：记录须绑
      定本责任、本账户与该失联执行者且未被消费，释放同事务
      消费——未登记的字符串、错绑他人的记录、已消费的记录都
      不构成证明，无证明不得把责任放回可执行态（旧执行者可
      能仍停在远端调用之前）；
    - DONE 必须关联撤销范围的读回核验证据引用
      （revocation_evidence_ref），无读回证据不得冒报完成；
      读回证据引用落 revocation_release_evidence 消费登记，
      同一引用只许用于一次释放。
    任一硬门不满足抛 ValueError 且状态不变。

    detail 合并纪律：释放信息写入 detail 的 release 子对象，
    原 detail_json（含首次尝试冻结的 secondary_keys 快照与
    失败记录）整体保留——人工释放不得覆盖原始撤销范围，
    REQUEUE 后重跑仍只删快照内的键。"""
    if not operator_id or not operator_id.strip():
        raise ValueError("operator_id is required")
    if resolution not in ("REQUEUE", "DONE", "SUPERSEDED"):
        raise ValueError("unknown resolution")
    from . import recovery as recovery_mod

    with immediate(conn):
        row = conn.execute(
            "SELECT * FROM password_reset_revocations WHERE id=?",
            (obligation_id,),
        ).fetchone()
        if row is None or row["status"] != "UNKNOWN":
            return False
        # ---- 执行身份绑定：释放只针对当前这名失联执行者 ----
        lost_executor = row["claimed_by"]
        if not expected_executor or expected_executor != lost_executor:
            raise ValueError(
                "expected_executor 与当前失联执行者不符，拒绝释放："
                "释放必须针对已核实的失联执行者本人"
            )
        # ---- 证据硬门：按结论分别核验证明/读回证据 ----
        evidence_ref: str | None = None
        termination_record = None
        if resolution == "REQUEUE":
            if not (
                executor_termination_evidence_ref
                and executor_termination_evidence_ref.strip()
            ):
                raise ValueError(
                    "REQUEUE 必须绑定旧执行者已终止或已可靠隔离的"
                    "证明（executor_termination_evidence_ref 须为"
                    "已登记的终止/隔离记录 id）；无证明时责任保持"
                    " UNKNOWN，不得放回可执行态"
                )
            evidence_ref = executor_termination_evidence_ref.strip()
            termination_record = conn.execute(
                "SELECT id, kind FROM revocation_termination_records "
                "WHERE id=? AND obligation_id=? AND account_id=? "
                "AND executor=? AND consumed_at IS NULL",
                (evidence_ref, obligation_id, row["account_id"],
                 lost_executor),
            ).fetchone()
            if termination_record is None:
                raise ValueError(
                    "终止/隔离证明不成立：记录不存在、未绑定本责"
                    "任/失联执行者，或已被消费，拒绝释放"
                )
        elif resolution == "DONE":
            if not (
                revocation_evidence_ref
                and revocation_evidence_ref.strip()
            ):
                raise ValueError(
                    "DONE 必须关联撤销范围的读回核验证据引用"
                    "（revocation_evidence_ref）；无读回证据不得"
                    "结算撤销完成"
                )
            evidence_ref = revocation_evidence_ref.strip()
        elif revocation_evidence_ref and revocation_evidence_ref.strip():
            # SUPERSEDED 不强制证据；如附带证据同样登记消费
            evidence_ref = revocation_evidence_ref.strip()
        if resolution != "REQUEUE" and evidence_ref is not None:
            consumed = conn.execute(
                "SELECT 1 FROM revocation_release_evidence "
                "WHERE evidence_ref=?",
                (evidence_ref,),
            ).fetchone()
            if consumed is not None:
                raise ValueError(
                    "该证据引用已被消费，拒绝以同一证明重复释放"
                )
        # ---- detail 合并：保留原始快照，只追加 release 子对象 ----
        prev_detail: dict = {}
        if row["detail_json"]:
            try:
                prev_detail = json.loads(row["detail_json"]) or {}
            except ValueError:
                prev_detail = {}
        release_info: dict = {
            "released_by": operator_id,
            "resolution": resolution,
            "executor": lost_executor,
            "released_at": utc_iso(now),
        }
        if resolution == "REQUEUE":
            release_info["executor_termination_evidence_ref"] = (
                evidence_ref
            )
            release_info["executor_termination_kind"] = (
                termination_record["kind"]
            )
        if revocation_evidence_ref and revocation_evidence_ref.strip():
            release_info["revocation_evidence_ref"] = (
                revocation_evidence_ref.strip()
            )
        detail = {**prev_detail, "release": release_info}
        if resolution == "REQUEUE":
            # 消费终止/隔离记录：同事务落 consumed_at，该记录
            # 不得再用于任何释放
            conn.execute(
                "UPDATE revocation_termination_records SET "
                "consumed_at=? WHERE id=? AND consumed_at IS NULL",
                (utc_iso(now), evidence_ref),
            )
        elif evidence_ref is not None:
            conn.execute(
                "INSERT INTO revocation_release_evidence "
                "(evidence_ref, obligation_id, account_id, executor, "
                "resolution, operator_id, consumed_at) VALUES "
                "(?, ?, ?, ?, ?, ?, ?)",
                (evidence_ref, obligation_id, row["account_id"],
                 lost_executor, resolution, operator_id,
                 utc_iso(now)),
            )
        if resolution == "REQUEUE":
            conn.execute(
                "UPDATE password_reset_revocations SET "
                "status='PENDING', claimed_by=NULL, claimed_at=NULL, "
                "detail_json=?, updated_at=? WHERE id=?",
                (json.dumps(detail), utc_iso(now), obligation_id),
            )
        else:
            conn.execute(
                "UPDATE password_reset_revocations SET status=?, "
                "detail_json=?, attempts=attempts+1, updated_at=? "
                "WHERE id=?",
                (resolution, json.dumps(detail), utc_iso(now),
                 obligation_id),
            )
            if resolution == "DONE":
                recovery_mod.complete_case_in_txn(
                    conn,
                    token_id=row["token_id"],
                    account_id=row["account_id"],
                    ownership_epoch=int(row["ownership_epoch"]),
                    revocation_result={"status": "DONE", **detail},
                    now=now,
                )
                recovery_mod.complete_covered_cases_in_txn(
                    conn,
                    account_id=row["account_id"],
                    covered_by_obligation_id=obligation_id,
                    now=now,
                )
        _write_audit(
            conn, operator_id, "PASSWORD_RESET_REVOCATION_RELEASED",
            row["account_id"],
            {"obligation_id": obligation_id, "resolution": resolution,
             "executor": lost_executor,
             "evidence_ref": evidence_ref},
            now,
        )
    return True

def session_view(
    conn: sqlite3.Connection, session: dict, now: datetime | None = None
) -> dict:
    view: dict = {"authenticated_checkout": bool(session.get("customer_id"))}
    identity_id = session.get("recovery_identity_id")
    if identity_id:
        identity = verification_mod.get_identity(conn, identity_id)
        if identity is not None:
            view["recovery_identity_id"] = identity_id
            view["recovery_email"] = identity["email"]
            view["recovery_verified"] = verification_mod.is_verified(identity)
    preclaim = session.get("preclaim")
    if preclaim:
        # 已过期预锁不得回显为有效（M-05：不得靠刷新页面隐式延长）
        if now is None or parse_iso(preclaim["expires_at"]) > now:
            view["preclaim"] = preclaim
    return view


def idempotency_fingerprint(session_id: str, *parts: str) -> str:
    return hashlib.sha256(":".join([session_id, *parts]).encode()).hexdigest()
