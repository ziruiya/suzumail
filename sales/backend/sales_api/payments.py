"""支付链（契约 §D 订单与支付 / U-04 退款裁决；SALES-03）。

对接 cilipay（彩虹易支付经典协议，口径正本＝Epay 线 2026-11-09 完整
报告＋经典协议文档逐字核对）：
- 下单：服务端 POST mapi.php（pid/type/out_trade_no/notify_url/
  return_url/name/money/clientip/sign/sign_type=MD5），返回 JSON
  code=1＋trade_no＋payurl/qrcode/urlscheme 三选一。
- 通知：GET 参数集（pid/trade_no/out_trade_no/type/name/money/
  trade_status/sign/sign_type），处理成功必须原样返回字符串 success。
- 查单：GET api.php?act=order&pid&key&out_trade_no，status=1 为已付。
- 退款：POST api.php?act=refund（pid/key/trade_no|out_trade_no/money），
  code=0 才是成功（与其余接口相反）；须商户后台先开「订单退款 API」
  开关（按 pid 授予，D-08 第 6 项）。
- 签名：参数名 ASCII 升序、剔除 sign/sign_type 与空值、k=v 以 & 拼接
  （值不做 URL 编码）、尾接商户密钥 MD5 小写十六进制。

纪律：
- 商户密钥只经 PaymentConfig 注入（运行环境/Secure Vault），绝不进
  日志、数据库、前端与订单记录；payment_events 只存脱敏参数集。
- 金额本地一律整数分；传输用两位小数串（如 150.00）。
- 资金事实以 payment_events 为准：通知与查单共用 process_paid_event
  同一处理函数；收款事实与处理责任可靠持久化后才返回 success，
  不等开户完成。重复合法事件只落 DUPLICATE 行，不重复建户/延期。
- 同一支付尝试复用同一 out_trade_no；只有新尝试才换新号并映射回
  原订单；超时/未知不盲目换号（先查单对账）。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import capacity as capacity_mod
from . import claims as claims_mod
from . import orders as orders_mod
from .db import immediate, parse_iso, utc_iso
from .provisioning import enqueue_provisioning

NOTIFY_URL = "https://mail.nopei.com/api/v1/payments/cilipay/notify"
RETURN_URL = "https://mail.nopei.com/payment/return"
DEFAULT_API_BASE = "https://pay.cilipay.com/"
PRODUCT_NAME_PREFIX = "SuzuMail 邮箱服务"

PAYMENT_TYPES = ("wxpay", "alipay")

# U-04 裁决：未开通、重复收款、服务方责任、法定情形必须退；无理由不退。
MUST_REFUND_CATEGORIES = (
    "NOT_PROVISIONED",
    "DUPLICATE_PAYMENT",
    "SERVICE_FAULT",
    "LEGAL",
)
REFUND_CATEGORIES = MUST_REFUND_CATEGORIES + ("NO_REASON",)

# 对账节奏（§D 主动对账定版）：支付后 15 分钟内未确认每 30–60 秒查单；
# 支付期限届满必查一次；每小时对非终态订单对账。
EARLY_WINDOW = timedelta(minutes=15)
EARLY_QUERY_INTERVAL = timedelta(seconds=45)
HOURLY_INTERVAL = timedelta(hours=1)


@dataclass(frozen=True)
class PaymentConfig:
    """商户配置：pid/key 只从运行环境注入，禁止落库/日志。"""

    pid: str
    key: str
    api_base: str = DEFAULT_API_BASE
    notify_url: str = NOTIFY_URL
    return_url: str = RETURN_URL

    def __post_init__(self) -> None:
        if not self.pid or not self.key:
            raise ValueError("cilipay pid/key 未配置（须经 Secure Vault 注入）")


# ---------------------------------------------------------------- 签名/金额


def epay_sign(params: dict[str, str], key: str) -> str:
    """经典协议 MD5 签名：排序拼接＋密钥，MD5 小写十六进制。"""
    items = sorted(
        (k, v)
        for k, v in params.items()
        if k not in ("sign", "sign_type") and v is not None and v != ""
    )
    base = "&".join(f"{k}={v}" for k, v in items)
    return hashlib.md5((base + key).encode("utf-8")).hexdigest()


def verify_sign(params: dict[str, str], key: str) -> bool:
    sign = params.get("sign") or ""
    if not sign:
        return False
    import hmac

    return hmac.compare_digest(sign.lower(), epay_sign(params, key))


def format_money(amount_minor: int) -> str:
    """整数分 → 两位小数串（15000 → '150.00'），禁用浮点。"""
    if amount_minor < 0:
        raise ValueError("金额不得为负")
    return f"{amount_minor // 100}.{amount_minor % 100:02d}"


_MONEY_RE = re.compile(r"^\d+(\.\d{1,2})?$")


def parse_money(text: str) -> int:
    """网关金额串 → 整数分；格式异常抛 ValueError（绝不静默取整）。"""
    if not isinstance(text, str) or not _MONEY_RE.match(text.strip()):
        raise ValueError(f"金额格式非法：{text!r}")
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise ValueError(f"金额格式非法：{text!r}") from None
    return int(value * 100)


def product_name(plan_code: str) -> str:
    """商品名口径：SuzuMail 邮箱服务＋套餐名（§D）；不带任何隐私信息。"""
    return f"{PRODUCT_NAME_PREFIX} {plan_code}"


# ---------------------------------------------------------------- 审计


def _audit(
    conn: sqlite3.Connection,
    event_type: str,
    subject_ref: str,
    detail: dict | None,
    now: datetime,
) -> None:
    conn.execute(
        "INSERT INTO audit_events (id, actor, event_type, subject_ref, "
        "detail_json, created_at) VALUES (?, 'system', ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            event_type,
            subject_ref,
            json.dumps(detail or {}, ensure_ascii=False),
            utc_iso(now),
        ),
    )


def _redact(text: str | None, key: str) -> str | None:
    """网关消息/错误文本落库前脱敏（M-09）：商户密钥绝不进库/日志，
    即使网关应答或异常文本意外回带密钥原文也先抹除。"""
    if text is None:
        return None
    if key:
        return text.replace(key, "***")
    return text


def _alert_manual_review(
    conn: sqlite3.Connection,
    order_no: str | None,
    kind: str,
    detail: dict,
    now: datetime,
) -> None:
    """真实收款异常 → 人工对账告警（审计行＋订单侧留痕，SALES-07 接运维通知）。"""
    _audit(
        conn,
        "PAYMENT_MANUAL_REVIEW",
        order_no or (detail.get("out_trade_no") or "unknown"),
        {"kind": kind, **detail},
        now,
    )


# ---------------------------------------------------------------- 网关客户端


class GatewayError(Exception):
    """网关传输失败/不可解析：资金状态未知，绝不当失败处理。"""


@dataclass
class MapiResult:
    ok: bool
    trade_no: str | None
    pay_kind: str | None  # payurl / qrcode / urlscheme
    pay_target: str | None
    msg: str | None
    incomplete: bool = False  # code=1 但应答不完整（无支付目标）：结果不确定，非确定失败（M-07）


@dataclass
class QueryResult:
    ok: bool  # 接口本身应答成功（code=1）
    paid: bool
    trade_no: str | None
    out_trade_no: str | None
    amount_minor: int | None
    msg: str | None


@dataclass
class RefundResult:
    ok: bool  # code=0 才是退款成功（经典协议退款口径）
    msg: str | None


class CilipayClient:
    """cilipay 经典协议客户端。transport 可注入（测试用假网关）。

    transport(method, url, params) -> dict（已解析的 JSON 应答）；
    传输异常须抛 GatewayError。默认实现用 httpx，查单 URL 含 key，
    只在内存中拼装，绝不落日志/库。
    """

    def __init__(self, config: PaymentConfig, transport=None) -> None:
        self.config = config
        self._transport = transport or self._httpx_transport

    def _httpx_transport(self, method: str, url: str, params: dict) -> dict:
        import httpx

        try:
            with httpx.Client(timeout=10.0) as client:
                if method == "GET":
                    resp = client.get(url, params=params)
                else:
                    resp = client.post(url, data=params)
            return resp.json()
        except Exception as exc:  # 传输/解析失败一律归未知
            raise GatewayError(f"网关请求失败：{type(exc).__name__}") from exc

    def _base(self, path: str) -> str:
        return self.config.api_base.rstrip("/") + "/" + path

    def create_payment(
        self,
        *,
        out_trade_no: str,
        payment_type: str,
        name: str,
        amount_minor: int,
        client_ip: str,
    ) -> MapiResult:
        params: dict[str, str] = {
            "pid": self.config.pid,
            "type": payment_type,
            "out_trade_no": out_trade_no,
            "notify_url": self.config.notify_url,
            "return_url": self.config.return_url,
            "name": name,
            "money": format_money(amount_minor),
            "clientip": client_ip,
        }
        params["sign"] = epay_sign(params, self.config.key)
        params["sign_type"] = "MD5"
        data = self._transport("POST", self._base("mapi.php"), params)
        if not isinstance(data, dict):
            raise GatewayError("mapi 应答不可解析")
        if data.get("code") != 1:
            return MapiResult(False, None, None, None, str(data.get("msg") or ""))
        for kind in ("payurl", "qrcode", "urlscheme"):
            if data.get(kind):
                return MapiResult(
                    True, str(data.get("trade_no") or "") or None, kind,
                    str(data[kind]), None,
                )
        return MapiResult(False, str(data.get("trade_no") or "") or None,
                          None, None, "mapi 成功但未返回支付目标",
                          incomplete=True)

    def query_order(self, *, out_trade_no: str) -> QueryResult:
        params = {
            "act": "order",
            "pid": self.config.pid,
            "key": self.config.key,
            "out_trade_no": out_trade_no,
        }
        data = self._transport("GET", self._base("api.php"), params)
        if not isinstance(data, dict):
            raise GatewayError("查单应答不可解析")
        if data.get("code") != 1:
            return QueryResult(False, False, None, None, None,
                               str(data.get("msg") or ""))
        # status 必须是明确的 0/1（M-06）：缺失/非法 status 绝不当未付，
        # 按传输层未知处理，调用方只记 QUERY_FAILED、不动任何状态。
        raw_status = data.get("status")
        if raw_status not in (0, 1, "0", "1"):
            raise GatewayError("查单应答 status 缺失/非法")
        amount = None
        if data.get("money") is not None:
            try:
                amount = parse_money(str(data["money"]))
            except ValueError:
                amount = None
        return QueryResult(
            True,
            int(raw_status) == 1,
            str(data.get("trade_no") or "") or None,
            str(data.get("out_trade_no") or "") or None,
            amount,
            str(data.get("msg") or ""),
        )

    def refund(
        self, *, out_trade_no: str, trade_no: str | None, amount_minor: int
    ) -> RefundResult:
        params: dict[str, str] = {
            "pid": self.config.pid,
            "key": self.config.key,
            "money": format_money(amount_minor),
        }
        if trade_no:
            params["trade_no"] = trade_no  # 都传时以 trade_no 为准（协议）
        else:
            params["out_trade_no"] = out_trade_no
        data = self._transport(
            "POST", self._base("api.php") + "?act=refund", params
        )
        if not isinstance(data, dict):
            raise GatewayError("退款应答不可解析")
        # 退款成功码是 0，与下单/查单的 1 相反（经典协议逐字口径）。
        return RefundResult(data.get("code") == 0, str(data.get("msg") or ""))


# ---------------------------------------------------------------- 支付尝试


def get_attempt(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM payment_attempts WHERE id=?", (attempt_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def get_attempt_by_out_trade_no(
    conn: sqlite3.Connection, out_trade_no: str
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM payment_attempts WHERE out_trade_no=?", (out_trade_no,)
    ).fetchone()
    return dict(row) if row is not None else None


def list_attempts(conn: sqlite3.Connection, order_no: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM payment_attempts WHERE order_no=? ORDER BY created_at",
        (order_no,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_attempt(
    conn: sqlite3.Connection,
    order_no: str,
    payment_type: str,
    client_ip: str,
    now: datetime,
) -> dict:
    """建支付尝试（M-07：查重与创建在同一写事务内完成）。

    同一尝试永远复用同一 out_trade_no；只有旧尝试确定失败（FAILED）
    才换新号建新尝试并映射回原订单。存在结果未决（UNKNOWN）尝试时，
    同方式复用它、异方式直接拒绝——不得靠切换支付方式绕过换号约束，
    必须先对账确认未决尝试的资金状态。
    """
    if payment_type not in PAYMENT_TYPES:
        raise ValueError(f"非法支付方式：{payment_type}")
    ts = utc_iso(now)
    with immediate(conn):
        order = orders_mod.get_order(conn, order_no)
        if order is None:
            raise ValueError("订单不存在")
        if order["order_status"] != "PENDING_PAYMENT" or order["payment_status"] not in (
            "UNPAID",
            "UNKNOWN",
        ):
            raise ValueError("订单不在待支付状态，不得建支付尝试")
        attempts = list_attempts(conn, order_no)
        unknown = [a for a in attempts if a["attempt_status"] == "UNKNOWN"]
        if unknown:
            for attempt in unknown:
                if attempt["payment_type"] == payment_type:
                    return attempt
            raise ValueError(
                "存在结果未决的支付尝试，须先对账确认，不得切换支付方式换号"
            )
        for attempt in attempts:
            if attempt["attempt_status"] in ("CREATED", "SUBMITTED"):
                if attempt["payment_type"] == payment_type:
                    return attempt
        attempt_id = uuid.uuid4().hex
        out_trade_no = order_no if not attempts else "SM" + secrets.token_hex(16).upper()
        conn.execute(
            "INSERT INTO payment_attempts (id, order_no, out_trade_no, "
            "payment_type, amount_minor, currency, attempt_status, "
            "client_ip, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, "
            "'CREATED', ?, ?, ?)",
            (
                attempt_id,
                order_no,
                out_trade_no,
                payment_type,
                order["amount_minor"],
                order["currency"],
                client_ip,
                ts,
                ts,
            ),
        )
        created = get_attempt(conn, attempt_id)
    assert created is not None
    return created


def submit_attempt(
    conn: sqlite3.Connection,
    client: CilipayClient,
    attempt_id: str,
    now: datetime,
) -> dict:
    """向网关下单（mapi，M-07）。

    - 正式入口执行支付窗口限制：订单须 PENDING_PAYMENT 且未过支付期限。
    - UNKNOWN 尝试先查单对账：已付→按资金事件处理；确认未付→同号
      重提；查单不可用→保持 UNKNOWN 不盲目重提。
    - 发起远端请求前先把尝试持久化为 UNKNOWN（下单意图落账，M-08：
      进程在响应落库前崩溃时对账扫描仍能覆盖该尝试）。
    - 网关明确拒绝 → FAILED（可换新尝试）；成功但应答不完整 →
      UNKNOWN（远端订单可能已存在，绝不标确定失败）；传输异常 →
      UNKNOWN。下单结果写入带状态条件，迟到响应不得降级 PAID。
    """
    attempt = get_attempt(conn, attempt_id)
    if attempt is None:
        raise ValueError("支付尝试不存在")
    if attempt["attempt_status"] == "SUBMITTED":
        return attempt  # 已下单成功，复用原 out_trade_no 与支付目标
    if attempt["attempt_status"] in ("PAID", "FAILED"):
        raise ValueError(f"尝试已终态（{attempt['attempt_status']}），不得重提")
    order = orders_mod.get_order(conn, attempt["order_no"])
    assert order is not None
    if order["order_status"] != "PENDING_PAYMENT":
        raise ValueError("订单不在待支付状态，不得发起支付")
    deadline = order.get("payment_deadline")
    if deadline and parse_iso(deadline) <= now:
        raise ValueError("支付窗口已关闭，不得发起支付")
    ts = utc_iso(now)

    if attempt["attempt_status"] == "UNKNOWN":
        # 先对账：绝不带着未决状态盲目重提。
        try:
            probe = client.query_order(out_trade_no=attempt["out_trade_no"])
        except GatewayError:
            return attempt
        if probe.ok and probe.paid:
            if probe.trade_no is not None and probe.amount_minor is not None:
                _process_paid_event_convergent(
                    conn, source="QUERY",
                    out_trade_no=attempt["out_trade_no"],
                    gateway_trade_no=probe.trade_no,
                    amount_minor=probe.amount_minor,
                    pid=client.config.pid, gateway_status="1",
                    payload={
                        "out_trade_no": attempt["out_trade_no"],
                        "trade_no": probe.trade_no,
                        "status": "1",
                        "money": format_money(probe.amount_minor),
                    },
                    now=now,
                )
            return get_attempt(conn, attempt_id)  # type: ignore[return-value]
        if probe.ok and not probe.paid:
            pass  # 确认未付：落回下方同号重提
        elif not probe.ok and "不存在" in (probe.msg or ""):
            pass  # 网关无此单：下单从未落地，同号重提即恢复
        else:
            return attempt  # 查单不可用/应答异常：保持 UNKNOWN

    if attempt["attempt_status"] == "CREATED":
        with immediate(conn):
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='CREATED'",
                (ts, attempt_id),
            )
    try:
        result = client.create_payment(
            out_trade_no=attempt["out_trade_no"],
            payment_type=attempt["payment_type"],
            name=product_name(order["plan_code"]),
            amount_minor=attempt["amount_minor"],
            client_ip=attempt["client_ip"] or "127.0.0.1",
        )
    except GatewayError as exc:
        with immediate(conn):
            _audit(conn, "PAYMENT_SUBMIT_UNKNOWN", attempt["order_no"],
                   {"attempt_id": attempt_id,
                    "error": _redact(str(exc), client.config.key)}, now)
        return get_attempt(conn, attempt_id)  # type: ignore[return-value]
    with immediate(conn):
        if result.ok:
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='SUBMITTED', "
                "gateway_trade_no=?, pay_kind=?, pay_target=?, "
                "submitted_at=?, updated_at=?, version=version+1 WHERE id=? "
                "AND attempt_status IN ('CREATED', 'UNKNOWN')",
                (result.trade_no, result.pay_kind, result.pay_target, ts, ts,
                 attempt_id),
            )
        elif result.incomplete:
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "gateway_trade_no=COALESCE(?, gateway_trade_no), "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status IN ('CREATED', 'UNKNOWN')",
                (result.trade_no, ts, attempt_id),
            )
            _audit(conn, "PAYMENT_SUBMIT_INCOMPLETE", attempt["order_no"],
                   {"attempt_id": attempt_id,
                    "msg": _redact(result.msg, client.config.key)}, now)
        else:
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='FAILED', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status IN ('CREATED', 'UNKNOWN')",
                (ts, attempt_id),
            )
            _audit(conn, "PAYMENT_SUBMIT_FAILED", attempt["order_no"],
                   {"attempt_id": attempt_id,
                    "msg": _redact(result.msg, client.config.key)}, now)
    return get_attempt(conn, attempt_id)  # type: ignore[return-value]


# ---------------------------------------------------------------- 资金事件


def _sanitized_payload(params: dict) -> dict:
    """落库前的参数集脱敏：剔除 key 类字段（通知本身不含 key，防御纵深）。"""
    return {
        str(k): ("" if str(k).lower() in ("key", "merchant_key") else str(v))
        for k, v in params.items()
    }


def _record_event(
    conn: sqlite3.Connection,
    *,
    source: str,
    disposition: str,
    now: datetime,
    order_no: str | None = None,
    attempt_id: str | None = None,
    out_trade_no: str | None = None,
    gateway_trade_no: str | None = None,
    gateway_status: str | None = None,
    amount_minor: int | None = None,
    currency: str | None = None,
    pid: str | None = None,
    payload: dict | None = None,
    dedupe_key: str | None = None,
    rejection_reason: str | None = None,
) -> str:
    payload = _sanitized_payload(payload or {})
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    event_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO payment_events (id, source, order_no, attempt_id, "
        "out_trade_no, gateway_trade_no, gateway_status, amount_minor, "
        "currency, pid, payload_json, payload_hash, dedupe_key, "
        "disposition, rejection_reason, received_at, created_at) VALUES "
        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            source,
            order_no,
            attempt_id,
            out_trade_no,
            gateway_trade_no,
            gateway_status,
            amount_minor,
            currency,
            pid,
            payload_json,
            hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
            dedupe_key,
            disposition,
            rejection_reason,
            utc_iso(now),
            utc_iso(now),
        ),
    )
    return event_id


def list_events(conn: sqlite3.Connection, order_no: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM payment_events WHERE order_no=? ORDER BY created_at",
        (order_no,),
    ).fetchall()
    return [dict(r) for r in rows]


def _applied_event_for_trade_no(
    conn: sqlite3.Connection, gateway_trade_no: str
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM payment_events WHERE dedupe_key=?",
        (f"PAY:{gateway_trade_no}",),
    ).fetchone()
    return dict(row) if row is not None else None


@dataclass
class ProcessOutcome:
    disposition: str
    order_no: str | None
    detail: str = ""


_SUCCESS_STATUSES = ("TRADE_SUCCESS", "1")


def _funds_identity_matches(
    applied: dict,
    *,
    pid: str,
    out_trade_no: str,
    order_no: str,
    attempt_id: str | None,
    amount_minor: int,
    currency: str,
    gateway_status: str,
) -> bool:
    """重复事件的完整资金身份核验（M-03）：与首次应用的资金事实逐项
    一致（pid/交易号/商户订单号/订单/尝试/金额/币种/成功状态）才许
    判 DUPLICATE；任一不一致都是绑定冲突，绝不回 success。正常入口
    与撞键收敛入口共用本函数。"""
    return (
        applied["pid"] == pid
        and applied["out_trade_no"] == out_trade_no
        and applied["order_no"] == order_no
        and applied["attempt_id"] == attempt_id
        and applied["amount_minor"] == amount_minor
        and applied["currency"] == currency
        and applied["gateway_status"] in _SUCCESS_STATUSES
        and gateway_status in _SUCCESS_STATUSES
    )


def process_paid_event(
    conn: sqlite3.Connection,
    *,
    source: str,
    out_trade_no: str,
    gateway_trade_no: str,
    amount_minor: int,
    pid: str,
    gateway_status: str,
    payload: dict,
    now: datetime,
) -> ProcessOutcome:
    """资金事件共用处理入口（M-01）：全程处于单一写事务内——查重、
    订单状态读取、分支决定、事件写入与责任登记以事务内最新记录
    为准，不同交易号并发支付同一订单也收敛为一笔应用＋一笔重复
    付款，绝不双应用资金事实。"""
    with immediate(conn):
        return _process_paid_event_txn(
            conn, source=source, out_trade_no=out_trade_no,
            gateway_trade_no=gateway_trade_no, amount_minor=amount_minor,
            pid=pid, gateway_status=gateway_status, payload=payload,
            now=now,
        )


def _process_paid_event_txn(
    conn: sqlite3.Connection,
    *,
    source: str,
    out_trade_no: str,
    gateway_trade_no: str,
    amount_minor: int,
    pid: str,
    gateway_status: str,
    payload: dict,
    now: datetime,
) -> ProcessOutcome:
    """资金事件事务内实现（调用方已持有写事务）。

    前置：调用方已完成验签（通知）/可信查单应答解析（查单）、pid 与
    金额格式校验。本函数完成：事件落库→尝试/订单资金状态推进→
    锁名与容量交接→开户任务幂等入队，全部提交后才返回 APPLIED 类
    处置（调用方据此回 success）。金额不符/交易号冲突等真实收款
    异常：落拒绝事件＋人工对账告警，不推进任何状态。
    """
    attempt = get_attempt_by_out_trade_no(conn, out_trade_no)
    if attempt is None:
        # 订单在、尝试行不在（如下单后进程异常丢行）：真实收款绝不
        # 丢弃——在资金事务内补建恢复尝试行并继续按订单处理。
        recovered_order = orders_mod.get_order(conn, out_trade_no)
        if recovered_order is not None:
            pay_type = str(payload.get("type") or "alipay")
            if pay_type not in PAYMENT_TYPES:
                pay_type = "alipay"
            ts0 = utc_iso(now)
            with immediate(conn):
                conn.execute(
                    "INSERT INTO payment_attempts (id, order_no, "
                    "out_trade_no, payment_type, amount_minor, currency, "
                    "attempt_status, created_at, updated_at) VALUES "
                    "(?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?)",
                    (
                        uuid.uuid4().hex,
                        recovered_order["order_no"],
                        out_trade_no,
                        pay_type,
                        recovered_order["amount_minor"],
                        recovered_order["currency"],
                        ts0,
                        ts0,
                    ),
                )
                _audit(conn, "PAYMENT_ATTEMPT_RECOVERED",
                       recovered_order["order_no"],
                       {"out_trade_no": out_trade_no, "source": source}, now)
            attempt = get_attempt_by_out_trade_no(conn, out_trade_no)
    if attempt is None:
        with immediate(conn):
            _record_event(
                conn, source=source, disposition="REJECTED_UNKNOWN_ORDER",
                now=now, out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status, amount_minor=amount_minor,
                pid=pid, payload=payload,
                rejection_reason="本地无此商户订单号",
            )
            _alert_manual_review(
                conn, None, "UNKNOWN_ORDER",
                {"out_trade_no": out_trade_no,
                 "gateway_trade_no": gateway_trade_no,
                 "amount_minor": amount_minor},
                now,
            )
        return ProcessOutcome("REJECTED_UNKNOWN_ORDER", None)

    order = orders_mod.get_order(conn, attempt["order_no"])
    assert order is not None
    order_no = order["order_no"]

    # 同一平台单号已有应用事实：完整资金身份一致才是合法重复事件；
    # 身份任一不一致（金额/尝试/绑定不同）都是冲突，绝不回 success。
    applied = _applied_event_for_trade_no(conn, gateway_trade_no)
    if applied is not None:
        if _funds_identity_matches(
            applied, pid=pid, out_trade_no=out_trade_no,
            order_no=order_no, attempt_id=attempt["id"],
            amount_minor=amount_minor, currency=order["currency"],
            gateway_status=gateway_status,
        ):
            _record_event(
                conn, source=source, disposition="DUPLICATE", now=now,
                order_no=order_no, attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status,
                amount_minor=amount_minor,
                currency=order["currency"], pid=pid, payload=payload,
            )
            return ProcessOutcome("DUPLICATE", order_no)
        _record_event(
            conn, source=source, disposition="REJECTED_CONFLICT",
            now=now, order_no=order_no, attempt_id=attempt["id"],
            out_trade_no=out_trade_no,
            gateway_trade_no=gateway_trade_no,
            gateway_status=gateway_status, amount_minor=amount_minor,
            currency=order["currency"], pid=pid, payload=payload,
            rejection_reason=(
                f"与已应用资金事件身份不一致（已绑定订单 {applied['order_no']}）"
            ),
        )
        _alert_manual_review(
            conn, order_no, "FUNDS_IDENTITY_CONFLICT",
            {"gateway_trade_no": gateway_trade_no,
             "bound_order_no": applied["order_no"],
             "bound_out_trade_no": applied["out_trade_no"],
             "bound_amount_minor": applied["amount_minor"],
             "received_amount_minor": amount_minor},
            now,
        )
        return ProcessOutcome("REJECTED_CONFLICT", order_no)

    # 首次应用的交易号绑定（M-03）：mapi 下单已登记平台交易号时，
    # 通知/查单带来的交易号必须与登记一致，否则是绑定冲突。
    if (
        attempt["gateway_trade_no"]
        and attempt["gateway_trade_no"] != gateway_trade_no
    ):
        _record_event(
            conn, source=source, disposition="REJECTED_CONFLICT",
            now=now, order_no=order_no, attempt_id=attempt["id"],
            out_trade_no=out_trade_no,
            gateway_trade_no=gateway_trade_no,
            gateway_status=gateway_status, amount_minor=amount_minor,
            currency=order["currency"], pid=pid, payload=payload,
            rejection_reason="与 mapi 登记的平台交易号不一致",
        )
        _alert_manual_review(
            conn, order_no, "TRADE_NO_BINDING_MISMATCH",
            {"gateway_trade_no": gateway_trade_no,
             "registered_trade_no": attempt["gateway_trade_no"]},
            now,
        )
        return ProcessOutcome("REJECTED_CONFLICT", order_no)

    if amount_minor != order["amount_minor"] or attempt["amount_minor"] != order["amount_minor"]:
        with immediate(conn):
            _record_event(
                conn, source=source, disposition="REJECTED_AMOUNT", now=now,
                order_no=order_no, attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status, amount_minor=amount_minor,
                currency=order["currency"], pid=pid, payload=payload,
                rejection_reason=(
                    f"金额不符：事件 {amount_minor} != 订单 {order['amount_minor']}"
                ),
            )
            _alert_manual_review(
                conn, order_no, "AMOUNT_MISMATCH",
                {"expected_minor": order["amount_minor"],
                 "received_minor": amount_minor,
                 "gateway_trade_no": gateway_trade_no},
                now,
            )
        return ProcessOutcome("REJECTED_AMOUNT", order_no)

    ts = utc_iso(now)
    dedupe_key = f"PAY:{gateway_trade_no}"

    # 同订单第二笔真实付款：钱已收下（绝不吞没），权益只交付一份，
    # 多余款自动登记退款台账（U-04 重复收款必退），不开第二个户。
    if order["payment_status"] in ("PAID", "PARTIALLY_REFUNDED", "REFUND_PENDING"):
        with immediate(conn):
            event_id = _record_event(
                conn, source=source,
                disposition="APPLIED_DUPLICATE_PAYMENT", now=now,
                order_no=order_no, attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status, amount_minor=amount_minor,
                currency=order["currency"], pid=pid, payload=payload,
                dedupe_key=dedupe_key,
            )
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='PAID', "
                "gateway_trade_no=?, paid_at=?, updated_at=?, "
                "version=version+1 WHERE id=?",
                (gateway_trade_no, ts, ts, attempt["id"]),
            )
            _create_refund_row(
                conn,
                order=order,
                kind="DUPLICATE_PAYMENT",
                reason_category="DUPLICATE_PAYMENT",
                amount_minor=amount_minor,
                payment_event_id=event_id,
                attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                requested_by="system",
                now=now,
            )
            _alert_manual_review(
                conn, order_no, "DUPLICATE_PAYMENT",
                {"gateway_trade_no": gateway_trade_no,
                 "amount_minor": amount_minor},
                now,
            )
        return ProcessOutcome("APPLIED_DUPLICATE_PAYMENT", order_no)

    # 迟到付款：订单已过期/取消（锁可能已释放）→ 钱落账进迟到复核，
    # 绝不抢占可能已再售的地址、绝不自动开户（§D LATE_PAYMENT_REVIEW）。
    if order["order_status"] in ("PAYMENT_EXPIRED", "CANCELLED"):
        with immediate(conn):
            _record_event(
                conn, source=source, disposition="APPLIED_LATE", now=now,
                order_no=order_no, attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status, amount_minor=amount_minor,
                currency=order["currency"], pid=pid, payload=payload,
                dedupe_key=dedupe_key,
            )
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='PAID', "
                "gateway_trade_no=?, paid_at=?, updated_at=?, "
                "version=version+1 WHERE id=?",
                (gateway_trade_no, ts, ts, attempt["id"]),
            )
            conn.execute(
                "UPDATE orders SET payment_status='PAID', "
                "order_status='LATE_PAYMENT_REVIEW', paid_at=?, "
                "updated_at=?, version=version+1 WHERE order_no=?",
                (ts, ts, order_no),
            )
            _alert_manual_review(
                conn, order_no, "LATE_PAYMENT",
                {"gateway_trade_no": gateway_trade_no,
                 "amount_minor": amount_minor},
                now,
            )
        return ProcessOutcome("APPLIED_LATE", order_no)

    if order["payment_status"] not in ("UNPAID", "UNKNOWN"):
        # 其余资金状态（如已全额退款后又来事件）：落账留痕进人工复核。
        with immediate(conn):
            _record_event(
                conn, source=source, disposition="APPLIED_LATE", now=now,
                order_no=order_no, attempt_id=attempt["id"],
                out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                gateway_status=gateway_status, amount_minor=amount_minor,
                currency=order["currency"], pid=pid, payload=payload,
                dedupe_key=dedupe_key,
            )
            _alert_manual_review(
                conn, order_no, "EVENT_AFTER_TERMINAL_FUNDS",
                {"gateway_trade_no": gateway_trade_no,
                 "payment_status": order["payment_status"]},
                now,
            )
        return ProcessOutcome("APPLIED_LATE", order_no)

    # 正常路径：同一事务内落事件＋标已付＋锁名/容量交接＋幂等入队。
    _record_event(
        conn, source=source, disposition="APPLIED", now=now,
        order_no=order_no, attempt_id=attempt["id"],
        out_trade_no=out_trade_no, gateway_trade_no=gateway_trade_no,
        gateway_status=gateway_status, amount_minor=amount_minor,
        currency=order["currency"], pid=pid, payload=payload,
        dedupe_key=dedupe_key,
    )
    conn.execute(
        "UPDATE payment_attempts SET attempt_status='PAID', "
        "gateway_trade_no=?, paid_at=?, updated_at=?, "
        "version=version+1 WHERE id=?",
        (gateway_trade_no, ts, ts, attempt["id"]),
    )
    if not orders_mod.mark_paid(conn, order_no, now):
        raise RuntimeError("mark_paid 推进失败，整体回滚")
    # 归属交接（M-02）：锁名转 PAID_PROVISIONING＋容量预留转 PAID
    # 必须与资金确认同一事务完成；任一归属异常时资金事实照常入账
    # （上方事件与 mark_paid 不回滚），但不按正常路径入队开户，
    # 订单进明确的人工处理状态待处置。
    handover_detail: dict = {}
    claim = claims_mod.get_claim(conn, order["normalized_address"])
    if (
        claim is not None
        and claim["claim_type"] == "CHECKOUT"
        and claim["claim_phase"] == "CHECKOUT"
        and claim["order_id"] == order_no
    ):
        if not claims_mod.mark_paid_provisioning(
            conn, order["normalized_address"], order_no,
            int(claim["version"]), now,
        ):
            handover_detail["claim"] = "CONVERT_FAILED"
    else:
        handover_detail["claim"] = "MISSING_OR_MISMATCH"
    reservation_id = order.get("capacity_reservation_id")
    reservation = None
    if reservation_id:
        row = conn.execute(
            "SELECT * FROM capacity_reservations WHERE id=?",
            (reservation_id,),
        ).fetchone()
        reservation = dict(row) if row is not None else None
    if (
        reservation is not None
        and reservation["normalized_address"] == order["normalized_address"]
        and reservation.get("order_id") == order_no
        and int(reservation["quota_bytes"]) == int(order["quota_bytes"])
    ):
        if reservation["status"] == "RESERVED":
            if not capacity_mod.mark_paid_capacity(conn, reservation_id, now):
                handover_detail["capacity"] = "CONVERT_FAILED"
        elif reservation["status"] != "PAID":
            handover_detail["capacity"] = f"STATUS_{reservation['status']}"
    else:
        handover_detail["capacity"] = "MISSING_OR_MISMATCH"
    if handover_detail:
        orders_mod.set_fulfillment(conn, order_no, "MANUAL_REVIEW", now)
        _alert_manual_review(
            conn, order_no, "PAID_HANDOVER_MISMATCH", handover_detail, now
        )
    else:
        enqueue_provisioning(conn, order_no, now)
    return ProcessOutcome("APPLIED", order_no)


def _process_paid_event_convergent(
    conn: sqlite3.Connection,
    *,
    source: str,
    out_trade_no: str,
    gateway_trade_no: str,
    amount_minor: int,
    pid: str,
    gateway_status: str,
    payload: dict,
    now: datetime,
) -> ProcessOutcome:
    """资金事件并发收敛包装（J-03 并发重放口径）。

    同一合法付款事件被通知/查单多路并发投递时，后到者可能在恢复
    尝试行或 dedupe 唯一键上撞 IntegrityError——此时资金事实多半已
    被先到者可靠落账。撞键后重读已应用事件：确属同一笔付款（同
    out_trade_no）→ 补落 DUPLICATE 行按重复事件收敛；尚无应用事实
    → 有限重试本体；次数耗尽仍失败才抛出原异常，绝不吞真异常、
    绝不重复应用资金事实。
    """
    last_exc: Exception | None = None
    for _ in range(3):
        try:
            return process_paid_event(
                conn, source=source, out_trade_no=out_trade_no,
                gateway_trade_no=gateway_trade_no,
                amount_minor=amount_minor, pid=pid,
                gateway_status=gateway_status, payload=payload, now=now,
            )
        except (sqlite3.IntegrityError, RuntimeError) as exc:
            last_exc = exc
            applied = _applied_event_for_trade_no(conn, gateway_trade_no)
            if applied is None:
                continue
            attempt = get_attempt_by_out_trade_no(conn, out_trade_no)
            order = (
                orders_mod.get_order(conn, attempt["order_no"])
                if attempt is not None
                else None
            )
            if (
                order is not None
                and _funds_identity_matches(
                    applied, pid=pid, out_trade_no=out_trade_no,
                    order_no=order["order_no"],
                    attempt_id=attempt["id"] if attempt else None,
                    amount_minor=amount_minor,
                    currency=order["currency"],
                    gateway_status=gateway_status,
                )
            ):
                with immediate(conn):
                    _record_event(
                        conn, source=source, disposition="DUPLICATE",
                        now=now, order_no=applied["order_no"],
                        attempt_id=(
                            attempt["id"] if attempt else applied["attempt_id"]
                        ),
                        out_trade_no=out_trade_no,
                        gateway_trade_no=gateway_trade_no,
                        gateway_status=gateway_status,
                        amount_minor=amount_minor,
                        currency=order["currency"],
                        pid=pid, payload=payload,
                    )
                return ProcessOutcome("DUPLICATE", applied["order_no"])
            # 已有应用事实但身份不一致：绑定冲突，落拒绝事件＋告警，
            # 绝不按重复事件回 success（M-03，与正常入口同一判定）。
            with immediate(conn):
                _record_event(
                    conn, source=source, disposition="REJECTED_CONFLICT",
                    now=now,
                    order_no=order["order_no"] if order else applied["order_no"],
                    attempt_id=attempt["id"] if attempt else None,
                    out_trade_no=out_trade_no,
                    gateway_trade_no=gateway_trade_no,
                    gateway_status=gateway_status,
                    amount_minor=amount_minor,
                    currency=order["currency"] if order else None,
                    pid=pid, payload=payload,
                    rejection_reason="与已应用资金事件身份不一致（并发收敛）",
                )
                _alert_manual_review(
                    conn,
                    order["order_no"] if order else applied["order_no"],
                    "FUNDS_IDENTITY_CONFLICT",
                    {"gateway_trade_no": gateway_trade_no,
                     "bound_order_no": applied["order_no"]},
                    now,
                )
            return ProcessOutcome(
                "REJECTED_CONFLICT",
                order["order_no"] if order else applied["order_no"],
            )
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------- 通知入口


_NOTIFY_REQUIRED = (
    "pid", "trade_no", "out_trade_no", "type", "name", "money",
    "trade_status", "sign", "sign_type",
)


def handle_notify(
    conn: sqlite3.Connection,
    config: PaymentConfig,
    params: dict,
    now: datetime,
) -> tuple[str, ProcessOutcome]:
    """cilipay 异步通知处理（§D 通知处理顺序）。

    返回 (应答原文, 处置)：只有收款事实与处理责任已可靠持久化（或
    重复事件已确认持久化）才返回 'success'；其余一律 'fail'，让网关
    按重试梯度重发，绝不在未落账时确认。
    """
    params = {str(k): str(v) for k, v in params.items()}

    def _reject(disposition: str, reason: str, **kw) -> tuple[str, ProcessOutcome]:
        with immediate(conn):
            _record_event(
                conn, source="NOTIFY", disposition=disposition, now=now,
                payload=params, rejection_reason=reason, **kw,
            )
        return "fail", ProcessOutcome(disposition, kw.get("order_no"))

    missing = [f for f in _NOTIFY_REQUIRED if not params.get(f)]
    if missing:
        return _reject("REJECTED_FORMAT", f"缺字段：{','.join(missing)}",
                       out_trade_no=params.get("out_trade_no") or None,
                       gateway_trade_no=params.get("trade_no") or None,
                       pid=params.get("pid") or None)
    # 验签前的字段形态守卫（M-09）：签名须 32 位十六进制，关键字段
    # 长度设上限；形态不合一律格式拒绝，不进验签/资金路径。
    if not re.fullmatch(r"[0-9a-fA-F]{32}", params["sign"]):
        return _reject("REJECTED_FORMAT", "sign 非 32 位十六进制",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"])
    if (
        len(params["pid"]) > 20
        or len(params["trade_no"]) > 64
        or len(params["out_trade_no"]) > 64
        or len(params["trade_status"]) > 32
        or len(params["type"]) > 16
    ):
        return _reject("REJECTED_FORMAT", "字段长度超限",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"])
    if params["sign_type"] != "MD5":
        return _reject("REJECTED_FORMAT", "sign_type 非 MD5",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"])
    try:
        amount_minor = parse_money(params["money"])
    except ValueError:
        return _reject("REJECTED_FORMAT", "金额不可解析",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"])
    if not verify_sign(params, config.key):
        return _reject("REJECTED_SIGNATURE", "验签失败",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"],
                       amount_minor=amount_minor,
                       gateway_status=params["trade_status"])
    if params["pid"] != config.pid:
        return _reject("REJECTED_PID", "pid 不符",
                       out_trade_no=params["out_trade_no"],
                       gateway_trade_no=params["trade_no"], pid=params["pid"],
                       amount_minor=amount_minor,
                       gateway_status=params["trade_status"])
    if params["trade_status"] != "TRADE_SUCCESS":
        # 合法签名的非成功状态：确认收悉（回 success 防无谓重试），
        # 但不产生任何资金状态推进。
        with immediate(conn):
            _record_event(
                conn, source="NOTIFY", disposition="IGNORED_NOT_SUCCESS",
                now=now, out_trade_no=params["out_trade_no"],
                gateway_trade_no=params["trade_no"],
                gateway_status=params["trade_status"],
                amount_minor=amount_minor, pid=params["pid"],
                payload=params,
            )
        return "success", ProcessOutcome("IGNORED_NOT_SUCCESS", None)

    outcome = _process_paid_event_convergent(
        conn,
        source="NOTIFY",
        out_trade_no=params["out_trade_no"],
        gateway_trade_no=params["trade_no"],
        amount_minor=amount_minor,
        pid=params["pid"],
        gateway_status=params["trade_status"],
        payload=params,
        now=now,
    )
    if outcome.disposition.startswith("APPLIED") or outcome.disposition == "DUPLICATE":
        return "success", outcome
    return "fail", outcome


# ---------------------------------------------------------------- 主动对账


def reconcile_attempt(
    conn: sqlite3.Connection,
    client: CilipayClient,
    attempt_id: str,
    now: datetime,
) -> str:
    """对单个尝试查单并按结果推进（与通知共用资金事件处理函数）。

    返回处置：PAID_APPLIED / PAID_DUPLICATE / PAID_LATE / PAID_DUPLICATE_
    PAYMENT / UNPAID / UNPAID_EXPIRED / QUERY_FAILED / UNKNOWN / SKIPPED。
    查单失败/未知绝不当未付：不释放锁、不关单，只记录并待下轮。
    """
    attempt = get_attempt(conn, attempt_id)
    if attempt is None:
        raise ValueError("支付尝试不存在")
    if attempt["attempt_status"] == "PAID":
        return "SKIPPED"
    order = orders_mod.get_order(conn, attempt["order_no"])
    assert order is not None
    ts = utc_iso(now)
    try:
        result = client.query_order(out_trade_no=attempt["out_trade_no"])
    except GatewayError:
        with immediate(conn):
            conn.execute(
                "UPDATE payment_attempts SET last_query_at=?, updated_at=?, "
                "version=version+1 WHERE id=?",
                (ts, ts, attempt_id),
            )
            _audit(conn, "PAYMENT_QUERY_FAILED", order["order_no"],
                   {"attempt_id": attempt_id}, now)
        return "QUERY_FAILED"
    with immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET last_query_at=?, updated_at=?, "
            "version=version+1 WHERE id=?",
            (ts, ts, attempt_id),
        )
    if not result.ok:
        with immediate(conn):
            _audit(conn, "PAYMENT_QUERY_REJECTED", order["order_no"],
                   {"attempt_id": attempt_id, "msg": result.msg}, now)
        return "QUERY_FAILED"
    if result.paid:
        if (
            result.trade_no is None
            or result.amount_minor is None
            or (result.out_trade_no is not None
                and result.out_trade_no != attempt["out_trade_no"])
        ):
            with immediate(conn):
                _alert_manual_review(
                    conn, order["order_no"], "QUERY_RESPONSE_INCOMPLETE",
                    {"attempt_id": attempt_id,
                     "trade_no": result.trade_no}, now)
            return "UNKNOWN"
        outcome = _process_paid_event_convergent(
            conn,
            source="QUERY",
            out_trade_no=attempt["out_trade_no"],
            gateway_trade_no=result.trade_no,
            amount_minor=result.amount_minor,
            pid=client.config.pid,
            gateway_status="1",
            payload={
                "out_trade_no": attempt["out_trade_no"],
                "trade_no": result.trade_no,
                "status": "1",
                "money": format_money(result.amount_minor),
            },
            now=now,
        )
        return {
            "APPLIED": "PAID_APPLIED",
            "DUPLICATE": "PAID_DUPLICATE",
            "APPLIED_LATE": "PAID_LATE",
            "APPLIED_DUPLICATE_PAYMENT": "PAID_DUPLICATE_PAYMENT",
        }.get(outcome.disposition, outcome.disposition)

    # 网关明确未付。期限未过只记录；期限已过走订单级安全关单裁决
    # （M-06）：本地期限只结束本地支付窗口，不构成资金安全证明——
    # 须全部尝试当场确认未付才关单，且地址/容量不凭查单释放。
    deadline = order.get("payment_deadline")
    if deadline and parse_iso(deadline) <= now:
        if _expire_order_when_fully_unpaid(conn, client, order, now):
            return "UNPAID_EXPIRED"
    return "UNPAID"


def _expire_order_when_fully_unpaid(
    conn: sqlite3.Connection,
    client: CilipayClient,
    order: dict,
    now: datetime,
) -> bool:
    """订单级安全关单（M-06）。

    逐一覆盖全部可能产生收款的尝试：确定失败/从未提交的视为不可
    收款；SUBMITTED/UNKNOWN 必须当场查单确认未付（查单失败、应答
    异常或金额/单号不全一律中止关单）；途中发现已付则按资金事件
    处理并中止关单。全部确认后才把订单转 PAYMENT_EXPIRED，并将
    锁名置 funds_unresolved 资金保护（防过期清扫释放/再售）、容量
    预留保留——迟到付款继续走 LATE_PAYMENT_REVIEW，释放与回收归
    生命周期批次按资金保护政策处置，绝不凭一次未付查询释放。
    """
    order_no = order["order_no"]
    for attempt in list_attempts(conn, order_no):
        status = attempt["attempt_status"]
        if status == "PAID":
            return False
        if status == "FAILED":
            continue
        if status == "CREATED" and not attempt["submitted_at"]:
            continue  # 从未提交：网关无此单，不可能产生收款
        try:
            result = client.query_order(
                out_trade_no=attempt["out_trade_no"]
            )
        except GatewayError:
            return False
        if not result.ok:
            return False
        if result.paid:
            if result.trade_no is None or result.amount_minor is None:
                return False
            _process_paid_event_convergent(
                conn, source="QUERY",
                out_trade_no=attempt["out_trade_no"],
                gateway_trade_no=result.trade_no,
                amount_minor=result.amount_minor,
                pid=client.config.pid, gateway_status="1",
                payload={
                    "out_trade_no": attempt["out_trade_no"],
                    "trade_no": result.trade_no,
                    "status": "1",
                    "money": format_money(result.amount_minor),
                },
                now=now,
            )
            return False  # 已收款：订单已被资金路径推进，不再关单
    ts = utc_iso(now)
    with immediate(conn):
        cur = conn.execute(
            "UPDATE orders SET order_status='PAYMENT_EXPIRED', "
            "updated_at=?, version=version+1 WHERE order_no=? AND "
            "order_status='PENDING_PAYMENT'",
            (ts, order_no),
        )
        if cur.rowcount != 1:
            return False
        _audit(conn, "PAYMENT_EXPIRED_BY_QUERY", order_no,
               {"basis": "ALL_ATTEMPTS_CONFIRMED_UNPAID"}, now)
        claim = claims_mod.get_claim(conn, order["normalized_address"])
        if (
            claim is not None
            and claim["claim_status"] == "ACTIVE"
            and claim["claim_type"] == "CHECKOUT"
        ):
            claims_mod.set_funds_unresolved(
                conn, order["normalized_address"], int(claim["version"]),
                now,
            )
    return True


def _alert_unresolved_once(
    conn: sqlite3.Connection, order_no: str, attempt_id: str, now: datetime
) -> None:
    """过期订单的主动查单窗口（24 小时）结束后，未决资金尝试不得
    静默消失（M-08）：登记一次人工对账责任，后续由人工/生命周期
    批次处置；重复登记不产生新行。"""
    exists = conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type='PAYMENT_MANUAL_REVIEW' "
        "AND subject_ref=? AND detail_json LIKE '%UNRESOLVED_AFTER_WINDOW%'",
        (order_no,),
    ).fetchone()
    if exists:
        return
    with immediate(conn):
        _alert_manual_review(
            conn, order_no, "UNRESOLVED_AFTER_WINDOW",
            {"attempt_id": attempt_id}, now,
        )


def due_reconciliation_attempts(
    conn: sqlite3.Connection, now: datetime, limit: int = 100
) -> list[str]:
    """按契约节奏选出到期应查单的尝试（§D 主动对账＋M-08 完整性）：
    支付后 15 分钟内未确认每 30–60 秒；期限届满必查一次；其后每小时。
    覆盖全部未决资金尝试（SUBMITTED/UNKNOWN，含下单意图已落账的
    崩溃遗留），不因订单已完成开户等状态停止核实其他未决付款；
    已过期订单只在期限后 24 小时内继续查单（捕捉迟到付款，覆盖
    网关通知重试梯度），窗口后仍未决的登记人工对账责任。"""
    rows = conn.execute(
        "SELECT a.id, a.created_at, a.last_query_at, o.payment_deadline, "
        "o.order_status, o.order_no FROM payment_attempts a JOIN orders o "
        "ON o.order_no = a.order_no "
        "WHERE a.attempt_status IN ('SUBMITTED', 'UNKNOWN') "
        "ORDER BY a.created_at"
    ).fetchall()
    due: list[str] = []
    for row in rows:
        created = parse_iso(row["created_at"])
        last = parse_iso(row["last_query_at"]) if row["last_query_at"] else None
        deadline = (
            parse_iso(row["payment_deadline"]) if row["payment_deadline"] else None
        )
        if row["order_status"] == "PAYMENT_EXPIRED" and (
            deadline is None or now - deadline > timedelta(hours=24)
        ):
            _alert_unresolved_once(conn, row["order_no"], row["id"], now)
            continue
        if deadline is not None and deadline <= now and (last is None or last < deadline):
            due.append(row["id"])  # 期限届满必查一次
            continue
        interval = (
            EARLY_QUERY_INTERVAL if now - created <= EARLY_WINDOW else HOURLY_INTERVAL
        )
        if last is None or now - last >= interval:
            due.append(row["id"])
        if len(due) >= limit:
            break
    return due


def run_reconciliation(
    conn: sqlite3.Connection,
    client: CilipayClient,
    now: datetime,
    limit: int = 100,
) -> dict[str, int]:
    """执行一轮对账，返回各处置计数（worker/定时任务入口）。"""
    summary: dict[str, int] = {}
    for attempt_id in due_reconciliation_attempts(conn, now, limit):
        outcome = reconcile_attempt(conn, client, attempt_id, now)
        summary[outcome] = summary.get(outcome, 0) + 1
    return summary


def daily_funds_summary(conn: sqlite3.Connection, day_prefix: str) -> dict:
    """每日资金汇总核对（§D＋M-08）：按处置统计当日事件与退款台账，
    并给出明确聚合——真实收款只计已应用资金事件（APPLIED /
    APPLIED_DUPLICATE_PAYMENT / APPLIED_LATE），重复通知金额绝不
    计入收款总额，实际退款只计 SUCCEEDED。"""
    events = conn.execute(
        "SELECT disposition, COUNT(*) AS n, COALESCE(SUM(amount_minor), 0) "
        "AS total FROM payment_events WHERE received_at LIKE ? "
        "GROUP BY disposition",
        (day_prefix + "%",),
    ).fetchall()
    refunds = conn.execute(
        "SELECT refund_status, COUNT(*) AS n, COALESCE(SUM(amount_minor), 0) "
        "AS total FROM refunds WHERE created_at LIKE ? GROUP BY refund_status",
        (day_prefix + "%",),
    ).fetchall()
    event_map = {
        r["disposition"]: {"count": r["n"], "total_minor": r["total"]}
        for r in events
    }
    refund_map = {
        r["refund_status"]: {"count": r["n"], "total_minor": r["total"]}
        for r in refunds
    }
    received_total = sum(
        event_map.get(d, {}).get("total_minor", 0)
        for d in ("APPLIED", "APPLIED_DUPLICATE_PAYMENT", "APPLIED_LATE")
    )
    rejected_count = sum(
        v["count"] for k, v in event_map.items() if k.startswith("REJECTED")
    )
    return {
        "events": event_map,
        "refunds": refund_map,
        "received_total_minor": received_total,
        "duplicate_notice_count": event_map.get("DUPLICATE", {}).get("count", 0),
        "rejected_count": rejected_count,
        "refunded_total_minor": refund_map.get("SUCCEEDED", {}).get(
            "total_minor", 0
        ),
    }


# ---------------------------------------------------------------- 退款链


def new_refund_no() -> str:
    return "RF" + secrets.token_hex(16).upper()


def get_refund(conn: sqlite3.Connection, refund_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM refunds WHERE id=?", (refund_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def list_refunds(conn: sqlite3.Connection, order_no: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM refunds WHERE order_no=? ORDER BY created_at",
        (order_no,),
    ).fetchall()
    return [dict(r) for r in rows]


def _create_refund_row(
    conn: sqlite3.Connection,
    *,
    order: dict,
    kind: str,
    reason_category: str,
    amount_minor: int,
    requested_by: str,
    now: datetime,
    payment_event_id: str | None = None,
    attempt_id: str | None = None,
    out_trade_no: str | None = None,
    gateway_trade_no: str | None = None,
    status: str = "PENDING_REVIEW",
    decision_reason: str | None = None,
    decided_by: str | None = None,
) -> str:
    """落退款台账行（调用方负责事务边界）。"""
    refund_id = uuid.uuid4().hex
    ts = utc_iso(now)
    conn.execute(
        "INSERT INTO refunds (id, order_no, kind, reason_category, "
        "payment_event_id, attempt_id, out_trade_no, gateway_trade_no, "
        "amount_minor, currency, refund_status, out_refund_no, "
        "requested_by, decided_by, decision_reason, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "?, ?)",
        (
            refund_id,
            order["order_no"],
            kind,
            reason_category,
            payment_event_id,
            attempt_id,
            out_trade_no,
            gateway_trade_no,
            amount_minor,
            order["currency"],
            status,
            new_refund_no(),
            requested_by,
            decided_by,
            decision_reason,
            ts,
            ts,
        ),
    )
    _audit(conn, "REFUND_CREATED", order["order_no"],
           {"refund_id": refund_id, "kind": kind,
            "reason_category": reason_category, "amount_minor": amount_minor,
            "status": status}, now)
    return refund_id


def _applied_event_for_order(
    conn: sqlite3.Connection, order_no: str
) -> dict | None:
    """订单的原始已应用资金事件（权益退款的绑定对象，M-05）：退款
    定位一律以资金事件为准，不再按尝试 paid_at 猜测原始交易。"""
    row = conn.execute(
        "SELECT * FROM payment_events WHERE order_no=? AND "
        "disposition='APPLIED' ORDER BY created_at LIMIT 1",
        (order_no,),
    ).fetchone()
    return dict(row) if row is not None else None


def _reserved_entitlement_minor(
    conn: sqlite3.Connection,
    order_no: str,
    exclude_refund_id: str | None = None,
) -> int:
    """权益退款已占用额度（M-05）：已成功＋待审核＋已批准＋执行中＋
    结果未知（MANUAL_REVIEW）全部计入；网关明确失败（FAILED）与
    政策拒绝（REJECTED）不占用。"""
    rows = conn.execute(
        "SELECT id, amount_minor FROM refunds WHERE order_no=? AND "
        "kind='ENTITLEMENT' AND refund_status IN ('PENDING_REVIEW', "
        "'APPROVED', 'EXECUTING', 'MANUAL_REVIEW', 'SUCCEEDED')",
        (order_no,),
    ).fetchall()
    return sum(
        int(r["amount_minor"]) for r in rows if r["id"] != exclude_refund_id
    )


def request_refund(
    conn: sqlite3.Connection,
    *,
    order_no: str,
    amount_minor: int,
    reason_category: str,
    requested_by: str,
    now: datetime,
) -> dict:
    """发起退款（U-04）：必退四类建台账行进待审核；无理由退款按政策
    拒绝（落 REJECTED 台账行留痕，不动订单任何状态）。"""
    if reason_category not in REFUND_CATEGORIES:
        raise ValueError(f"非法退款类别：{reason_category}")
    if amount_minor <= 0:
        raise ValueError("退款金额必须为正")
    order = orders_mod.get_order(conn, order_no)
    if order is None:
        raise ValueError("订单不存在")
    if reason_category == "NO_REASON":
        with immediate(conn):
            refund_id = _create_refund_row(
                conn, order=order, kind="ENTITLEMENT",
                reason_category="NO_REASON", amount_minor=amount_minor,
                requested_by=requested_by, now=now, status="REJECTED",
                decision_reason="U-04 裁决：原则不支持无理由退款",
                decided_by="policy",
            )
        return get_refund(conn, refund_id)  # type: ignore[return-value]
    if reason_category == "DUPLICATE_PAYMENT":
        raise ValueError("重复付款退款由资金事件自动登记，不走人工发起")
    if order["payment_status"] not in ("PAID", "PARTIALLY_REFUNDED", "REFUND_PENDING"):
        raise ValueError("订单无可退的已付资金")
    if reason_category == "NOT_PROVISIONED" and order["fulfillment_status"] == "COMPLETED":
        raise ValueError("订单已开通完成，与未开通退款类别矛盾")
    applied = _applied_event_for_order(conn, order_no)
    if applied is None:
        raise ValueError("订单无已应用的资金事实，不得发起权益退款")
    with immediate(conn):
        # 余额计算与建行同一事务（M-05）：以事务内当前资金事实为准，
        # 并发申请被写锁串行化，累计绝不超额。退款绑定原始 APPLIED
        # 事件（交易号/尝试/商户订单号全取事件原值，不按时间猜测）。
        remaining = order["amount_minor"] - _reserved_entitlement_minor(
            conn, order_no
        )
        if amount_minor > remaining:
            raise ValueError(f"退款金额超过可退余额（{remaining} 分）")
        refund_id = _create_refund_row(
            conn, order=order, kind="ENTITLEMENT",
            reason_category=reason_category, amount_minor=amount_minor,
            requested_by=requested_by, now=now,
            payment_event_id=applied["id"],
            attempt_id=applied["attempt_id"],
            out_trade_no=applied["out_trade_no"],
            gateway_trade_no=applied["gateway_trade_no"],
        )
        conn.execute(
            "UPDATE orders SET refund_status='PENDING', updated_at=?, "
            "version=version+1 WHERE order_no=?",
            (utc_iso(now), order_no),
        )
    return get_refund(conn, refund_id)  # type: ignore[return-value]


def approve_refund(
    conn: sqlite3.Connection,
    refund_id: str,
    decided_by: str,
    now: datetime,
    *,
    decision_reason: str | None = None,
) -> dict:
    """审核通过（PENDING_REVIEW/FAILED/MANUAL_REVIEW 可批）：
    MANUAL_REVIEW 是结果未知退款经明确对账后的重新批准路径。
    批准在事务内按当前资金事实重验余额（M-05：FAILED/MANUAL_REVIEW
    重批不得与已成功/在途退款叠加超额）。权益退款同步推进订单
    资金状态到 REFUND_PENDING（重复付款退款不动订单主状态）。"""
    refund = get_refund(conn, refund_id)
    if refund is None:
        raise ValueError("退款单不存在")
    if refund["refund_status"] not in ("PENDING_REVIEW", "FAILED", "MANUAL_REVIEW"):
        raise ValueError(f"退款单状态 {refund['refund_status']} 不可批准")
    ts = utc_iso(now)
    with immediate(conn):
        if refund["kind"] == "ENTITLEMENT":
            order = orders_mod.get_order(conn, refund["order_no"])
            assert order is not None
            others = _reserved_entitlement_minor(
                conn, refund["order_no"], exclude_refund_id=refund_id
            )
            if others + refund["amount_minor"] > order["amount_minor"]:
                raise ValueError(
                    "重验余额不足：与其他已退/在途退款叠加将超额，拒绝批准"
                )
        conn.execute(
            "UPDATE refunds SET refund_status='APPROVED', decided_by=?, "
            "decision_reason=?, gateway_msg=NULL, updated_at=?, "
            "version=version+1 WHERE id=?",
            (decided_by, decision_reason, ts, refund_id),
        )
        if refund["kind"] == "ENTITLEMENT":
            conn.execute(
                "UPDATE orders SET payment_status='REFUND_PENDING', "
                "refund_status='PENDING', updated_at=?, version=version+1 "
                "WHERE order_no=? AND payment_status IN ('PAID', "
                "'PARTIALLY_REFUNDED', 'REFUND_PENDING')",
                (ts, refund["order_no"]),
            )
        _audit(conn, "REFUND_APPROVED", refund["order_no"],
               {"refund_id": refund_id, "decided_by": decided_by}, now)
    return get_refund(conn, refund_id)  # type: ignore[return-value]


def execute_refund(
    conn: sqlite3.Connection,
    client: CilipayClient,
    refund_id: str,
    now: datetime,
) -> dict:
    """执行退款（调 cilipay act=refund，M-04/M-05）。

    执行权在写事务内以状态＋代次条件原子领取：只有领取者可发起
    远端退款，并发执行最多一次远端请求。领取前再确认额度与原始
    交易绑定仍有效。网关明确失败 → FAILED 留原因（可重批再执行）；
    传输异常/响应不完整 → 结果未知，进 MANUAL_REVIEW 不可自动
    重试（Epay 退款无本地幂等键，重复发出可能二次退款），须经
    明确对账后重新批准才可再执行。网关消息落库前脱敏（M-09）。"""
    refund = get_refund(conn, refund_id)
    if refund is None:
        raise ValueError("退款单不存在")
    if refund["refund_status"] != "APPROVED":
        raise ValueError(f"退款单状态 {refund['refund_status']} 不可执行")
    if not refund["out_trade_no"] and not refund["gateway_trade_no"]:
        raise ValueError("退款单缺原单定位信息")
    ts = utc_iso(now)
    with immediate(conn):
        if refund["kind"] == "ENTITLEMENT":
            order = orders_mod.get_order(conn, refund["order_no"])
            assert order is not None
            if (
                _reserved_entitlement_minor(conn, refund["order_no"])
                > order["amount_minor"]
            ):
                raise ValueError("执行前重验失败：累计退款将超额")
            if refund["payment_event_id"]:
                bound = conn.execute(
                    "SELECT disposition, amount_minor FROM payment_events "
                    "WHERE id=?",
                    (refund["payment_event_id"],),
                ).fetchone()
                if (
                    bound is None
                    or bound["disposition"] != "APPLIED"
                    or refund["amount_minor"] > int(bound["amount_minor"])
                ):
                    raise ValueError("执行前重验失败：原始交易绑定失效")
        cur = conn.execute(
            "UPDATE refunds SET refund_status='EXECUTING', updated_at=?, "
            "version=version+1 WHERE id=? AND refund_status='APPROVED' "
            "AND version=?",
            (ts, refund_id, int(refund["version"])),
        )
        if cur.rowcount != 1:
            raise ValueError("退款执行权已被他人领取或状态已变")
    try:
        result = client.refund(
            out_trade_no=refund["out_trade_no"] or "",
            trade_no=refund["gateway_trade_no"],
            amount_minor=refund["amount_minor"],
        )
    except GatewayError as exc:
        with immediate(conn):
            conn.execute(
                "UPDATE refunds SET refund_status='MANUAL_REVIEW', "
                "gateway_msg=?, updated_at=?, version=version+1 WHERE id=?",
                (
                    _redact(
                        f"退款结果未知：{type(exc).__name__}",
                        client.config.key,
                    ),
                    utc_iso(now),
                    refund_id,
                ),
            )
            _alert_manual_review(
                conn, refund["order_no"], "REFUND_RESULT_UNKNOWN",
                {"refund_id": refund_id,
                 "error": _redact(str(exc), client.config.key)}, now)
        return get_refund(conn, refund_id)  # type: ignore[return-value]

    order = orders_mod.get_order(conn, refund["order_no"])
    assert order is not None
    msg = _redact(result.msg, client.config.key)
    with immediate(conn):
        if result.ok:
            conn.execute(
                "UPDATE refunds SET refund_status='SUCCEEDED', "
                "gateway_msg=?, executed_at=?, updated_at=?, "
                "version=version+1 WHERE id=?",
                (msg, ts, ts, refund_id),
            )
            if refund["kind"] == "ENTITLEMENT":
                succeeded = conn.execute(
                    "SELECT COALESCE(SUM(amount_minor), 0) AS total FROM "
                    "refunds WHERE order_no=? AND kind='ENTITLEMENT' AND "
                    "refund_status='SUCCEEDED'",
                    (refund["order_no"],),
                ).fetchone()["total"]
                open_rows = conn.execute(
                    "SELECT COUNT(*) AS n FROM refunds WHERE order_no=? "
                    "AND kind='ENTITLEMENT' AND refund_status IN "
                    "('PENDING_REVIEW', 'APPROVED', 'EXECUTING')",
                    (refund["order_no"],),
                ).fetchone()["n"]
                if succeeded >= order["amount_minor"]:
                    conn.execute(
                        "UPDATE orders SET payment_status='REFUNDED', "
                        "refund_status='REFUNDED', "
                        "order_status='REFUNDED', updated_at=?, "
                        "version=version+1 WHERE order_no=?",
                        (ts, refund["order_no"]),
                    )
                else:
                    conn.execute(
                        "UPDATE orders SET "
                        "payment_status='PARTIALLY_REFUNDED', "
                        "refund_status=?, updated_at=?, version=version+1 "
                        "WHERE order_no=?",
                        ("PENDING" if open_rows else "REFUNDED", ts,
                         refund["order_no"]),
                    )
            _audit(conn, "REFUND_SUCCEEDED", refund["order_no"],
                   {"refund_id": refund_id,
                    "amount_minor": refund["amount_minor"]}, now)
        else:
            conn.execute(
                "UPDATE refunds SET refund_status='FAILED', "
                "gateway_msg=?, updated_at=?, version=version+1 WHERE id=?",
                (msg, ts, refund_id),
            )
            if refund["kind"] == "ENTITLEMENT":
                conn.execute(
                    "UPDATE orders SET refund_status='FAILED', "
                    "updated_at=?, version=version+1 WHERE order_no=?",
                    (ts, refund["order_no"]),
                )
            _audit(conn, "REFUND_FAILED", refund["order_no"],
                   {"refund_id": refund_id, "msg": result.msg}, now)
    return get_refund(conn, refund_id)  # type: ignore[return-value]
