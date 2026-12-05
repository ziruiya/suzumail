"""s08c live app: sales FastAPI + worker against the REAL Stalwart.

Adapted from sales/tools/test_stack.py (which uses the in-process
emulator): same worker assembly, but the client is a real
StalwartClient pointed at s08d-stalwart, domain s08.local.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path("/app")
sys.path.insert(0, str(BACKEND))

from sales_api import inventory, lifecycle, provisioning, verification  # noqa: E402
from sales_api.app import create_app  # noqa: E402
from sales_api.committed import admission_inputs, committed_snapshot  # noqa: E402
from sales_api.db import connect  # noqa: E402
from sales_api.inventory import StalwartInventorySource  # noqa: E402
from sales_api.payments import PaymentConfig  # noqa: E402
from sales_api.seed_data import seed_all  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

DOMAIN = "s08.local"
API = "http://s08d-stalwart:8080"
ADMINPW = "S08d-Live-Admin-42"
TEST_PID = "1003"
TEST_KEY = "s08d-test-key-42"


class _FakeDisk:
    def total_bytes(self):
        return 200_000_000_000

    def used_bytes(self):
        return 10_000_000_000


def _admission_provider(conn, now):
    snapshot = committed_snapshot(conn, 0, now)
    inputs = admission_inputs(snapshot, host_ok=True, backup_ok=True,
                              relay_ok=True)
    return _FakeDisk(), inputs


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--port", type=int, default=8094)
    args = parser.parse_args()

    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "sales.db"
    mailbox = work / "mailbox.jsonl"

    now = datetime.now(timezone.utc)
    seed_all(db_path, now)
    conn = connect(db_path)
    try:
        from sales_api import capacity
        capacity.set_config(conn, "sales_enabled", "true")
        conn.commit()
    finally:
        conn.close()

    stalwart = StalwartClient(API, "admin", ADMINPW)

    def sender(recipient: str, payload: dict) -> None:
        with mailbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"to": recipient, "payload": payload})
                     + "\n")

    stop = threading.Event()

    def worker() -> None:
        source = StalwartInventorySource(stalwart, DOMAIN)
        while not stop.is_set():
            try:
                c = connect(db_path)
                try:
                    verification.dispatch_outbox(c, sender)
                    inventory.sync_inventory(
                        c, source, datetime.now(timezone.utc))
                    tick = datetime.now(timezone.utc)
                    provisioning.run_due_jobs(
                        c, stalwart, "s08d-app", tick, domain=DOMAIN)
                    lifecycle.run_due_renewals(
                        c, stalwart, "s08d-app", tick, domain=DOMAIN)
                    lifecycle.run_lifecycle(
                        c, stalwart, tick, domain=DOMAIN)
                finally:
                    c.close()
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] {type(exc).__name__}: {exc}",
                      flush=True)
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
        session_revoker=stalwart.revoke_secondary_credentials,
        frontend_dir="/nonexistent",
        cookie_secure=False,
    )

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    print(f"READY http://0.0.0.0:{args.port} db={db_path}", flush=True)

    import uvicorn

    try:
        uvicorn.run(app, host="0.0.0.0", port=args.port,
                    log_level="warning")
    finally:
        stop.set()


if __name__ == "__main__":
    main()
