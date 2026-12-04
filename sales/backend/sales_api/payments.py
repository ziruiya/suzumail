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
import logging
import re
import time
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import capacity as capacity_mod
from . import claims as claims_mod
from . import lifecycle, remote_ops
from . import orders as orders_mod
from . import risk as risk_mod
from . import telegram_notify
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
    not_found: bool = False  # 网关结构化「订单不存在」应答（code=-3）：可信的未创建证明（M-07-R1）


@dataclass
class RefundResult:
    ok: bool  # code=0 才是退款成功（经典协议退款口径）
    msg: str | None


class _UrlKeyRedactionFilter(logging.Filter):
    """HTTP 客户端日志脱敏边界（M-09-R1）：httpx/httpcore 的请求日志
    会打印完整 URL（查单 URL 含 key 参数），本过滤器在日志记录成形
    时把 key= 参数值一律抹除。按日志器名安装、幂等。"""

    _pattern = re.compile(r"([?&]key=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = self._pattern.sub(r"\1***", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_LOG_REDACTION_INSTALLED = False


def _install_log_redaction() -> None:
    """把脱敏过滤器装到日志器与 handler 两层（M-09-R1-R1）：仅装在
    日志器上的 Filter 不作用于子日志器（如 httpcore.connection）
    产生并向祖先传播的记录；装到 root 与 httpx/httpcore 现有
    handler 上，子日志器记录经 handler 输出时同样被脱敏。部署侧
    在创建支付客户端之前配置好 handler 即受保护。"""
    global _LOG_REDACTION_INSTALLED
    if _LOG_REDACTION_INSTALLED:
        return
    flt = _UrlKeyRedactionFilter()
    loggers = [logging.getLogger()] + [
        logging.getLogger(name) for name in ("httpx", "httpcore")
    ]
    for logger in loggers:
        logger.addFilter(flt)
        for handler in logger.handlers:
            handler.addFilter(flt)
    _LOG_REDACTION_INSTALLED = True


class CilipayClient:
    """cilipay 经典协议客户端。transport 可注入（测试用假网关）。

    transport(method, url, params) -> dict（已解析的 JSON 应答）；
    传输异常须抛 GatewayError。默认实现用 httpx，查单 URL 含 key，
    只在内存中拼装；日志边界由 _UrlKeyRedactionFilter 脱敏（M-09-R1），
    异常文本落上层前同样脱敏。
    """

    def __init__(self, config: PaymentConfig, transport=None) -> None:
        self.config = config
        self._transport = transport or self._httpx_transport
        _install_log_redaction()

    def _httpx_transport(self, method: str, url: str, params: dict) -> dict:
        import httpx

        try:
            with httpx.Client(timeout=10.0) as client:
                if method == "GET":
                    resp = client.get(url, params=params)
                else:
                    resp = client.post(url, data=params)
            return resp.json()
        except Exception as exc:  # 传输/解析失败一律归未知，文本先脱敏
            # 不保留原始异常链（from None）：原始异常可能携带含密钥
            # 的请求信息，上层格式化完整异常链时不得外泄（M-09-R1-R1）。
            raise GatewayError(
                _redact(
                    f"网关请求失败：{type(exc).__name__}: {exc}",
                    self.config.key,
                )
                or "网关请求失败"
            ) from None

    def _base(self, path: str) -> str:
        return self.config.api_base.rstrip("/") + "/" + path

    def _call_transport(self, method: str, url: str, params: dict) -> dict:
        """transport 统一出口（M-09-R1-R1＋M-09-R1-R1-R1）：一切
        transport 异常一律经过同一安全转换——包括自定义 transport
        直接抛出的 GatewayError，不得原样透传：其消息文本与原始
        异常链都可能回带含密钥的请求信息。转换后只保留脱敏文本，
        且以 from None 切断异常链，保证最终异常消息与标准完整
        traceback 格式化均不含密钥。"""
        try:
            return self._transport(method, url, params)
        except Exception as exc:
            raise GatewayError(
                _redact(
                    f"网关请求失败：{type(exc).__name__}: {exc}",
                    self.config.key,
                )
                or "网关请求失败"
            ) from None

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
        data = self._call_transport("POST", self._base("mapi.php"), params)
        if not isinstance(data, dict):
            raise GatewayError("mapi 应答不可解析")
        if "code" not in data:
            # 应答不完整（缺 code）：结果未知，绝不当明确失败（M-07-R1）。
            raise GatewayError("mapi 应答缺失 code，结果未知")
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
        data = self._call_transport("GET", self._base("api.php"), params)
        if not isinstance(data, dict):
            raise GatewayError("查单应答不可解析")
        if data.get("code") != 1:
            # code=-3 是网关对「商户订单不存在」的结构化应答（经典
            # 协议口径）：这是可信的未创建证明，与一般业务拒绝分开
            # 标记（M-07-R1，不再靠错误消息子串猜测）。
            return QueryResult(False, False, None, None, None,
                               str(data.get("msg") or ""),
                               not_found=data.get("code") == -3)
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
        data = self._call_transport(
            "POST", self._base("api.php") + "?act=refund", params
        )
        if not isinstance(data, dict):
            raise GatewayError("退款应答不可解析")
        if "code" not in data:
            # 应答不完整（缺 code）：退款结果未知，绝不当明确失败
            #（M-04-R1）——上层按未知进人工复核，不自动重试。
            raise GatewayError("退款应答缺失 code，结果未知")
        code = data.get("code")
        if not isinstance(code, int) or isinstance(code, bool):
            # code 类型非法（如字符串）：无法判定成败，结果未知，
            # 绝不直接归为确定 FAILED（M-04-R1-R1）。
            raise GatewayError("退款应答 code 类型非法，结果未知")
        # 退款成功码是 0，与下单/查单的 1 相反（经典协议逐字口径）。
        if code == 0:
            return RefundResult(True, str(data.get("msg") or ""))
        if code < 0:
            # 协议结构化错误码（负整数，与查单 -3＝商户/订单不存在
            # 同一口径）：网关明确失败（M-04-R1-R1-R1）。
            return RefundResult(False, str(data.get("msg") or ""))
        # 正整数属退款端点未定义码（该端点只定义 0＝成功与负整数
        # ＝结构化错误）：无法判定成败，结果未知进人工复核，
        # 绝不直接归 FAILED（M-04-R1-R1-R1）。
        raise GatewayError("退款应答 code 未定义，结果未知")


# ---------------------------------------------------------------- 支付尝试


#: SUBMITTING 在途超过该时长可收敛回 UNKNOWN 交对账/重提路径
#: 恢复（mapi 超时 10 秒，5 分钟留足余量）。注意：超时只说明执行
#: 权可被重新领取，绝不证明旧执行者已经终止——旧执行者迟到的
#: 发起与回写由执行代次（submit_generation）栅栏拦截
#: （M-07-R1-R1-R1）。但代次栅栏只护本地状态：旧执行者若已通过
#: 栅栏、尚未真正发出 mapi 就被回收，新执行者同号重提会让真实
#: 网关收到两次建单。故被超时回收的尝试一律带远端重提保护
#: （resubmit_guard，M-07-R1-R1-R1-R1 方案 A）：只许查单，须凭
#: 旧执行者终止/隔离证明经 release_resubmit_guard 解除后才许
#: 同号重提。
SUBMITTING_STALE_MINUTES = 5


def recover_stale_submitting(
    conn: sqlite3.Connection,
    now: datetime,
    stale_after_minutes: int = SUBMITTING_STALE_MINUTES,
) -> int:
    """SUBMITTING 崩溃遗留恢复（M-07-R1-R1＋M-07-R1-R1-R1＋
    M-07-R1-R1-R1-R1）：领取下单执行权后在远端调用前/中崩溃的
    尝试，超时后收敛回 UNKNOWN（保留原 out_trade_no），由对账
    查单或重提路径继续处理。超时回收不推定旧执行者已经终止：
    旧执行者的结果回写带 SUBMITTING 状态＋执行代次条件，被回收
    /被他人重新领取后即不生效，其在 mapi 前也会被执行代次栅栏
    拦截。但栅栏护不住「已过栅栏、尚未真正发出 mapi」的迟到
    发起，故回收同时置远端重提保护（resubmit_guard=1）：该尝试
    此后只许查单，凭旧执行者终止/隔离证明经
    release_resubmit_guard 解除后才许同号重提。返回收敛条数。"""
    cutoff = now - timedelta(minutes=stale_after_minutes)
    ts = utc_iso(now)
    with immediate(conn):
        rows = conn.execute(
            "SELECT id, updated_at FROM payment_attempts WHERE "
            "attempt_status='SUBMITTING'",
        ).fetchall()
        recovered = 0
        for row in rows:
            if parse_iso(row["updated_at"]) > cutoff:
                continue
            cur = conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "resubmit_guard=1, "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING'",
                (ts, row["id"]),
            )
            recovered += cur.rowcount
        return recovered


def _claim_submit_execution(
    conn: sqlite3.Connection,
    attempt_id: str,
    from_status: str,
    now: datetime,
    *,
    expected_version: int | None = None,
) -> int | None:
    """领取下单执行权（M-07-R1-R1-R1）：把尝试从 from_status 原子
    转入 SUBMITTING 并递增独立执行代次 submit_generation，返回
    本次执行代次（本次执行的代次凭证）；领取失败（状态/版本已被
    他人推进）返回 None。执行代次独立于 version：查单等普通更新
    推进 version 不误伤执行权。调用方须在 immediate() 事务内
    调用。远端重提保护兜底（M-07-R1-R1-R1-R1）：from_status 为
    UNKNOWN 且尝试带 resubmit_guard 时一律拒绝领取——保护未凭
    证明解除前，任何路径都不得把被超时回收的尝试再次转入
    SUBMITTING 发起 mapi。"""
    if from_status == "UNKNOWN":
        guard_row = conn.execute(
            "SELECT resubmit_guard FROM payment_attempts WHERE id=?",
            (attempt_id,),
        ).fetchone()
        if guard_row is not None and int(guard_row["resubmit_guard"] or 0):
            return None
    ts = utc_iso(now)
    if expected_version is None:
        cur = conn.execute(
            "UPDATE payment_attempts SET attempt_status='SUBMITTING', "
            "submit_generation=submit_generation+1, updated_at=?, "
            "version=version+1 WHERE id=? AND attempt_status=?",
            (ts, attempt_id, from_status),
        )
    else:
        cur = conn.execute(
            "UPDATE payment_attempts SET attempt_status='SUBMITTING', "
            "submit_generation=submit_generation+1, updated_at=?, "
            "version=version+1 WHERE id=? AND attempt_status=? "
            "AND version=?",
            (ts, attempt_id, from_status, expected_version),
        )
    if cur.rowcount != 1:
        return None
    row = conn.execute(
        "SELECT submit_generation FROM payment_attempts WHERE id=?",
        (attempt_id,),
    ).fetchone()
    return int(row["submit_generation"])


def _submit_execution_fence(
    conn: sqlite3.Connection, attempt_id: str, generation: int
) -> bool:
    """mapi 前最后一道执行权栅栏（M-07-R1-R1-R1）：当前仍为
    SUBMITTING 且执行代次仍等于本次领取代次，才允许发起远端
    请求。执行者停顿期间被超时回收且被他人重新领取时，代次
    必然已推进：旧执行者恢复运行先过栅栏、校验失败即绝不发起
    mapi。"""
    row = conn.execute(
        "SELECT attempt_status, submit_generation FROM "
        "payment_attempts WHERE id=?",
        (attempt_id,),
    ).fetchone()
    return bool(
        row
        and row["attempt_status"] == "SUBMITTING"
        and int(row["submit_generation"]) == generation
    )


def release_resubmit_guard(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    operator_id: str,
    executor_termination_evidence_ref: str | None,
    now: datetime,
) -> dict:
    """解除远端重提保护（M-07-R1-R1-R1-R1，方案 A）：被超时回收
    的尝试（resubmit_guard=1）恢复同号重提资格的唯一入口。与
    M-04 重新批准的终止证明硬门同源：必须同时具备旧执行者已
    终止或已可靠隔离的证明引用（如受控人工终止执行进程的处置
    记录）——查单 not_found 只证明网关此刻没有该订单，证明不了
    已过栅栏的旧执行者不会迟到发起。无证明、尝试不存在或尝试
    未带保护时一律拒绝；解除时证明引用/解除人/解除时刻落尝试
    行并写审计事件，事后可查。解除后重提仍走原有执行代次全链
    保护，旧执行者的迟到回写继续被代次条件拦截。"""
    if not (
        executor_termination_evidence_ref
        and executor_termination_evidence_ref.strip()
    ):
        raise ValueError(
            "解除远端重提保护必须具备旧执行者已终止或已可靠隔离"
            "的证明引用（executor_termination_evidence_ref）；仅有"
            "查单未创建不足以解除，尝试继续只许查单"
        )
    ts = utc_iso(now)
    with immediate(conn):
        attempt = get_attempt(conn, attempt_id)
        if attempt is None:
            raise ValueError("支付尝试不存在")
        if not int(attempt["resubmit_guard"] or 0):
            raise ValueError("该尝试未带远端重提保护，无需解除")
        cur = conn.execute(
            "UPDATE payment_attempts SET resubmit_guard=0, "
            "resubmit_guard_evidence_ref=?, "
            "resubmit_guard_released_by=?, "
            "resubmit_guard_released_at=?, updated_at=?, "
            "version=version+1 WHERE id=? AND resubmit_guard=1",
            (
                executor_termination_evidence_ref,
                operator_id,
                ts,
                ts,
                attempt_id,
            ),
        )
        if cur.rowcount != 1:
            raise ValueError("远端重提保护状态已变，解除未生效")
        _audit(
            conn, "PAYMENT_RESUBMIT_GUARD_RELEASED", attempt["order_no"],
            {
                "attempt_id": attempt_id,
                "operator_id": operator_id,
                "executor_termination_evidence_ref": (
                    executor_termination_evidence_ref
                ),
            },
            now,
        )
    return get_attempt(conn, attempt_id)  # type: ignore[return-value]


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
    """建支付尝试（M-07＋M-07-R1：查重与创建在同一写事务内完成）。

    同一尝试永远复用同一 out_trade_no；只有全部旧尝试都确定失败
    （FAILED）才换新号建新尝试并映射回原订单。存在任何未失败的
    尝试（CREATED/SUBMITTED/UNKNOWN）时：同方式复用它、异方式
    直接拒绝——不得靠切换支付方式绕过换号约束。
    """
    if payment_type not in PAYMENT_TYPES:
        raise ValueError(f"非法支付方式：{payment_type}")
    ts = utc_iso(now)
    with immediate(conn):
        order = orders_mod.get_order(conn, order_no)
        if order is None:
            raise ValueError("订单不存在")
        if order["order_type"] == "RENEWAL" and remote_ops.renewal_binding_error(conn, order):
            raise ValueError("续租账户当前不可交付")
        if order["order_status"] != "PENDING_PAYMENT" or order["payment_status"] not in (
            "UNPAID",
            "UNKNOWN",
        ):
            raise ValueError("订单不在待支付状态，不得建支付尝试")
        attempts = list_attempts(conn, order_no)
        for attempt in attempts:
            if attempt["attempt_status"] in (
                "CREATED", "SUBMITTED", "UNKNOWN", "SUBMITTING",
            ):
                if attempt["payment_type"] == payment_type:
                    return attempt
                raise ValueError(
                    "存在未失败的支付尝试，须先确认其资金状态，"
                    "不得切换支付方式换号"
                )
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
    """向网关下单（mapi，M-07＋M-07-R1）。

    - 正式入口执行支付窗口限制：订单须 PENDING_PAYMENT 且未过支付
      期限——包括已 SUBMITTED 的复用返回也先过窗口检查。
    - 下单执行权以独立在途状态 SUBMITTING 原子领取（M-07-R1）：
      CREATED→SUBMITTING 或 UNKNOWN→SUBMITTING（状态＋代次条件）
      的条件更新即领取凭证；领取失败/已在 SUBMITTING 说明已有
      执行者在下单，直接返回现状，绝不并发发起第二次 mapi。
      关闭断言：20 并发提交同一尝试最多一次远端下单。
    - 执行代次全链保护（M-07-R1-R1-R1）：领取时递增并保存独立
      执行代次 submit_generation；mapi 前最后一道栅栏复核执行
      权仍属本次领取；成功/失败/传输异常/资格拦截四种结果回写
      均绑定本次代次——被超时回收并被他人重新领取后，旧执行者
      不得新发起 mapi，其迟到响应也不得覆盖新执行者的状态。
    - UNKNOWN 尝试先查单对账：已付→按资金事件处理（且核对返回
      商户订单号与被查尝试一致）；网关结构化未创建证明
      （not_found）→同号重提；网关已有未付订单→不重提（重提幂等
      性未实证，单纯未付不是重提授权），保持 UNKNOWN 待对账；
      查单不可用→保持 UNKNOWN。
    - 远端重提保护（M-07-R1-R1-R1-R1，方案 A）：被超时回收过的
      尝试带 resubmit_guard——即使查单 not_found 也只许查单，
      不许同号重提；须凭旧执行者终止/隔离证明经
      release_resubmit_guard 解除保护后，才恢复上述重提路径。
    - 发起远端请求前尝试已持久化为 UNKNOWN（下单意图落账，M-08）。
    - 网关明确拒绝 → FAILED；成功但应答不完整 → UNKNOWN；传输
      异常/应答缺 code → UNKNOWN。下单结果写入带状态条件，迟到
      响应不得降级 PAID。
    """
    attempt = get_attempt(conn, attempt_id)
    if attempt is None:
        raise ValueError("支付尝试不存在")
    _started = time.monotonic()  # 下单前复核用：入口时刻＋真实流逝
    if attempt["attempt_status"] in ("PAID", "FAILED"):
        raise ValueError(f"尝试已终态（{attempt['attempt_status']}），不得重提")
    if attempt["attempt_status"] == "SUBMITTING":
        stale = parse_iso(attempt["updated_at"]) <= now - timedelta(
            minutes=SUBMITTING_STALE_MINUTES
        )
        if not stale:
            return attempt  # 已有执行者持有下单权并在下单途中
        # 执行者已终止的遗留（M-07-R1-R1）：原子收敛回 UNKNOWN 并
        # 置远端重提保护（M-07-R1-R1-R1-R1）——不推定旧执行者已
        # 终止，其可能已过栅栏未发请求；以 UNKNOWN 路径继续时只
        # 许查单，凭终止/隔离证明解除保护后才许重提。
        with immediate(conn):
            cur = conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "resubmit_guard=1, "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING' AND version=?",
                (utc_iso(now), attempt_id, int(attempt["version"])),
            )
            if cur.rowcount != 1:
                return get_attempt(conn, attempt_id)  # type: ignore[return-value]
        attempt = get_attempt(conn, attempt_id)  # type: ignore[assignment]
        assert attempt is not None
    order = orders_mod.get_order(conn, attempt["order_no"])
    assert order is not None
    if order["order_status"] != "PENDING_PAYMENT":
        raise ValueError("订单不在待支付状态，不得发起支付")
    deadline = order.get("payment_deadline")
    if deadline and parse_iso(deadline) <= now:
        raise ValueError("支付窗口已关闭，不得发起支付")
    if attempt["attempt_status"] == "SUBMITTED":
        return attempt  # 已下单成功，复用原 out_trade_no 与支付目标
    ts = utc_iso(now)
    exec_generation: int | None = None  # 本次领取的执行代次（M-07-R1-R1-R1）

    if attempt["attempt_status"] == "UNKNOWN":
        # 先对账：绝不带着未决状态盲目重提。
        try:
            probe = client.query_order(out_trade_no=attempt["out_trade_no"])
        except GatewayError:
            return attempt
        if probe.ok and probe.paid:
            if not _query_identity_ok(probe, attempt):
                with immediate(conn):
                    _alert_manual_review(
                        conn, attempt["order_no"],
                        "QUERY_IDENTITY_MISMATCH",
                        {"attempt_id": attempt_id,
                         "returned_out_trade_no": probe.out_trade_no}, now)
                return attempt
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
        if probe.not_found:
            if int(attempt.get("resubmit_guard") or 0):
                # 远端重提保护（M-07-R1-R1-R1-R1，方案 A）：该尝试
                # 曾被超时回收，旧执行者可能已过栅栏、尚未真正发
                # 出请求——查单未创建证明不了它不会迟到发起。
                # 只许查单：保持 UNKNOWN，绝不领取执行权、绝不
                # 发起 mapi；凭旧执行者终止/隔离证明经
                # release_resubmit_guard 解除后才可同号重提。
                with immediate(conn):
                    _audit(conn, "PAYMENT_RESUBMIT_GUARDED",
                           attempt["order_no"],
                           {"attempt_id": attempt_id}, now)
                return attempt
            # 可信未创建证明：领取重提执行权（转 SUBMITTING 在途态，
            # 状态＋代次条件并递增执行代次；他人已领取则返回现状）。
            with immediate(conn):
                exec_generation = _claim_submit_execution(
                    conn, attempt_id, "UNKNOWN", now,
                    expected_version=int(attempt["version"]),
                )
                if exec_generation is None:
                    return get_attempt(conn, attempt_id)  # type: ignore[return-value]
        elif probe.ok:
            # 网关已有该订单且未付：订单在网关侧存活，付款仍可经
            # 原单完成并由通知/对账收口；本地不重提、不换号。
            with immediate(conn):
                _audit(conn, "PAYMENT_UNKNOWN_GATEWAY_ORDER_EXISTS",
                       attempt["order_no"],
                       {"attempt_id": attempt_id}, now)
            return attempt
        else:
            return attempt  # 查单不可用/应答异常：保持 UNKNOWN

    if attempt["attempt_status"] == "CREATED":
        # 下单意图落账＋执行权领取合一：转 SUBMITTING 在途态并
        # 递增执行代次，领取失败即他人已领取（并发提交），返回
        # 现状。
        with immediate(conn):
            exec_generation = _claim_submit_execution(
                conn, attempt_id, "CREATED", now)
            if exec_generation is None:
                return get_attempt(conn, attempt_id)  # type: ignore[return-value]
    assert exec_generation is not None
    # 远端调用前最终复核（M-07-R1-R1＋M-07-R1-R1-R1）：领取执行权
    # /查单对账期间，订单可能已被关单、已付款或支付期限已经
    # 届满，且本执行权可能已被超时回收并被他人重新领取——重新
    # 读取订单与执行代次，并以「入口时刻＋本函数真实流逝时间」
    # 为当前时刻复核支付资格与执行权归属；任一不合格则把在途态
    # （仅限仍属本次代次时）收敛回 UNKNOWN 交对账，绝不发起
    # mapi。
    fresh_order = orders_mod.get_order(conn, attempt["order_no"])
    effective_now = now + timedelta(seconds=time.monotonic() - _started)
    fresh_deadline = (
        fresh_order.get("payment_deadline") if fresh_order else None
    )
    if (
        not _submit_execution_fence(conn, attempt_id, exec_generation)
        or fresh_order is None
        or fresh_order["order_status"] != "PENDING_PAYMENT"
        or (fresh_deadline and parse_iso(fresh_deadline) <= effective_now)
        or (fresh_order["order_type"] == "RENEWAL"
            and remote_ops.renewal_binding_error(conn, fresh_order))
    ):
        with immediate(conn):
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING' AND submit_generation=?",
                (utc_iso(now), attempt_id, exec_generation),
            )
            _audit(conn, "PAYMENT_SUBMIT_FENCE_BLOCKED",
                   attempt["order_no"], {"attempt_id": attempt_id}, now)
        return get_attempt(conn, attempt_id)  # type: ignore[return-value]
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
            # 传输未知：在途态收敛回 UNKNOWN 交对账接管（仅限仍属
            # 本次执行代次时，他人状态不覆盖）。
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING' AND submit_generation=?",
                (utc_iso(now), attempt_id, exec_generation),
            )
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
                "AND attempt_status='SUBMITTING' AND submit_generation=?",
                (result.trade_no, result.pay_kind, result.pay_target, ts, ts,
                 attempt_id, exec_generation),
            )
        elif result.incomplete:
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='UNKNOWN', "
                "gateway_trade_no=COALESCE(?, gateway_trade_no), "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING' AND submit_generation=?",
                (result.trade_no, ts, attempt_id, exec_generation),
            )
            _audit(conn, "PAYMENT_SUBMIT_INCOMPLETE", attempt["order_no"],
                   {"attempt_id": attempt_id,
                    "msg": _redact(result.msg, client.config.key)}, now)
        else:
            conn.execute(
                "UPDATE payment_attempts SET attempt_status='FAILED', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "attempt_status='SUBMITTING' AND submit_generation=?",
                (ts, attempt_id, exec_generation),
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


def _enqueue_ops_manual_review(
    conn: sqlite3.Connection, order: dict, reason: str, now: datetime
) -> None:
    """E3 运营通知入队（SALES-07，与业务落定同事务；幂等去重在
    telegram_notify 内以 (订单, 事件) 确定性 id 保证）。"""
    telegram_notify.enqueue_ops_event(
        conn,
        event=telegram_notify.EVENT_MANUAL_REVIEW,
        order_no=order["order_no"],
        address_local=order["normalized_address"],
        at=now,
        reason=reason,
    )


def _review_undeliverable_renewal(conn, order, now):
    reason = remote_ops.renewal_binding_error(conn, order)
    if not reason:
        return False
    orders_mod.set_fulfillment(conn, order["order_no"], "MANUAL_REVIEW", now)
    _audit(conn, "RENEWAL_PAID_UNDELIVERABLE", order["order_no"], {"reason": reason}, now)
    _enqueue_ops_manual_review(conn, order, f"RENEWAL_UNDELIVERABLE:{reason}", now)
    return True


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

    # 迟到付款：订单已过期/取消（锁可能已释放），或支付期限已经
    # 届满（M-06-R1：不以对账任务是否已把订单扫成 PAYMENT_EXPIRED
    # 为唯一判断，期限届满后的收款一律按迟到口径）→ 钱落账进迟到
    # 复核，绝不抢占可能已再售的地址、绝不自动开户
    #（§D LATE_PAYMENT_REVIEW）。
    _deadline = order.get("payment_deadline")
    _past_deadline = bool(
        _deadline and parse_iso(_deadline) <= now
    )
    if order["order_status"] in ("PAYMENT_EXPIRED", "CANCELLED") or (
        order["order_status"] == "PENDING_PAYMENT" and _past_deadline
    ):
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
            if order["order_type"] == "RENEWAL":
                _review_undeliverable_renewal(conn, order, now)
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
    # E1 运营通知（SALES-07）：payment_status 落 PAID 的同一事务入队，
    # 仅已应用事件到达此处（重复/冲突/迟到分支各自返回，不重复入队）。
    telegram_notify.enqueue_ops_event(
        conn,
        event=telegram_notify.EVENT_PAID,
        order_no=order_no,
        address_local=order["normalized_address"],
        at=now,
        amount_minor=int(order["amount_minor"]),
        duration_months=int(order["duration_months"]),
    )
    if order["order_type"] == "RENEWAL":
        if not _review_undeliverable_renewal(conn, order, now):
            lifecycle.enqueue_renewal(conn, order_no, now)
        return ProcessOutcome("APPLIED", order_no)
    # R3 / M-03-R2：权益授予环节的恢复邮箱上限复核（本事务内）。
    # 超过 payment_deadline 的 UNKNOWN 订单已从预留计数中移除，
    # 其付款随后确认时名额可能已被其他账户占满——授予前按当前
    # 占用复核（mark_paid 已落，本单计入 PAID 待开通）：超限则
    # 钱照常落账（上方事件与 mark_paid 不回滚、真实收款不丢
    # 弃），但不做归属交接、不入队开户，订单进人工复核，后续
    # 走既有人工/迟到退款处置链（request_late_payment_refund /
    # request_refund），绝不静默突破上限直接授予。
    _rid = order.get("recovery_identity_id")
    if _rid:
        _used = risk_mod.count_recovery_accounts(conn, _rid, now)
        _limit = risk_mod.get_limit(conn, "risk_recovery_max_accounts")
        if _used > _limit:
            orders_mod.set_fulfillment(conn, order_no, "MANUAL_REVIEW", now)
            _alert_manual_review(
                conn, order_no, "RECOVERY_CAP_EXCEEDED_AT_GRANT",
                {"recovery_used": _used, "recovery_limit": _limit},
                now)
            _enqueue_ops_manual_review(
                conn, order, "RECOVERY_CAP_EXCEEDED_AT_GRANT", now)
            return ProcessOutcome("APPLIED", order_no)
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
        _enqueue_ops_manual_review(
            conn, order,
            "PAID_HANDOVER_MISMATCH:" + ",".join(sorted(handover_detail)),
            now,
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


def _query_identity_ok(result: QueryResult, attempt: dict) -> bool:
    """查单成功应答的商户订单身份核验（M-06-R1-R1）：无论已付还是
    未付，应答必须携带与被查尝试一致的 out_trade_no；缺失或不符
    的应答既不能应用资金事实，也不能作为关单证据。"""
    return (
        result.out_trade_no is not None
        and result.out_trade_no == attempt["out_trade_no"]
    )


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
                   {"attempt_id": attempt_id,
                    "msg": _redact(result.msg, client.config.key)}, now)
        return "QUERY_FAILED"
    if result.paid:
        if (
            result.trade_no is None
            or result.amount_minor is None
            or not _query_identity_ok(result, attempt)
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

    if not _query_identity_ok(result, attempt):
        # 未付应答的身份同样必须核验：异单号的未付结果不能作为
        # 本尝试未付的证据（M-06-R1-R1）。
        with immediate(conn):
            _alert_manual_review(
                conn, order["order_no"], "QUERY_IDENTITY_MISMATCH",
                {"attempt_id": attempt_id,
                 "returned_out_trade_no": result.out_trade_no}, now)
        return "UNKNOWN"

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
    """订单级安全关单（M-06＋M-06-R1）。

    逐一覆盖全部可能产生收款的尝试：确定失败/从未提交的视为不可
    收款；SUBMITTED/UNKNOWN 必须当场查单确认未付（查单失败、应答
    异常、金额/单号不全或返回单号与被查尝试不一致一律中止关单）；
    途中发现已付则按资金事件处理并中止关单。查询开始先拍尝试
    集合快照，关单事务内重新读取并逐项比对——查询期间尝试集合
    或关键状态已变化（新尝试出现、状态迁移）则证据失效、中止
    关单待下轮重新对账。全部确认后才把订单转 PAYMENT_EXPIRED，
    并将属于本订单的锁名置 funds_unresolved 资金保护（防过期清扫
    释放/再售）、容量预留保留；锁名缺失/不属于本订单/保护写入
    失败时登记明确人工处理责任。迟到付款继续走 LATE_PAYMENT_
    REVIEW，释放与回收归生命周期批次，绝不凭未付查询释放。
    """
    order_no = order["order_no"]
    attempts = list_attempts(conn, order_no)
    # 快照含执行代次（version）：状态往返（UNKNOWN→SUBMITTING→
    # UNKNOWN）也会推进代次，旧证据不得凭状态相同蒙混通过。
    snapshot = {
        a["id"]: (a["attempt_status"], a["out_trade_no"],
                  a["submitted_at"], a["version"])
        for a in attempts
    }
    for attempt in attempts:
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
        if not _query_identity_ok(result, attempt):
            return False  # 身份缺失/不符：已付未付都不能作证据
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
        # 证据新鲜度复核：尝试集合/关键状态/代次与快照不一致 → 中止。
        current = {
            a["id"]: (a["attempt_status"], a["out_trade_no"],
                      a["submitted_at"], a["version"])
            for a in list_attempts(conn, order_no)
        }
        if current != snapshot:
            _audit(conn, "PAYMENT_EXPIRE_ABORTED_STALE_EVIDENCE",
                   order_no, {"basis": "ATTEMPT_SET_CHANGED"}, now)
            return False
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
            claim is None
            or claim.get("order_id") != order_no
            or claim["claim_status"] != "ACTIVE"
            or claim["claim_type"] != "CHECKOUT"
        ):
            # 锁名缺失或不属于本订单：不动他人锁名，留人工责任。
            _alert_manual_review(
                conn, order_no, "FUNDS_PROTECTION_CLAIM_MISMATCH",
                {"normalized_address": order["normalized_address"]},
                now,
            )
        elif not claims_mod.set_funds_unresolved(
            conn, order["normalized_address"], int(claim["version"]), now,
        ):
            _alert_manual_review(
                conn, order_no, "FUNDS_PROTECTION_FAILED",
                {"normalized_address": order["normalized_address"]},
                now,
            )
    return True


def _alert_unresolved_once(
    conn: sqlite3.Connection, order_no: str, attempt_id: str, now: datetime
) -> None:
    """过期订单的主动查单窗口（24 小时）结束后，未决资金尝试不得
    静默消失（M-08＋M-08-R1＋M-08-R1-R1）：人工处理责任按支付尝试
    逐个登记；已有责任的查询、attempt_id 判定与告警插入在同一个
    写事务内完成（真原子去重：并发对账任务被写锁串行化，后到者
    在事务内必然读到先到者的责任行）。"""
    with immediate(conn):
        rows = conn.execute(
            "SELECT detail_json FROM audit_events WHERE "
            "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=?",
            (order_no,),
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except ValueError:
                continue
            if (
                detail.get("kind") == "UNRESOLVED_AFTER_WINDOW"
                and detail.get("attempt_id") == attempt_id
            ):
                return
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
        "WHERE a.attempt_status IN ('SUBMITTED', 'UNKNOWN', 'SUBMITTING') "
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
    """执行一轮对账，返回各处置计数（worker/定时任务入口）。
    先收敛 EXECUTING 崩溃遗留退款（M-04-R1），再逐尝试查单。"""
    summary: dict[str, int] = {}
    stale = recover_stale_executing(conn, now)
    if stale:
        summary["REFUND_EXECUTING_RECOVERED"] = stale
    stale_sub = recover_stale_submitting(conn, now)
    if stale_sub:
        summary["SUBMITTING_RECOVERED"] = stale_sub
    for attempt_id in due_reconciliation_attempts(conn, now, limit):
        outcome = reconcile_attempt(conn, client, attempt_id, now)
        summary[outcome] = summary.get(outcome, 0) + 1
    return summary


def daily_funds_summary(conn: sqlite3.Connection, day_prefix: str) -> dict:
    """每日资金汇总核对（§D＋M-08＋M-08-R1）：按处置统计当日事件
    与退款台账，并给出明确聚合——真实收款只计已应用资金事件
    （APPLIED / APPLIED_DUPLICATE_PAYMENT / APPLIED_LATE），重复
    通知金额绝不计入收款总额；实际退款按退款成功执行时间
    （executed_at）归属统计，与按申请日期统计的退款申请量分开，
    两者不得混用（12 月 2 日申请、3 日执行成功的退款计入 3 日
    实际退款、计入 2 日申请量）。"""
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
    executed = conn.execute(
        "SELECT COALESCE(SUM(amount_minor), 0) AS total, COUNT(*) AS n "
        "FROM refunds WHERE refund_status='SUCCEEDED' AND "
        "executed_at LIKE ?",
        (day_prefix + "%",),
    ).fetchone()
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
        "refunded_total_minor": int(executed["total"]),
        "refunded_count": int(executed["n"]),
        "refund_requests_count": sum(v["count"] for v in refund_map.values()),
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


def _event_for_order(
    conn: sqlite3.Connection, order_no: str, disposition: str
) -> dict | None:
    """订单指定处置的最早一笔已应用资金事件（退款绑定对象，M-05）：
    退款定位一律以资金事件为准，不按尝试 paid_at 猜测原始交易。"""
    row = conn.execute(
        "SELECT * FROM payment_events WHERE order_no=? AND "
        "disposition=? ORDER BY created_at LIMIT 1",
        (order_no, disposition),
    ).fetchone()
    return dict(row) if row is not None else None


def _applied_event_for_order(
    conn: sqlite3.Connection, order_no: str
) -> dict | None:
    return _event_for_order(conn, order_no, "APPLIED")


#: 占用退款额度的状态：已成功＋待审核＋已批准＋执行中＋结果未知。
_REFUND_OCCUPYING = (
    "PENDING_REVIEW", "APPROVED", "EXECUTING", "MANUAL_REVIEW", "SUCCEEDED",
)


def _event_occupied_minor(
    conn: sqlite3.Connection,
    payment_event_id: str,
    exclude_refund_id: str | None = None,
) -> int:
    """逐笔真实收款的已占用退款额度（M-05-R1）：按退款行绑定的
    资金事件聚合——已成功＋待审核＋已批准＋执行中＋结果未知
    （MANUAL_REVIEW）全部计入；网关明确失败（FAILED）与政策拒绝
    （REJECTED）不占用。累计退款绝不超该笔收款金额。"""
    rows = conn.execute(
        "SELECT id, amount_minor FROM refunds WHERE payment_event_id=? "
        "AND refund_status IN ('PENDING_REVIEW', 'APPROVED', "
        "'EXECUTING', 'MANUAL_REVIEW', 'SUCCEEDED')",
        (payment_event_id,),
    ).fetchall()
    return sum(
        int(r["amount_minor"]) for r in rows if r["id"] != exclude_refund_id
    )


def _verify_refund_binding(
    conn: sqlite3.Connection, refund: dict
) -> dict:
    """退款行与原始资金事件的完整身份核验（M-05-R1）：两类退款都
    强制绑定具体真实收款事件，逐字段核对 order/attempt/商户单号/
    平台交易号/币种与已应用处置；任一不符或绑定缺失即抛错——
    目标交易号被替换、引用其他资金事件时绝不发起远端请求。
    返回核验通过的资金事件。"""
    event_id = refund.get("payment_event_id")
    if not event_id:
        raise ValueError("退款单未绑定资金事件，禁止执行")
    event = conn.execute(
        "SELECT * FROM payment_events WHERE id=?", (event_id,)
    ).fetchone()
    if event is None:
        raise ValueError("退款绑定的资金事件不存在")
    event = dict(event)
    checks = (
        ("order_no", event["order_no"], refund["order_no"]),
        ("attempt_id", event["attempt_id"], refund["attempt_id"]),
        ("out_trade_no", event["out_trade_no"], refund["out_trade_no"]),
        ("gateway_trade_no", event["gateway_trade_no"],
         refund["gateway_trade_no"]),
        ("currency", event["currency"], refund["currency"]),
    )
    for field, expected, actual in checks:
        if expected != actual:
            raise ValueError(f"退款绑定身份不符（{field}），禁止执行")
    if event["disposition"] not in (
        "APPLIED", "APPLIED_DUPLICATE_PAYMENT", "APPLIED_LATE",
    ):
        raise ValueError("退款绑定的资金事件不是已应用收款，禁止执行")
    occupied = _event_occupied_minor(
        conn, event_id, exclude_refund_id=refund["id"]
    )
    if occupied + int(refund["amount_minor"]) > int(event["amount_minor"]):
        raise ValueError("累计退款将超该笔真实收款金额，禁止执行")
    return event


def request_refund(
    conn: sqlite3.Connection,
    *,
    order_no: str,
    amount_minor: int,
    reason_category: str,
    requested_by: str,
    now: datetime,
) -> dict:
    """发起权益退款（U-04＋M-05-R1）：必退四类建台账行进待审核；
    无理由退款按政策拒绝（落 REJECTED 台账行留痕，不动订单任何
    状态）。全程在写事务内重新读取订单与退款资格，余额按绑定的
    原始 APPLIED 事件逐笔计算（该笔收款金额－已占用额度）。"""
    if reason_category not in REFUND_CATEGORIES:
        raise ValueError(f"非法退款类别：{reason_category}")
    if amount_minor <= 0:
        raise ValueError("退款金额必须为正")
    with immediate(conn):
        order = orders_mod.get_order(conn, order_no)
        if order is None:
            raise ValueError("订单不存在")
        if reason_category == "NO_REASON":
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
        remaining = int(applied["amount_minor"]) - _event_occupied_minor(
            conn, applied["id"]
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


def request_late_payment_refund(
    conn: sqlite3.Connection,
    *,
    order_no: str,
    payment_event_id: str,
    amount_minor: int,
    requested_by: str,
    now: datetime,
) -> dict:
    """迟到付款补偿入口（M-05-R1）：真实收款已按 APPLIED_LATE 落账
    的资金有正式退款路径——绑定该笔迟到收款事件、kind 独立记
    LATE_PAYMENT，不误认为普通已交付权益；余额按该笔事件逐笔
    计算，仍走审核→执行同一条退款链与 U-04 留痕口径。"""
    if amount_minor <= 0:
        raise ValueError("退款金额必须为正")
    with immediate(conn):
        order = orders_mod.get_order(conn, order_no)
        if order is None:
            raise ValueError("订单不存在")
        event = conn.execute(
            "SELECT * FROM payment_events WHERE id=?", (payment_event_id,)
        ).fetchone()
        if event is None or event["order_no"] != order_no:
            raise ValueError("迟到收款事件不存在或不属于该订单")
        if event["disposition"] != "APPLIED_LATE":
            raise ValueError("指定事件不是迟到收款（APPLIED_LATE）")
        remaining = int(event["amount_minor"]) - _event_occupied_minor(
            conn, payment_event_id
        )
        if amount_minor > remaining:
            raise ValueError(f"退款金额超过可退余额（{remaining} 分）")
        refund_id = _create_refund_row(
            conn, order=order, kind="LATE_PAYMENT",
            reason_category="LATE_PAYMENT", amount_minor=amount_minor,
            requested_by=requested_by, now=now,
            payment_event_id=event["id"],
            attempt_id=event["attempt_id"],
            out_trade_no=event["out_trade_no"],
            gateway_trade_no=event["gateway_trade_no"],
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
    """审核通过（仅 PENDING_REVIEW/FAILED，M-04-R1＋M-05-R1）。

    MANUAL_REVIEW（结果未知）绝不经普通批准入口重新获得执行权——
    只能经 adjudicate_refund 的对账裁决（已退款→收敛 SUCCEEDED；
    明确未退款→才重新批准；仍未知→继续保护）。批准全程在写事务
    内读取当前状态，按绑定资金事件逐笔重验余额与完整身份，状态
    更新带状态＋代次条件（迟到批准不得覆盖已收敛的结果）。权益
    退款同步推进订单资金状态到 REFUND_PENDING（其余 kind 不动
    订单主状态）。"""
    ts = utc_iso(now)
    with immediate(conn):
        refund = get_refund(conn, refund_id)
        if refund is None:
            raise ValueError("退款单不存在")
        if refund["refund_status"] == "MANUAL_REVIEW":
            raise ValueError(
                "结果未知的退款须先经对账裁决（adjudicate_refund），"
                "不得经普通批准重新执行"
            )
        if refund["refund_status"] not in ("PENDING_REVIEW", "FAILED"):
            raise ValueError(f"退款单状态 {refund['refund_status']} 不可批准")
        _verify_refund_binding(conn, refund)
        cur = conn.execute(
            "UPDATE refunds SET refund_status='APPROVED', decided_by=?, "
            "decision_reason=?, gateway_msg=NULL, updated_at=?, "
            "version=version+1 WHERE id=? AND refund_status=? AND "
            "version=?",
            (decided_by, decision_reason, ts, refund_id,
             refund["refund_status"], int(refund["version"])),
        )
        if cur.rowcount != 1:
            raise ValueError("退款单状态已变，批准未生效")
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


def _rollup_entitlement_success(
    conn: sqlite3.Connection, refund: dict, ts: str
) -> None:
    """权益退款成功后的订单资金状态卷积（执行成功与对账裁决确认
    已退款共用同一口径）。调用方负责事务边界。"""
    if refund["kind"] != "ENTITLEMENT":
        return
    order = orders_mod.get_order(conn, refund["order_no"])
    assert order is not None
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
            "refund_status='REFUNDED', order_status='REFUNDED', "
            "updated_at=?, version=version+1 WHERE order_no=?",
            (ts, refund["order_no"]),
        )
    else:
        conn.execute(
            "UPDATE orders SET payment_status='PARTIALLY_REFUNDED', "
            "refund_status=?, updated_at=?, version=version+1 "
            "WHERE order_no=?",
            ("PENDING" if open_rows else "REFUNDED", ts,
             refund["order_no"]),
        )
    # E4 运营通知（SALES-07；R2/M-07 身份下沉）：以**本笔退款单**
    # 为通知身份（event_ref=refund_id），逐笔落定逐笔通知——金额
    # ＝本笔实退，partial＝本笔落定后订单是否尚未全额退完。R1 的
    # (订单, 事件) 级去重会吞掉后续笔的通知（尤其使订单全额退完
    # 的最终笔），且部分退款要等全部落定才报、语义含糊，一并改掉。
    telegram_notify.enqueue_ops_event(
        conn,
        event=telegram_notify.EVENT_REFUNDED,
        order_no=refund["order_no"],
        address_local=order["normalized_address"],
        at=parse_iso(ts),
        amount_minor=int(refund["amount_minor"]),
        partial=succeeded < order["amount_minor"],
        event_ref=refund["id"],
    )


def _claim_refund_execution(
    conn: sqlite3.Connection, refund: dict, now: datetime
) -> int:
    """领取退款执行权（绑定核验＋状态/代次 CAS，原子）；返回领取
    代次（本次执行的代次凭证）。"""
    with immediate(conn):
        _verify_refund_binding(conn, refund)
        cur = conn.execute(
            "UPDATE refunds SET refund_status='EXECUTING', updated_at=?, "
            "version=version+1 WHERE id=? AND refund_status='APPROVED' "
            "AND version=?",
            (utc_iso(now), refund["id"], int(refund["version"])),
        )
        if cur.rowcount != 1:
            raise ValueError("退款执行权已被他人领取或状态已变")
    return int(refund["version"]) + 1


def _refund_execution_fence(
    conn: sqlite3.Connection, refund_id: str, claimed_version: int
) -> bool:
    """远端退款调用前最后一道执行权栅栏（M-04-R1-R1）：当前状态
    仍为 EXECUTING 且代次仍等于领取代次，才允许发起远端请求。
    执行者长时间停顿期间，若退款已被超时回收→对账裁决→重新
    批准并被他人领取，代次必然已推进：旧执行者恢复运行先过
    栅栏、校验失败即绝不发起第二次远端退款。注意栅栏只能拦住
    尚未通过检查的执行者：已经通过栅栏、停顿在远端调用之前的
    执行者靠对账裁决的旧执行者终止证明硬门处置（重新批准前
    必须证明其已终止或已可靠隔离，M-04-R1-R1-R1），不靠超时
    推定。"""
    row = conn.execute(
        "SELECT refund_status, version FROM refunds WHERE id=?",
        (refund_id,),
    ).fetchone()
    return bool(
        row
        and row["refund_status"] == "EXECUTING"
        and int(row["version"]) == claimed_version
    )


def execute_refund(
    conn: sqlite3.Connection,
    client: CilipayClient,
    refund_id: str,
    now: datetime,
) -> dict:
    """执行退款（调 cilipay act=refund，M-04/M-05＋R1 收紧）。

    执行权在写事务内以状态＋代次条件原子领取，领取到的代次即本
    次执行的代次凭证：结果回写一律带 EXECUTING＋代次条件，代次
    已被他人收敛（如对账裁决确认）时绝不覆盖。领取前按绑定资金
    事件做完整身份核验与逐笔余额重验（M-05-R1，两类退款同等）；
    绑定缺失/身份不符直接拒绝、远端零请求。网关明确失败 →
    FAILED 留原因（可重批再执行）；传输异常/应答缺 code → 结果
    未知，进 MANUAL_REVIEW 不可自动重试，只能经对账裁决收敛。
    网关消息与审计落库前一律脱敏（M-09/M-09-R1）。"""
    refund = get_refund(conn, refund_id)
    if refund is None:
        raise ValueError("退款单不存在")
    if refund["refund_status"] != "APPROVED":
        raise ValueError(f"退款单状态 {refund['refund_status']} 不可执行")
    ts = utc_iso(now)
    claimed_version = _claim_refund_execution(conn, refund, now)
    if not _refund_execution_fence(conn, refund_id, claimed_version):
        # 领取与发起之间执行权已被收敛（回收/裁决/他人领取）：
        # 绝不发起远端退款，返回现状。
        return get_refund(conn, refund_id)  # type: ignore[return-value]
    try:
        result = client.refund(
            out_trade_no=refund["out_trade_no"] or "",
            trade_no=refund["gateway_trade_no"],
            amount_minor=refund["amount_minor"],
        )
    except GatewayError as exc:
        with immediate(conn):
            cur = conn.execute(
                "UPDATE refunds SET refund_status='MANUAL_REVIEW', "
                "gateway_msg=?, updated_at=?, version=version+1 "
                "WHERE id=? AND refund_status='EXECUTING' AND version=?",
                (
                    _redact(
                        f"退款结果未知：{type(exc).__name__}",
                        client.config.key,
                    ),
                    utc_iso(now),
                    refund_id,
                    claimed_version,
                ),
            )
            if cur.rowcount == 1:
                _alert_manual_review(
                    conn, refund["order_no"], "REFUND_RESULT_UNKNOWN",
                    {"refund_id": refund_id,
                     "error": _redact(str(exc), client.config.key)}, now)
                _order = orders_mod.get_order(conn, refund["order_no"])
                if _order is not None:
                    _enqueue_ops_manual_review(
                        conn, _order, "REFUND_RESULT_UNKNOWN", now)
        return get_refund(conn, refund_id)  # type: ignore[return-value]

    msg = _redact(result.msg, client.config.key)
    with immediate(conn):
        if result.ok:
            cur = conn.execute(
                "UPDATE refunds SET refund_status='SUCCEEDED', "
                "gateway_msg=?, executed_at=?, updated_at=?, "
                "version=version+1 WHERE id=? AND "
                "refund_status='EXECUTING' AND version=?",
                (msg, ts, ts, refund_id, claimed_version),
            )
            if cur.rowcount != 1:
                _audit(conn, "REFUND_RESULT_SUPERSEDED",
                       refund["order_no"],
                       {"refund_id": refund_id}, now)
                return get_refund(conn, refund_id)  # type: ignore[return-value]
            _rollup_entitlement_success(conn, refund, ts)
            _audit(conn, "REFUND_SUCCEEDED", refund["order_no"],
                   {"refund_id": refund_id,
                    "amount_minor": refund["amount_minor"]}, now)
        else:
            cur = conn.execute(
                "UPDATE refunds SET refund_status='FAILED', "
                "gateway_msg=?, updated_at=?, version=version+1 "
                "WHERE id=? AND refund_status='EXECUTING' AND version=?",
                (msg, ts, refund_id, claimed_version),
            )
            if cur.rowcount != 1:
                _audit(conn, "REFUND_RESULT_SUPERSEDED",
                       refund["order_no"],
                       {"refund_id": refund_id}, now)
                return get_refund(conn, refund_id)  # type: ignore[return-value]
            if refund["kind"] == "ENTITLEMENT":
                conn.execute(
                    "UPDATE orders SET refund_status='FAILED', "
                    "updated_at=?, version=version+1 WHERE order_no=?",
                    (ts, refund["order_no"]),
                )
            _audit(conn, "REFUND_FAILED", refund["order_no"],
                   {"refund_id": refund_id, "msg": msg}, now)
    return get_refund(conn, refund_id)  # type: ignore[return-value]


def adjudicate_refund(
    conn: sqlite3.Connection,
    refund_id: str,
    *,
    outcome: str,
    evidence_ref: str,
    operator_id: str,
    now: datetime,
    note: str | None = None,
    executor_termination_evidence_ref: str | None = None,
) -> dict:
    """退款对账裁决（M-04-R1＋M-04-R1-R1-R1）：结果未知退款
    （MANUAL_REVIEW）的唯一收敛入口。裁决本身持久化落账（结论＋
    证据引用＋操作员，见 refund_adjudications 表）：
    CONFIRMED_REFUNDED → 收敛为 SUCCEEDED（按已退款卷积订单
    状态）；CONFIRMED_NOT_REFUNDED → 重新批准（此后才可再次
    执行）；STILL_UNKNOWN → 保持保护。网关不提供退款查询接口，
    核实走受控人工证据（网关后台记录等），本原语只负责把结论
    变成不可绕过的持久化状态迁移。

    重新批准的额外硬门（M-04-R1-R1-R1）：CONFIRMED_NOT_REFUNDED
    除网关未退款证据外，必须同时具备旧执行者已终止或已可靠
    隔离的证明引用（executor_termination_evidence_ref，如受控
    人工终止执行进程的处置记录）——数据库栅栏拦不住已经通过
    栅栏、正停顿在远端调用之前的旧执行者；仅凭网关当前未退款
    不能证明它不会恢复后重复退款。无此证明时拒绝裁决，退款单
    继续 MANUAL_REVIEW，禁止重新执行。"""
    if outcome not in (
        "CONFIRMED_REFUNDED", "CONFIRMED_NOT_REFUNDED", "STILL_UNKNOWN",
    ):
        raise ValueError(f"非法裁决结论：{outcome}")
    if not evidence_ref or not evidence_ref.strip():
        raise ValueError("对账裁决必须附核实证据引用")
    if outcome == "CONFIRMED_NOT_REFUNDED" and not (
        executor_termination_evidence_ref
        and executor_termination_evidence_ref.strip()
    ):
        raise ValueError(
            "确认未退款并重新批准必须同时具备旧执行者已终止或已"
            "可靠隔离的证明引用（executor_termination_evidence_ref）；"
            "仅有网关未退款证据不足以重新批准，退款单继续人工复核"
        )
    ts = utc_iso(now)
    with immediate(conn):
        refund = get_refund(conn, refund_id)
        if refund is None:
            raise ValueError("退款单不存在")
        if refund["refund_status"] != "MANUAL_REVIEW":
            raise ValueError(
                f"退款单状态 {refund['refund_status']} 不在人工复核中，"
                "不适用对账裁决"
            )
        conn.execute(
            "INSERT INTO refund_adjudications (id, refund_id, outcome, "
            "evidence_ref, operator_id, note, "
            "executor_termination_evidence_ref, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, refund_id, outcome, evidence_ref,
             operator_id, note, executor_termination_evidence_ref, ts),
        )
        if outcome == "CONFIRMED_REFUNDED":
            cur = conn.execute(
                "UPDATE refunds SET refund_status='SUCCEEDED', "
                "gateway_msg='对账裁决确认已退款', executed_at=?, "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "refund_status='MANUAL_REVIEW' AND version=?",
                (ts, ts, refund_id, int(refund["version"])),
            )
            if cur.rowcount != 1:
                raise ValueError("退款单状态已变，裁决未生效")
            _rollup_entitlement_success(conn, refund, ts)
        elif outcome == "CONFIRMED_NOT_REFUNDED":
            cur = conn.execute(
                "UPDATE refunds SET refund_status='APPROVED', "
                "decided_by=?, decision_reason='对账裁决确认未退款', "
                "updated_at=?, version=version+1 WHERE id=? AND "
                "refund_status='MANUAL_REVIEW' AND version=?",
                (operator_id, ts, refund_id, int(refund["version"])),
            )
            if cur.rowcount != 1:
                raise ValueError("退款单状态已变，裁决未生效")
        _audit(conn, "REFUND_ADJUDICATED", refund["order_no"],
               {"refund_id": refund_id, "outcome": outcome,
                "operator_id": operator_id,
                "evidence_ref": evidence_ref}, now)
    return get_refund(conn, refund_id)  # type: ignore[return-value]


def list_adjudications(
    conn: sqlite3.Connection, refund_id: str
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM refund_adjudications WHERE refund_id=? "
        "ORDER BY created_at",
        (refund_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def recover_stale_executing(
    conn: sqlite3.Connection,
    now: datetime,
    stale_after_minutes: int = 15,
) -> int:
    """EXECUTING 崩溃遗留收敛（M-04-R1）：执行进程在远端调用后、
    结果落库前崩溃的退款单长期停在 EXECUTING——其结果同样未知，
    超时后一律收敛到 MANUAL_REVIEW 走对账裁决，绝不自动重试。
    返回收敛条数。"""
    cutoff = now - timedelta(minutes=stale_after_minutes)
    ts = utc_iso(now)
    with immediate(conn):
        rows = conn.execute(
            "SELECT id, order_no, updated_at FROM refunds WHERE "
            "refund_status='EXECUTING'",
        ).fetchall()
        recovered = 0
        for row in rows:
            if parse_iso(row["updated_at"]) > cutoff:
                continue
            cur = conn.execute(
                "UPDATE refunds SET refund_status='MANUAL_REVIEW', "
                "gateway_msg='执行进程遗留，结果未知', updated_at=?, "
                "version=version+1 WHERE id=? AND "
                "refund_status='EXECUTING'",
                (ts, row["id"]),
            )
            if cur.rowcount == 1:
                recovered += 1
                _alert_manual_review(
                    conn, row["order_no"], "REFUND_EXECUTING_STALE",
                    {"refund_id": row["id"]}, now)
                _order = orders_mod.get_order(conn, row["order_no"])
                if _order is not None:
                    _enqueue_ops_manual_review(
                        conn, _order, "REFUND_EXECUTING_STALE", now)
        return recovered
