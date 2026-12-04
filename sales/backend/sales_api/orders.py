"""订单记录（契约 §D 数据模型与状态机；支付链细节归 SALES-03）。

本模块只提供订单的落库与状态迁移原语：下单快照冻结、幂等键去重、
付款确认标记（SALES-03 的通知/查单处理函数将调用 mark_paid）、
开通状态回填（开户 Saga 调用）。资金事件与支付尝试表不在本批。
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime

from .db import immediate, utc_iso


def new_order_no() -> str:
    """SM＋32 位大写随机十六进制（共 34 字符，§D）。"""
    return "SM" + secrets.token_hex(16).upper()


def create_order(
    conn: sqlite3.Connection,
    *,
    customer_id: str,
    normalized_address: str,
    plan_code: str,
    plan_version: int,
    duration_months: int,
    amount_minor: int,
    currency: str,
    quota_bytes: int,
    idempotency_key: str,
    now: datetime,
    order_type: str = "PURCHASE",
    quote_id: str | None = None,
    term_code: str | None = None,
    checkout_session_id: str | None = None,
    recovery_identity_id: str | None = None,
    capacity_reservation_id: str | None = None,
    terms_version: str | None = None,
    privacy_version: str | None = None,
    payment_deadline: datetime | None = None,
    client_ip: str | None = None,
) -> str:
    """落订单（幂等：同 idempotency_key 重复调用返回原订单号，不重复建单）。"""
    ts = utc_iso(now)
    with immediate(conn):
        existing = conn.execute(
            "SELECT order_no FROM orders WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            return str(existing["order_no"])
        order_no = new_order_no()
        conn.execute(
            "INSERT INTO orders (order_no, order_type, customer_id, "
            "normalized_address, account_id, plan_code, plan_version, "
            "duration_months, amount_minor, currency, quota_bytes, "
            "order_status, payment_status, fulfillment_status, refund_status, "
            "idempotency_key, checkout_session_id, recovery_identity_id, "
            "capacity_reservation_id, terms_version, privacy_version, "
            "terms_accepted_at, payment_deadline, created_at, updated_at, quote_id, term_code, client_ip) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 'PENDING_PAYMENT', "
            "'UNPAID', 'NOT_STARTED', 'NONE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_no,
                order_type,
                customer_id,
                normalized_address,
                plan_code,
                plan_version,
                duration_months,
                amount_minor,
                currency,
                quota_bytes,
                idempotency_key,
                checkout_session_id,
                recovery_identity_id,
                capacity_reservation_id,
                terms_version,
                privacy_version,
                ts if terms_version else None,
                utc_iso(payment_deadline) if payment_deadline else None,
                ts,
                ts,
                quote_id,
                term_code,
                client_ip,
            ),
        )
        if capacity_reservation_id:
            # 反向绑定回填（M-02 归属链）：预留先于订单产生时 order_id 为
            # 空，建单同事务内补上，使开户前置可验 reservation.order_id。
            conn.execute(
                "UPDATE capacity_reservations SET order_id=? WHERE id=? "
                "AND order_id IS NULL",
                (order_no, capacity_reservation_id),
            )
    return order_no


def get_order(conn: sqlite3.Connection, order_no: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM orders WHERE order_no=?", (order_no,)
    ).fetchone()
    return dict(row) if row is not None else None


def mark_paid(conn: sqlite3.Connection, order_no: str, now: datetime) -> bool:
    """付款确认（资金事实已可靠持久化后调用）：UNPAID/UNKNOWN → PAID。

    幂等：已 PAID 重复调用返回 True（重复通知不重复推进）。
    """
    ts = utc_iso(now)
    with immediate(conn):
        row = get_order(conn, order_no)
        if row is None:
            return False
        if row["payment_status"] == "PAID":
            return True
        cur = conn.execute(
            "UPDATE orders SET payment_status='PAID', order_status='PAID', "
            "paid_at=?, updated_at=?, version=version+1 WHERE order_no=? "
            "AND payment_status IN ('UNPAID', 'UNKNOWN')",
            (ts, ts, order_no),
        )
    return cur.rowcount == 1


def cancel_order(conn: sqlite3.Connection, order_no: str, now: datetime) -> bool:
    """未付款订单确定关闭：状态转 CANCELLED 并销毁其凭据预置（M-05）。

    只许从 PENDING_PAYMENT＋UNPAID 关闭；已付款订单不得走此入口。
    凭据销毁与状态变更同事务，关单即不留认证材料。
    """
    from . import credentials

    ts = utc_iso(now)
    with immediate(conn):
        row = get_order(conn, order_no)
        if row is None:
            return False
        if row["order_status"] != "PENDING_PAYMENT" or row["payment_status"] != "UNPAID":
            return False
        conn.execute(
            "UPDATE orders SET order_status='CANCELLED', updated_at=?, "
            "version=version+1 WHERE order_no=?",
            (ts, order_no),
        )
        credentials.destroy_preset_any(conn, order_no, now)
    return True


def set_fulfillment(
    conn: sqlite3.Connection,
    order_no: str,
    fulfillment_status: str,
    now: datetime,
    *,
    order_status: str | None = None,
    account_id: str | None = None,
) -> None:
    ts = utc_iso(now)
    sets = ["fulfillment_status=?", "updated_at=?", "version=version+1"]
    params: list = [fulfillment_status, ts]
    if order_status is not None:
        sets.append("order_status=?")
        params.append(order_status)
    if account_id is not None:
        sets.append("account_id=?")
        params.append(account_id)
    if fulfillment_status == "COMPLETED":
        sets.append("completed_at=?")
        params.append(ts)
        sets.append("activated_at=COALESCE(activated_at, ?)")
        params.append(ts)
    params.append(order_no)
    with immediate(conn):
        conn.execute(
            f"UPDATE orders SET {', '.join(sets)} WHERE order_no=?", params
        )
