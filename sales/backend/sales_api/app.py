"""FastAPI 骨架（契约 §A 部署形态）。

SALES-01 只提供内部健康检查；业务能力以 Python API 形式由各模块提供。
SALES-03 落地支付回调端点 /api/v1/payments/cilipay/notify（§D 回调
口径）：处理成功原样返回字符串 success，其余返回 fail 让网关重试；
响应只依赖本地落账，远在 10 秒重试门槛内。/api/v1/sales/* 公开业务
接口随 SALES-04 前端批次落地。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from .db import connect, migrate
from .payments import DEFAULT_API_BASE, PaymentConfig, handle_notify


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
        api_base=os.environ.get("SALES_CILIPAY_API_BASE", DEFAULT_API_BASE),
    )


def create_app(
    db_path: str | Path,
    payment_config: PaymentConfig | None = None,
) -> FastAPI:
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    app = FastAPI(title="SuzuMail Sales", version="0.1.0")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    async def _cilipay_notify(request: Request) -> PlainTextResponse:
        config = payment_config or payment_config_from_env()
        if config is None:
            return PlainTextResponse("fail")
        params: dict[str, str] = dict(request.query_params)
        if request.method == "POST":
            form = await request.form()
            for k, v in form.items():
                params.setdefault(str(k), str(v))
        conn = connect(db_path)
        try:
            body, _outcome = handle_notify(
                conn, config, params, datetime.now(timezone.utc)
            )
        finally:
            conn.close()
        return PlainTextResponse(body)

    app.add_api_route(
        "/api/v1/payments/cilipay/notify", _cilipay_notify,
        methods=["GET", "POST"],
    )

    return app
