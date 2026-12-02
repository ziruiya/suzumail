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
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import capacity as capacity_mod
from . import storefront as sf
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
    def provider(conn, now):
        from .committed import admission_inputs, committed_snapshot

        baseline = int(os.environ.get("SALES_BASELINE_QUOTA_BYTES", "0"))
        snapshot = committed_snapshot(conn, baseline, now)
        inputs = admission_inputs(
            snapshot, host_ok=True, backup_ok=True, relay_ok=True
        )
        return capacity_mod.OsDiskProbe(str(Path(db_path).parent)), inputs

    return provider


def _default_password_changer():
    from .stalwart_client import StalwartClient

    client = StalwartClient()
    return client.set_password_hash


def create_app(
    db_path: str | Path,
    payment_config: PaymentConfig | None = None,
    *,
    gateway_transport=None,
    admission_provider=None,
    password_changer=None,
    frontend_dir: str | Path | None = None,
    mock_gateway: bool = False,
) -> FastAPI:
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    app = FastAPI(title="SuzuMail Sales", version="0.4.0")
    admission_provider = admission_provider or _default_admission_provider(db_path)
    changer_fn = (
        password_changer if password_changer is not None
        else _default_password_changer()
    )

    mock: MockGateway | None = None
    if mock_gateway:
        config = payment_config or payment_config_from_env()
        if config is None:
            raise ValueError("mock_gateway 需要测试商户配置（pid/key）")
        mock = MockGateway(config)
        gateway_transport = mock.transport

    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _open():
        return connect(db_path)

    def _client_ip(request: Request) -> str:
        return request.client.host if request.client else "0.0.0.0"

    def _gateway_client() -> CilipayClient | None:
        config = payment_config or payment_config_from_env()
        if config is None:
            return None
        return CilipayClient(config, transport=gateway_transport)

    def _session(request: Request, conn) -> tuple[dict, bool]:
        session_id = request.cookies.get(SESSION_COOKIE)
        session = sf.get_session(conn, session_id)
        if session is not None:
            return session, False
        new_id = sf.new_session(conn, _now())
        session = sf.get_session(conn, new_id)
        assert session is not None
        return session, True

    def _respond(data: dict, *, status: int = 200, new_session: bool = False,
                 session_id: str | None = None) -> JSONResponse:
        resp = JSONResponse(data, status_code=status)
        if new_session and session_id:
            resp.set_cookie(
                SESSION_COOKIE, session_id, httponly=True, samesite="lax",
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
                return _respond(
                    {"error": exc.code},
                    status=_ERROR_STATUS.get(exc.code, 400),
                    new_session=is_new, session_id=session["_id"],
                )
            if isinstance(data, JSONResponse):
                if is_new:
                    data.set_cookie(
                        SESSION_COOKIE, session["_id"], httponly=True,
                        samesite="lax", path="/", max_age=7 * 24 * 3600,
                    )
                return data
            return _respond(
                data, new_session=is_new, session_id=session["_id"]
            )
        finally:
            conn.close()

    async def _json_body(request: Request) -> dict:
        try:
            body = await request.json()
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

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
            return sf.availability_view(
                conn, name, _now(), own_session_id=session.get("_id")
            )

        return _run(request, fn)

    @app.get("/api/v1/sales/session")
    def session_view(request: Request) -> JSONResponse:
        def fn(conn, session):
            return sf.session_view(conn, session)

        return _run(request, fn)

    @app.post("/api/v1/sales/preclaims")
    async def create_preclaim(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.start_preclaim(conn, session, str(body.get("name") or ""), _now())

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
                conn, session, str(body.get("email") or ""), _now()
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/recovery-verifications/confirm")
    async def confirm_recovery(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.confirm_recovery_verification(
                conn, session, str(body.get("token") or ""), _now()
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/orders")
    async def create_order_route(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.create_purchase_order(
                conn,
                session,
                raw_name=str(body.get("name") or ""),
                term_code=str(body.get("term_code") or "month"),
                password=str(body.get("password") or ""),
                password_confirm=str(body.get("password_confirm") or ""),
                recovery_identity_id=str(body.get("recovery_identity_id") or ""),
                idempotency_key=str(body.get("idempotency_key") or ""),
                terms_accepted=bool(body.get("terms_accepted")),
                admission=admission_provider(conn, _now()),
                now=_now(),
            )

        return _run(request, fn)

    @app.get("/api/v1/sales/orders/{order_no}")
    def get_order_route(request: Request, order_no: str) -> JSONResponse:
        def fn(conn, session):
            return sf.order_view(conn, order_no, _now())

        return _run(request, fn)

    @app.post("/api/v1/sales/orders/{order_no}/payment-attempts")
    async def create_attempt_route(request: Request, order_no: str) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            client = _gateway_client()
            if client is None:
                raise sf.StorefrontError(sf.ERR_STATE)
            return sf.start_payment_attempt(
                conn, order_no, str(body.get("payment_type") or "alipay"),
                _client_ip(request), client, _now(),
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/renewal-access")
    async def renewal_access(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            outcome = sf.request_renewal_access(
                conn, str(body.get("address") or ""), _client_ip(request), _now()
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
                conn, session, str(body.get("token") or ""), _now()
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
            return sf.create_renewal_order(
                conn,
                session,
                term_code=str(body.get("term_code") or "month"),
                idempotency_key=str(body.get("idempotency_key") or ""),
                now=_now(),
            )

        return _run(request, fn)

    @app.post("/api/v1/sales/password-resets")
    async def password_reset_request(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            outcome = sf.request_password_reset(
                conn, str(body.get("address") or ""), _client_ip(request), _now()
            )
            if outcome == "rate_limited":
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            return {"accepted": True}

        return _run(request, fn)

    @app.get("/api/v1/sales/password-resets/state")
    def password_reset_state(request: Request, token: str = "") -> JSONResponse:
        def fn(conn, session):
            return sf.reset_token_view(conn, token, _now())

        return _run(request, fn)

    @app.post("/api/v1/sales/password-resets/confirm")
    async def password_reset_confirm(request: Request) -> JSONResponse:
        body = await _json_body(request)

        def fn(conn, session):
            return sf.confirm_password_reset(
                conn,
                str(body.get("token") or ""),
                str(body.get("password") or ""),
                str(body.get("password_confirm") or ""),
                changer_fn,
                _now(),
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
