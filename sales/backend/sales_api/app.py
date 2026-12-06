"""FastAPI 应用（契约 §A 部署形态）。

SALES-03 落地支付回调端点 /api/v1/payments/cilipay/notify（§D 回调
口径）：处理成功原样返回字符串 success，其余一律返回 fail 让网关
重试——包括参数集合非法（重复字段/GET-POST 冲突，M-09）与处理
异常（持久化失败绝不回 success，HTTP 入口不裸抛 500）。

SALES-04 落地店面：/api/v1/sales/* 公开业务接口（查名/展示池/
预锁/恢复邮箱验证/建单/支付尝试/订单状态/续租/找回密码）＋前端
静态资源同服务提供。业务编排全在 storefront.py，本层只做协议
适配（会话 Cookie、错误码映射、客户端 IP）。

可选注入（测试环境用，生产装配在 SALES-DEPLOY）：
- gateway_transport：CilipayClient 的传输层（模拟网关注入点）；
- admission_provider(conn, now) -> (DiskProbe, AdmissionInputs)；
- password_changer(principal_id, phc_hash)：改密执行（默认走
  StalwartClient 环境配置）；
- mock_gateway=True 时挂载测试收银台（页面明示「测试网关」，
  生产绝不启用）。
- commerce_gate（DEPLOY R2 / D-M03）：J-02 真金验收通过前的商业
  入口技术硬门，语义见 create_app 内「商业入口硬门」注释；支付
  回调端点永远不受本门影响。
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import capacity as capacity_mod
from . import risk as risk_mod
from . import storefront as sf
from . import verification as verification_mod
from .db import connect, migrate
from .mock_gateway import MockGateway
from .payments import CilipayClient, PaymentConfig, get_attempt_by_out_trade_no, handle_notify

SESSION_COOKIE = "sales_session"

_ERROR_STATUS = {
    sf.ERR_INVALID_NAME: 400,
    sf.ERR_PASSWORD_POLICY: 400,
    sf.ERR_PASSWORD_MISMATCH: 400,
    sf.ERR_RECOVERY_UNVERIFIED: 400,
    sf.ERR_TERM: 400,
    sf.ERR_OCCUPIED: 409,
    sf.ERR_STALE: 409,
    sf.ERR_STATE: 409,
    sf.ERR_CAPACITY: 409,
    sf.ERR_SALES_CLOSED: 503,
    sf.ERR_SESSION: 401,
    sf.ERR_NOT_FOUND: 404,
    sf.ERR_RATE_LIMITED: 429,
}


def payment_config_from_env() -> PaymentConfig | None:
    """商户配置只从运行环境注入（Secure Vault → 环境变量）；
    未配置时返回 None，回调端点一律 fail（不确认任何收款）。"""
    pid = os.environ.get("SALES_CILIPAY_PID", "")
    key = os.environ.get("SALES_CILIPAY_KEY", "")
    if not pid or not key:
        return None
    return PaymentConfig(
        pid=pid,
        key=key,
        api_base=os.environ.get("SALES_CILIPAY_API_BASE", "https://pay.cilipay.com/"),
        notify_url=os.environ.get(
            "SALES_CILIPAY_NOTIFY_URL",
            "https://mail.nopei.com/api/v1/payments/cilipay/notify",
        ),
        return_url=os.environ.get(
            "SALES_CILIPAY_RETURN_URL", "https://mail.nopei.com/payment/return"
        ),
    )


def _default_admission_provider(db_path: str | Path):
    """默认容量/健康输入（SALES-04 返工 M-04：fail-closed）。

    宿主机/备份/中继健康一律默认未知＝不健康；只有部署环境显式提供
    SALES_ADMISSION_HOST_OK=1 / SALES_ADMISSION_BACKUP_OK=1 /
    SALES_ADMISSION_RELAY_OK=1（真实探针接线，归 SALES-DEPLOY）时才
    视为健康。未知状态绝不解释为健康，正式购买入口默认关闭。
    """

    def provider(conn, now):
        from .committed import admission_inputs, committed_snapshot

        baseline = int(os.environ.get("SALES_BASELINE_QUOTA_BYTES", "0"))
        snapshot = committed_snapshot(conn, baseline, now)
        inputs = admission_inputs(
            snapshot,
            host_ok=os.environ.get("SALES_ADMISSION_HOST_OK") == "1",
            backup_ok=os.environ.get("SALES_ADMISSION_BACKUP_OK") == "1",
            relay_ok=os.environ.get("SALES_ADMISSION_RELAY_OK") == "1",
        )
        return capacity_mod.OsDiskProbe(str(Path(db_path).parent)), inputs

    return provider


def _default_password_changer():
    from .stalwart_client import StalwartClient

    client = StalwartClient()
    return client.set_password_hash


def _default_session_revoker():
    """SALES-05 改密后会话撤销步（默认实现，走 StalwartClient；
    R2/M-05 协议）：删除账户全部二级凭据（应用密码/API 密钥）
    后读回核验无残留；新密码登录核验用 classify_user_login
    四分类分开记录（SUCCESS/MFA_REQUIRED/AUTH_FAILED/
    SERVICE_ERROR）。重跑时 new_password=None → login_check
    记 NOT_RUN，不依赖明文密码（M-01）。"""
    from .stalwart_client import StalwartClient

    client = StalwartClient()

    def revoker(account: dict, new_password: str | None,
                only_keys: list | None = None) -> dict:
        principal_id = account["stalwart_principal_id"]
        revoked = client.revoke_secondary_credentials(
            principal_id,
            only_keys=set(only_keys) if only_keys is not None else None,
        )
        creds = client.get_account_credentials(principal_id)
        if only_keys is not None:
            # 快照模式（M-01-R1）：只核验快照内键已删除，快照外
            # （重置后合法新增）的二级凭据不归本责任处置
            deletion_verified = all(
                not isinstance(creds.get(k), dict)
                or creds[k].get("@type") not in ("AppPassword", "ApiKey")
                for k in only_keys
            )
        else:
            deletion_verified = all(
                not isinstance(c, dict)
                or c.get("@type") not in ("AppPassword", "ApiKey")
                for c in creds.values()
            )
        login_check = "NOT_RUN"
        if new_password is not None:
            address = f"{account['normalized_address']}@nopei.com"
            login_check = client.classify_user_login(address, new_password)
        return {
            "secondary_credentials_revoked": revoked,
            "secondary_deletion_verified": deletion_verified,
            "login_check": login_check,
        }

    def list_secondary_keys(account: dict) -> list:
        creds = client.get_account_credentials(
            account["stalwart_principal_id"])
        return sorted(
            k for k, c in creds.items()
            if isinstance(c, dict)
            and c.get("@type") in ("AppPassword", "ApiKey")
        )

    revoker.list_secondary_keys = list_secondary_keys
    revoker.supports_key_filter = True
    return revoker


class _TokenRedactingLogFilter(logging.Filter):
    """访问日志脱敏（M-08 / SALES-05）：任何进入日志的访问链接令牌
    一律抹除——查询串 ?token= 与片段 #token= 两种形态都处理。
    规范链接已改片段式（片段本不上送服务器），此过滤是纵深防线，
    防旧链接/手拼链接把令牌写进访问日志。"""

    _pattern = re.compile(r"([?&#]token=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = self._pattern.sub(r"\1[REDACTED]", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def create_app(
    db_path: str | Path,
    payment_config: PaymentConfig | None = None,
    *,
    gateway_transport=None,
    admission_provider=None,
    password_changer=None,
    session_revoker=None,
    frontend_dir: str | Path | None = None,
    mock_gateway: bool = False,
    cookie_secure: bool = True,
    commerce_gate: str | None = None,
    test_subject_emails=None,
) -> FastAPI:
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    app = FastAPI(title="SuzuMail Sales", version="0.4.0")
    # M-08 访问日志脱敏：uvicorn.access 不得落盘任何令牌原文
    logging.getLogger("uvicorn.access").addFilter(_TokenRedactingLogFilter())

    # 邮箱横幅跨源面（2026-12-06 验证后移）：Bulwark 所在源
    # （login.nopei.com）需跨源调用横幅状态/重发与确认端点。只放行
    # 这一个源、只对这组路径，凭据模式开启；其余任何源不发 CORS 头。
    _banner_origin = os.environ.get(
        "SALES_BANNER_ORIGIN", "https://login.nopei.com"
    )

    def _is_banner_path(path: str) -> bool:
        return path.startswith("/api/v1/sales/recovery-banner/") or path in (
            "/api/v1/sales/recovery-verifications/confirm",
        )

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        """敏感面缓存/引用策略（M-08）：店面 API 一律 no-store；带令牌
        的页面禁缓存、禁 Referrer 外带令牌。"""
        path = request.url.path
        origin = request.headers.get("origin")
        banner_cors = _is_banner_path(path) and origin == _banner_origin
        if banner_cors and request.method == "OPTIONS":
            response = JSONResponse({}, status_code=204)
            response.headers["Access-Control-Allow-Origin"] = _banner_origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type"
            response.headers["Access-Control-Max-Age"] = "600"
            response.headers["Vary"] = "Origin"
            response.headers["Cache-Control"] = "no-store"
            return response
        response = await call_next(request)
        if path.startswith("/api/v1/sales/"):
            response.headers["Cache-Control"] = "no-store"
        if path in ("/reset-password", "/verify-recovery", "/renew"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        if banner_cors:
            response.headers["Access-Control-Allow-Origin"] = _banner_origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
        return response
    admission_provider = admission_provider or _default_admission_provider(db_path)
    changer_fn = (
        password_changer if password_changer is not None
        else _default_password_changer()
    )
    # 撤销步默认装配：仅当改密执行也是默认装配（生产形态）时启用；
    # 测试注入自定义 changer 时撤销步默认关闭，测试须显式注入
    # session_revoker 才启用——避免既有测试被真实客户端调用污染。
    if session_revoker is not None:
        revoker_fn = session_revoker
    elif password_changer is None:
        revoker_fn = _default_session_revoker()
    else:
        revoker_fn = None

    mock: MockGateway | None = None
    if mock_gateway:
        config = payment_config or payment_config_from_env()
        if config is None:
            raise ValueError("mock_gateway 需要测试商户配置（pid/key）")
        mock = MockGateway(config)
        gateway_transport = mock.transport

    # ---------------------------------------------------- 商业入口硬门
    # DEPLOY R2 / D-M03：J-02 真金验收通过前的商业入口技术硬门。
    # 模式来源：create_app 参数 commerce_gate 优先，其次环境变量
    # SALES_COMMERCE_GATE；两者都未给时为 open（库层兼容既有测试
    # 与开发装配）。生产装配 sales/deploy/app_main.py 强制要求显式
    # 设置 SALES_COMMERCE_GATE，未设置拒绝启动——不存在静默 open
    # 的生产路径。取值非法时按 closed 处理（fail-closed）。
    # - open：正常营业（J-02 通过后）。
    # - test：仅授权测试主体可交易。建单/支付尝试/续租建单按订单
    #   或会话绑定的已验证恢复身份邮箱与授权名单比对（参数
    #   test_subject_emails 优先，其次 SALES_TEST_SUBJECT_EMAILS
    #   逗号分隔），名单外一律 503 SALES_CLOSED。预锁仍开放（受
    #   既有风控限流约束；预锁本身不产生订单与支付，交易面在
    #   建单/支付尝试处按身份硬拦）。
    # - closed：全部交易面关闭（预锁/建单/支付尝试/续租建单）。
    # 支付回调 /api/v1/payments/cilipay/notify 永远不受本门影响：
    # 已付款的回调与对账在任何模式下都必须可达（D-M03 原文要求）。
    # 本门只停新增交易，不停回调对账：J-02 失败时部署侧把模式由
    # test 改回 closed 即可冻结新交易，回调链路不动。
    _gate_raw = (
        commerce_gate
        if commerce_gate is not None
        else os.environ.get("SALES_COMMERCE_GATE")
    )
    gate_mode = (_gate_raw or "open").strip().lower()
    if gate_mode not in ("open", "test", "closed"):
        gate_mode = "closed"
    if test_subject_emails is None:
        test_subject_emails = [
            e.strip().lower()
            for e in os.environ.get("SALES_TEST_SUBJECT_EMAILS", "").split(",")
            if e.strip()
        ]
    _test_subjects = {str(e).strip().lower() for e in test_subject_emails}

    def _gate_email_for_identity(conn, identity_id) -> str | None:
        # test 门的授权证明＝恢复身份**已验证**（R5/M-03 保全）：
        # 名单比对只认已验证身份的邮箱，未验证身份一律视同名单外。
        # 2026-12-06 购买流程改令取消购前验证后，若此处只比邮箱
        # 字符串，任何人填入名单内邮箱即可过门——故验证状态是本门
        # 的独立证明，不随购买流程放宽。
        if not identity_id:
            return None
        identity = verification_mod.get_identity(conn, identity_id)
        if identity is None or not verification_mod.is_verified(identity):
            return None
        return identity["email"]

    def _require_commerce_gate(conn, email: str | None) -> None:
        if gate_mode == "open":
            return
        if (
            gate_mode == "test"
            and email
            and email.strip().lower() in _test_subjects
        ):
            return
        raise sf.StorefrontError(sf.ERR_SALES_CLOSED)

    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _open():
        return connect(db_path)

    # 可信反代名单（§H：只信可信反代头）：部署以 SALES_TRUSTED_PROXIES
    # 注入（逗号分隔的代理对端地址，如 Caddy 的回环/内网地址）；未配
    # 置时不采信任何转发头，IP 即直连对端（与旧行为一致、不放宽）。
    _trusted_proxies = tuple(
        p.strip()
        for p in os.environ.get("SALES_TRUSTED_PROXIES", "").split(",")
        if p.strip()
    )

    def _client_ip(request: Request) -> str:
        peer = request.client.host if request.client else "0.0.0.0"
        return risk_mod.resolve_client_ip(
            peer, request.headers.get("x-forwarded-for"), _trusted_proxies
        )

    def _rate_limited(result) -> JSONResponse:
        """风控被拒统一应答（§H）：429＋Retry-After，不披露风控细节。"""
        return JSONResponse(
            {"error": "rate_limited"},
            status_code=429,
            headers={
                "Retry-After": str(result.retry_after_seconds or 60),
            },
        )

    def _gateway_client() -> CilipayClient | None:
        config = payment_config or payment_config_from_env()
        if config is None:
            return None
        return CilipayClient(config, transport=gateway_transport)

    def _session(request: Request, conn) -> tuple[dict, bool]:
        session_id = request.cookies.get(SESSION_COOKIE)
        session = sf.get_session(conn, session_id, _now())
        if session is not None:
            return session, False
        new_id = sf.new_session(conn, _now())
        session = sf.get_session(conn, new_id, _now())
        assert session is not None
        return session, True

    def _respond(data: dict, *, status: int = 200, new_session: bool = False,
                 session_id: str | None = None) -> JSONResponse:
        resp = JSONResponse(data, status_code=status)
        if new_session and session_id:
            resp.set_cookie(
                SESSION_COOKIE, session_id, httponly=True, samesite="lax",
                secure=cookie_secure,
                path="/", max_age=7 * 24 * 3600,
            )
        return resp

    def _run(request: Request, fn) -> JSONResponse:
        conn = _open()
        try:
            session, is_new = _session(request, conn)
            try:
                data = fn(conn, session)
            except sf.StorefrontError as exc:
                resp = _respond(
                    {"error": exc.code},
                    status=_ERROR_STATUS.get(exc.code, 400),
                    new_session=is_new, session_id=session["_id"],
                )
                if exc.code == sf.ERR_RATE_LIMITED:
                    # §H：风控拒绝一律 429＋Retry-After、不披露细节
                    resp.headers["Retry-After"] = str(
                        risk_mod.HARD_CAP_RETRY_AFTER)
                return resp
            if isinstance(data, JSONResponse):
                if is_new:
                    data.set_cookie(
                        SESSION_COOKIE, session["_id"], httponly=True,
                        samesite="lax", secure=cookie_secure,
                        path="/", max_age=7 * 24 * 3600,
                    )
                return data
            return _respond(
                data, new_session=is_new, session_id=session["_id"]
            )
        finally:
            conn.close()

    MAX_BODY_BYTES = 64 * 1024  # 店面 API 请求体上限（M-08）

    async def _json_body(request: Request) -> dict:
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            from fastapi import HTTPException

            raise HTTPException(status_code=413, detail="body too large")
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

    def _s(body: dict, key: str, *, max_len: int = 512) -> str:
        """严格字符串字段（M-08）：非字符串/超长一律 400，不做隐式
        str() 转换，避免类型混淆（如 terms_accepted=\"false\"）。"""
        value = body.get(key)
        if value is None:
            return ""
        if not isinstance(value, str) or len(value) > max_len:
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail=f"invalid field: {key}")
        return value

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ---------------------------------------------------------- 支付回调

    async def _cilipay_notify(request: Request) -> PlainTextResponse:
        # 完整异常边界（M-09-R1）：配置读取、请求解析、数据库连接
        # 与资金处理全部纳入同一捕获范围——任何异常统一回 fail
        # 让网关重试，端点不裸抛 500、不回 success。
        try:
            config = payment_config or payment_config_from_env()
            if config is None:
                return PlainTextResponse("fail")
            # 原始参数集合严格校验（M-09）：转字典前先查重复字段——
            # 同一请求出现多个 money/trade_no/pid 等重复参数，或同
            # 名字段在 GET 与 POST 冲突，一律拒绝（fail），绝不靠
            # 字典覆盖后验签。
            query_items = request.query_params.multi_items()
            query_keys = [k for k, _ in query_items]
            if len(set(query_keys)) != len(query_keys):
                return PlainTextResponse("fail")
            params: dict[str, str] = dict(query_items)
            if request.method == "POST":
                form = await request.form()
                form_items = [(str(k), str(v)) for k, v in form.multi_items()]
                form_keys = [k for k, _ in form_items]
                if len(set(form_keys)) != len(form_keys):
                    return PlainTextResponse("fail")
                if any(k in params for k in form_keys):
                    return PlainTextResponse("fail")
                params.update(form_items)
            conn = connect(db_path)
            try:
                body, _outcome = handle_notify(
                    conn, config, params, datetime.now(timezone.utc)
                )
            finally:
                conn.close()
        except Exception:
            return PlainTextResponse("fail")
        return PlainTextResponse(body)

    app.add_api_route(
        "/api/v1/payments/cilipay/notify", _cilipay_notify,
        methods=["GET", "POST"],
    )

    # ------------------------------------------------------------ 店面 API

    @app.get("/api/v1/sales/featured")
    def featured(request: Request) -> JSONResponse:
        from . import featured as featured_mod

        def fn(conn, session):
            return {"cards": featured_mod.public_cards(conn, _now())}

        return _run(request, fn)

    @app.get("/api/v1/sales/availability")
    def availability(request: Request, name: str = "") -> JSONResponse:
        def fn(conn, session):
            verdict = risk_mod.admit(
                conn, "availability_query",
                ip=_client_ip(request), now=_now(),
            )
            if not verdict.allowed:
                return _rate_limited(verdict)
            return sf.availability_view(
                conn, name, _now(), own_session_id=session.get("_id")
            )

        return _run(request, fn)

    @app.get("/api/v1/sales/session")
    def session_view(request: Request) -> JSONResponse:
        def fn(conn, session):
            return sf.session_view(conn, session, _now())

        return _run(request, fn)

    @app.post("/api/v1/sales/preclaims")
    async def create_preclaim(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            if gate_mode == "closed":
                raise sf.StorefrontError(sf.ERR_SALES_CLOSED)
            name = _s(body, "name", max_len=128)
            verdict = risk_mod.admit(
                conn, "claim",
                session_id=session.get("_id"), address=name, now=_now(),
            )
            if not verdict.allowed:
                return _rate_limited(verdict)
            return sf.start_preclaim(conn, session, name, _now())

        return _run(request, fn)

    @app.delete("/api/v1/sales/preclaims")
    def delete_preclaim(request: Request) -> JSONResponse:
        def fn(conn, session):
            sf.release_preclaim(conn, session, _now())
            return {"released": True}

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-verifications")
    async def start_recovery(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.start_recovery_verification(
                conn, session, _s(body, "email", max_len=320), _now()
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-verifications/confirm")
    async def confirm_recovery(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.confirm_recovery_verification(
                conn, session, _s(body, "token", max_len=256), _now()
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-identities")
    async def register_recovery(request: Request) -> JSONResponse:
        """恢复邮箱登记（2026-12-06 改令）：购买时只登记不验证，
        结账以此取得 recovery_identity_id；验证在开通后完成。

        R6/M-03 例外：gate=test 时为授权名单主体开预验证入口——
        登记即签发验证令牌（仅名单内邮箱、仅 test 模式），使测试
        主体能先经邮件链接完成验证再走通 gate 建单。open 模式与
        名单外一律不签发，普通消费者的购买前验证不恢复。"""
        body = await _json_body(request)

        def fn(conn, session):
            result = sf.register_recovery_email(
                conn, session, _s(body, "email", max_len=320), _now()
            )
            result["verification_issued"] = False
            if gate_mode == "test" and not result["verified"]:
                identity = verification_mod.get_identity(
                    conn, result["identity_id"]
                )
                if (
                    identity is not None
                    and identity["email"].strip().lower() in _test_subjects
                ):
                    try:
                        verification_mod.start_verification(
                            conn, result["identity_id"], _now()
                        )
                    except verification_mod.CooldownError:
                        # 冷却内已有在途令牌，其邮件已发出，按已
                        # 签发口径返回（主体点那封信即可）。
                        pass
                    result["verification_issued"] = True
            return result

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-banner/status")
    async def recovery_banner_status(request: Request) -> JSONResponse:
        """邮箱横幅状态查询：按标记句柄 marker_id（非凭据，无需
        销售会话），供 login.nopei.com 上的横幅脚本跨源调用。
        句柄只能查状态与触发重发，不能确认身份（R5/M-01）。"""
        body = await _json_body(request)

        def fn(conn, session):
            # A03-R2：公开 HTTP 入口**强制**非空 account_email 并
            # 核验归属——缺失/空串一律 invalid，绝不退回内部兼容
            # 分支（R2 复核反例：省略该字段即可绕过归属核验）。
            account_email = _s(body, "account_email", max_len=320)
            if not account_email.strip():
                return {"state": "invalid"}
            return verification_mod.marker_status_for_account(
                conn,
                _s(body, "marker_id", max_len=64),
                account_email,
                _now(),
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-banner/resend")
    async def recovery_banner_resend(request: Request) -> JSONResponse:
        """邮箱横幅重发确认信：按标记句柄定位身份重签，新令牌只
        发恢复邮箱、新标记信（新句柄）发新邮箱；冷却/句柄无效回
        STATE(409)。"""
        body = await _json_body(request)

        def fn(conn, session):
            # A03-R2：公开 HTTP 入口强制非空 account_email——缺失/
            # 空串直接 STATE(409) 拒绝，不得进入内部兼容分支。
            account_email = _s(body, "account_email", max_len=320)
            if not account_email.strip():
                raise sf.StorefrontError(sf.ERR_STATE)
            return sf.resend_recovery_confirmation(
                conn,
                _s(body, "marker_id", max_len=64),
                _now(),
                account_email=account_email,
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/orders")
    async def create_order_route(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            _require_commerce_gate(
                conn,
                _gate_email_for_identity(
                    conn, _s(body, "recovery_identity_id", max_len=128) or None
                ),
            )
            # 幂等重提先行（M-03）：同键订单已存在时这是重提而非
            # 新建——跳过频率准入（不消耗频率、不接受限购判定），
            # 由建单函数内的幂等核验（归属/标的一致性）直接返回
            # 原单；核验不过仍在函数内拒绝，不泄露他人订单。
            idem_key = _s(body, "idempotency_key", max_len=128)
            replay = bool(idem_key) and conn.execute(
                "SELECT 1 FROM orders WHERE idempotency_key=?",
                (idem_key,),
            ).fetchone() is not None
            if not replay:
                verdict = risk_mod.admit(
                    conn, "create_order",
                    ip=_client_ip(request),
                    recovery_identity_id=_s(body, "recovery_identity_id", max_len=128) or None,
                    session_id=session.get("_id"),
                    address=_s(body, "name", max_len=128) or None,
                    now=_now(),
                )
                if not verdict.allowed:
                    return _rate_limited(verdict)
            return sf.create_purchase_order(
                conn,
                session,
                raw_name=_s(body, "name", max_len=128),
                term_code=(_s(body, "term_code", max_len=32) or "month"),
                password=_s(body, "password", max_len=256),
                password_confirm=_s(body, "password_confirm", max_len=256),
                recovery_identity_id=_s(body, "recovery_identity_id", max_len=128),
                idempotency_key=_s(body, "idempotency_key", max_len=128),
                terms_accepted=body.get("terms_accepted") is True,
                admission=admission_provider(conn, _now()),
                now=_now(),
                client_ip=_client_ip(request),
            )

        return _run(request, fn)

    @app.get("/api/v1/sales/orders/{order_no}")
    def get_order_route(request: Request, order_no: str) -> JSONResponse:
        def fn(conn, session):
            return sf.order_view(conn, order_no, _now(), session=session)

        return _run(request, fn)

    @app.post("/api/v1/sales/orders/{order_no}/payment-attempts")
    async def create_attempt_route(request: Request, order_no: str) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            _order_row = conn.execute(
                "SELECT recovery_identity_id FROM orders WHERE order_no=?",
                (order_no,),
            ).fetchone()
            _require_commerce_gate(
                conn,
                _gate_email_for_identity(
                    conn,
                    _order_row["recovery_identity_id"] if _order_row else None,
                ),
            )
            client = _gateway_client()
            if client is None:
                raise sf.StorefrontError(sf.ERR_STATE)
            verdict = risk_mod.admit(
                conn, "payment_attempt",
                ip=_client_ip(request), order_no=order_no, now=_now(),
            )
            if not verdict.allowed:
                return _rate_limited(verdict)
            return sf.start_payment_attempt(
                conn, session, order_no, (_s(body, "payment_type", max_len=32) or "alipay"),
                _client_ip(request), client, _now(),
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/renewal-access")
    async def renewal_access(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            outcome = sf.request_renewal_access(
                conn, _s(body, "address", max_len=320), _client_ip(request), _now()
            )
            if outcome == "rate_limited":
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            return {"accepted": True}

        return _run(request, fn)

    @app.post("/api/v1/sales/renewal-access/bind")
    async def renewal_bind(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.bind_renewal_token(
                conn, session, _s(body, "token", max_len=256), _now()
            )

        return _run(request, fn)

    @app.get("/api/v1/sales/renewal")
    def renewal_info_route(request: Request) -> JSONResponse:
        def fn(conn, session):
            return sf.renewal_info(conn, session, _now())

        return _run(request, fn)

    @app.post("/api/v1/sales/renewal-orders")
    async def renewal_order_route(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            _cust = session.get("customer_id")
            _email = None
            if _cust:
                _irow = conn.execute(
                    "SELECT email FROM recovery_identities "
                    "WHERE customer_id=? AND verified_at IS NOT NULL "
                    "ORDER BY verified_at DESC LIMIT 1",
                    (_cust,),
                ).fetchone()
                _email = _irow["email"] if _irow else None
            _require_commerce_gate(conn, _email)
            return sf.create_renewal_order(
                conn,
                session,
                term_code=(_s(body, "term_code", max_len=32) or "month"),
                idempotency_key=_s(body, "idempotency_key", max_len=128),
                now=_now(),
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/password-resets")
    async def password_reset_request(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            outcome = sf.request_password_reset(
                conn, _s(body, "address", max_len=320), _client_ip(request), _now()
            )
            if outcome == "rate_limited":
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            # R5/M-02：其余情形一律统一受理，不按账户存在性或恢复
            # 邮箱验证状态区分响应（防枚举）。
            return {"accepted": True}

        return _run(request, fn)

    @app.post("/api/v1/sales/password-resets/state")
    async def password_reset_state(request: Request) -> JSONResponse:
        # 令牌只走 POST body，不进 URL/访问日志（M-08 敏感 URL 保护）
        body = await _json_body(request)

        def fn(conn, session):
            return sf.reset_token_view(conn, _s(body, "token", max_len=256), _now())

        return _run(request, fn)

    @app.post("/api/v1/sales/password-resets/confirm")
    async def password_reset_confirm(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.confirm_password_reset(
                conn,
                _s(body, "token", max_len=256),
                _s(body, "password", max_len=256),
                _s(body, "password_confirm", max_len=256),
                changer_fn,
                _now(),
                revoker=revoker_fn,
            )

        return _run(request, fn)

    # ---------------------------------------------------------- 测试收银台

    if mock is not None:

        @app.get("/mock-cashier/{out_trade_no}")
        def cashier_page(out_trade_no: str) -> HTMLResponse:
            order = mock.cashier_order(out_trade_no)
            if order is None:
                return HTMLResponse("<h1>测试网关：订单不存在</h1>", status_code=404)
            return HTMLResponse(
                "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<title>测试网关收银台</title></head><body>"
                "<p style='background:#FFFBEB;color:#B45309;padding:8px'>"
                "测试网关（模拟 cilipay，仅测试环境）</p>"
                f"<h1>应付金额 ¥{order['money']}</h1>"
                f"<p>商户订单号 {out_trade_no}</p>"
                f"<form method='post' action='/mock-cashier/{out_trade_no}/pay'>"
                "<button type='submit'>支付成功</button></form>"
                f"<form method='post' action='/mock-cashier/{out_trade_no}/fail'>"
                "<button type='submit'>支付失败</button></form>"
                "</body></html>"
            )

        @app.post("/mock-cashier/{out_trade_no}/pay")
        def cashier_pay(out_trade_no: str) -> RedirectResponse:
            params = mock.build_success_notify(out_trade_no)
            if params is None:
                return RedirectResponse("/mock-cashier/" + out_trade_no, status_code=303)
            config = payment_config or payment_config_from_env()
            conn = connect(db_path)
            try:
                attempt = get_attempt_by_out_trade_no(conn, out_trade_no)
                order_no = attempt["order_no"] if attempt else ""
                handle_notify(conn, config, params, _now())
            finally:
                conn.close()
            return RedirectResponse(
                f"/payment/return?order_no={order_no}", status_code=303
            )

        @app.post("/mock-cashier/{out_trade_no}/fail")
        def cashier_fail(out_trade_no: str) -> RedirectResponse:
            conn = connect(db_path)
            try:
                attempt = get_attempt_by_out_trade_no(conn, out_trade_no)
                order_no = attempt["order_no"] if attempt else ""
            finally:
                conn.close()
            return RedirectResponse(f"/payment?order_no={order_no}", status_code=303)

    # -------------------------------------------------------------- 前端

    if frontend_dir is not None and Path(frontend_dir).is_dir():
        from fastapi.staticfiles import StaticFiles

        dist = Path(frontend_dir)
        index_html = (dist / "index.html").read_text(encoding="utf-8")

        app.mount(
            "/assets", StaticFiles(directory=str(dist / "assets")), name="assets"
        )

        spa_paths = [
            "/", "/checkout", "/payment", "/payment/return", "/orders/result",
            "/renew", "/forgot-password", "/reset-password", "/verify-recovery",
            "/terms", "/privacy", "/refund-policy", "/help", "/licenses",
        ]

        def _spa() -> HTMLResponse:
            return HTMLResponse(index_html)

        for path in spa_paths:
            app.add_api_route(path, _spa, methods=["GET"], include_in_schema=False)

    return app
