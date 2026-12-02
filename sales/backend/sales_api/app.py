"""FastAPI 骨架（契约 §A 部署形态）。

SALES-01 只提供内部健康检查；业务能力以 Python API 形式由各模块提供。
SALES-03 落地支付回调端点 /api/v1/payments/cilipay/notify（§D 回调
口径）：处理成功原样返回字符串 success，其余一律返回 fail 让网关
重试——包括参数集合非法（重复字段/GET-POST 冲突，M-09）与处理
异常（持久化失败绝不回 success，HTTP 入口不裸抛 500）。响应耗时
以测试实测为准（见 tests 的端点计时断言），不在注释里预支结论。
/api/v1/sales/* 公开业务接口随 SALES-04 前端批次落地。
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

    return app
