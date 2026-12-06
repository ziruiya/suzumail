"""SuzuMail Sales production APP entry (DEPLOY R2 / D-M04 build).

Assembly only — all business logic lives in sales_api. Every
configuration value comes from the deployment environment.

Fail-closed startup: SALES_COMMERCE_GATE (D-M03 commerce hard gate)
must be set explicitly to open|test|closed; without an explicit
operator decision this process refuses to start, so no production
path can silently run with the library default.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ.get("SALES_BACKEND_DIR", "/app/backend"))

import uvicorn  # noqa: E402

from sales_api.app import create_app, payment_config_from_env  # noqa: E402


def main() -> None:
    gate = os.environ.get("SALES_COMMERCE_GATE", "").strip().lower()
    if gate not in ("open", "test", "closed"):
        raise SystemExit(
            "SALES_COMMERCE_GATE must be set explicitly to "
            "open|test|closed (D-M03 hard gate); refusing to start"
        )
    db_path = Path(os.environ.get("SALES_DB_PATH", "/data/sales.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    app = create_app(
        db_path,
        payment_config_from_env(),
        frontend_dir=os.environ.get("SALES_FRONTEND_DIR", "/app/frontend-dist"),
        cookie_secure=os.environ.get("SALES_COOKIE_SECURE", "1") == "1",
    )
    print(f"[sales-app] commerce_gate={gate} db={db_path}", flush=True)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("SALES_PORT", "8080")),
        access_log=False,
    )


if __name__ == "__main__":
    main()
