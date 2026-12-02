"""FastAPI 骨架（契约 §A 部署形态）。

SALES-01 只提供内部健康检查；业务能力以 Python API 形式由各模块提供，
/api/v1/sales/* 公开接口随后续批次（订单/支付/前端）落地。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from .db import connect, migrate


def create_app(db_path: str | Path) -> FastAPI:
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    app = FastAPI(title="SuzuMail Sales", version="0.1.0")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
