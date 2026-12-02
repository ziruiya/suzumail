"""种子数据入口：价表、保留名、套餐、容量配置，一次幂等落库。

用法：python -m sales_api.seed_data --db /path/to/sales.db
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from . import capacity, pricing, reserved
from .db import connect, immediate, migrate


def seed_all(db_path: str | Path, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    conn = connect(db_path)
    try:
        migrate(conn)
        with immediate(conn):
            pricing.seed_pricing(conn)
            reserved_count = reserved.seed_reserved(conn, now)
            capacity.seed_plan(conn)
            capacity.seed_capacity_config(conn)
        return {"reserved_names": reserved_count}
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="SuzuMail 售卖站种子数据")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    args = parser.parse_args()
    result = seed_all(args.db)
    print(f"seed ok: {result}")


if __name__ == "__main__":
    main()
