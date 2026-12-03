"""SALES-04 测试环境栈（仅测试/验收用，绝不用于生产）。

一条命令起全套：
- sales 后端（FastAPI，模拟 cilipay 网关＋测试收银台）:8094
- Stalwart 侧用 tests.jmap_emulator（进程内 MockTransport，域名
  nopei.com）；后台线程每秒跑：Outbox 发信（捕获到 mailbox.jsonl，
  即测试邮箱）、库存投影同步（保鲜）、开通任务执行。
- 种子：销售开启、首页展示池指定 520/888/love 三张卡。

用法：
  python sales/tools/test_stack.py --work-dir /tmp/sales04-stack --port 8094
环境就绪后打印 READY。数据目录内含 sales.db 与 mailbox.jsonl。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "tests"))

from sales_api import capacity, featured, inventory, lifecycle, provisioning, verification  # noqa: E402
from sales_api.app import create_app  # noqa: E402
from sales_api.committed import admission_inputs, committed_snapshot  # noqa: E402
from sales_api.db import connect  # noqa: E402
from sales_api.inventory import StalwartInventorySource  # noqa: E402
from sales_api.payments import PaymentConfig  # noqa: E402
from sales_api.seed_data import seed_all  # noqa: E402

from jmap_emulator import JmapEmulator, make_client  # noqa: E402

TEST_PID = "2001"
TEST_KEY = "test-key-sales04"


class _FakeDisk:
    """测试磁盘探针（200GB/10GB）；生产由 OsDiskProbe 实测。"""

    def total_bytes(self):
        return 200_000_000_000

    def used_bytes(self):
        return 10_000_000_000


def _admission_provider(conn, now):
    snapshot = committed_snapshot(conn, 0, now)
    inputs = admission_inputs(snapshot, host_ok=True, backup_ok=True, relay_ok=True)
    return _FakeDisk(), inputs


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument(
        "--frontend-dir",
        default=str(BACKEND.parent / "frontend" / "dist"),
    )
    args = parser.parse_args()

    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "sales.db"
    mailbox = work / "mailbox.jsonl"

    now = datetime.now(timezone.utc)
    seed_all(db_path, now)
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        # UI-01 证据数据：vip 设为公开售卖的高级库存、最低租期 3 个月
        conn.execute(
            "INSERT OR REPLACE INTO premium_inventory (normalized_address, "
            "inventory_policy, manual_monthly_minor, minimum_term_months, "
            "display_enabled, pricing_version, approved_by, approved_at, "
            "updated_at) VALUES ('vip', 'PUBLIC', NULL, 3, 0, NULL, "
            "'teststack', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        conn.commit()
        for name, category, priority in (
            ("520", "吉利组合", 30),
            ("888", "顶级稀缺", 20),
            ("love", "词典词", 10),
        ):
            featured.designate(
                conn, name, category=category, priority=priority,
                actor="teststack", now=now,
            )
    finally:
        conn.close()

    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    stalwart = make_client(emulator)

    def sender(recipient: str, payload: dict) -> None:
        with mailbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"to": recipient, "payload": payload}) + "\n")

    stop = threading.Event()

    def worker() -> None:
        source = StalwartInventorySource(stalwart, "nopei.com")
        while not stop.is_set():
            try:
                c = connect(db_path)
                try:
                    verification.dispatch_outbox(c, sender)
                    inventory.sync_inventory(
                        c, source, datetime.now(timezone.utc)
                    )
                    now = datetime.now(timezone.utc)
                    provisioning.run_due_jobs(
                        c, stalwart, "teststack",
                        now, domain="nopei.com",
                    )
                    lifecycle.run_due_renewals(c, stalwart, "teststack", now)
                    lifecycle.run_lifecycle(c, stalwart, now)
                finally:
                    c.close()
            except Exception as exc:  # 测试栈：记录后继续
                print(f"[worker] {type(exc).__name__}: {exc}", flush=True)
            stop.wait(1.0)

    config = PaymentConfig(
        pid=TEST_PID,
        key=TEST_KEY,
        api_base="https://pay.invalid/",
        notify_url=f"http://127.0.0.1:{args.port}/api/v1/payments/cilipay/notify",
        return_url=f"http://127.0.0.1:{args.port}/payment/return",
    )
    app = create_app(
        db_path,
        config,
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        frontend_dir=args.frontend_dir,
        cookie_secure=False,  # 本地 http 测试栈（M-08 的隔离测试例外）
    )

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    print(f"READY http://127.0.0.1:{args.port} db={db_path} mailbox={mailbox}", flush=True)

    import uvicorn

    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        stop.set()


if __name__ == "__main__":
    main()
