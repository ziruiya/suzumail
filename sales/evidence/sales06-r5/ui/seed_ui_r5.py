"""Seed the four SALES-06 R5 UI-review states into the test-stack DB.

States (all rendered on the genuine storefront Renew page):
  r5ui01  deletion case execution_state=EXECUTING -> payment blocked
  r5ui02  deletion case execution_state=UNKNOWN   -> payment blocked
  r5ui03  deletion case execution_state=MANUAL    -> payment blocked
  r5ui04  subscription SUSPENDED -> renewal page shows the
          restore-window start (预计恢复时间)

Writes /r5ui/ui-states.json with the renewal tokens for the
screenshot driver.
"""
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/sales/backend")
sys.path.insert(0, "/sales/backend/tests")

from sales_api import lifecycle, pricing, provisioning, storefront  # noqa: E402
from sales_api.db import connect  # noqa: E402
from jmap_emulator import JmapEmulator, make_client  # noqa: E402
from test_provisioning import make_paid_order  # noqa: E402

DB = sys.argv[1] if len(sys.argv) > 1 else "/r5ui/stack/sales.db"
NOW = datetime.now(timezone.utc)
DOMAIN = "nopei.com"       # public brand domain (renewal-access emails)
PROV_DOMAIN = "p0.local"   # emulator/server domain for provisioning calls


def provision_account(conn, name, client):
    print("SEEDING", name, flush=True)
    fx = make_paid_order(conn, address=name, now=NOW)
    status = provisioning.run_job(conn, client, fx["job_id"], "ui-seed", NOW, PROV_DOMAIN)
    assert status == "SUCCEEDED", (name, status)
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=?", (name,)).fetchone())
    conn.execute("DELETE FROM price_locks WHERE account_id=?", (account["id"],))
    conn.commit()
    return account


def renewal_token(conn, name):
    assert storefront.request_renewal_access(
        conn, f"{name}@{DOMAIN}", "127.0.0.1", NOW) == "accepted"
    row = conn.execute(
        "SELECT payload_json FROM notification_outbox "
        "WHERE kind='RENEWAL_ACCESS' ORDER BY rowid DESC LIMIT 1").fetchone()
    return json.loads(row["payload_json"])["token"]


def deletion_case(conn, account, execution_state):
    ts = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO deletion_cases (id, account_id, normalized_address, "
        "stalwart_principal_id, status, created_at, decided_at, "
        "decided_by, execution_state, executor, execution_started_at) "
        "VALUES (?, ?, ?, ?, 'APPROVED', ?, ?, 'ops-admin', ?, 'ui-seed', ?)",
        (uuid.uuid4().hex, account["id"], account["normalized_address"],
         account["stalwart_principal_id"], ts, ts, execution_state, ts))
    conn.commit()


def main():
    fresh = connect(DB)
    from sales_api import capacity as _cap, pricing as _pricing, reserved as _reserved
    from sales_api.db import migrate as _migrate
    _migrate(fresh)
    _pricing.seed_pricing(fresh)
    _reserved.seed_reserved(fresh, NOW)
    _cap.seed_plan(fresh)
    _cap.seed_capacity_config(fresh)
    _cap.set_config(fresh, "sales_enabled", "true")
    fresh.close()
    conn = connect(DB)
    out = {"accounts": {}}
    client = make_client(JmapEmulator())

    for name, state in (("r5ui01", "EXECUTING"), ("r5ui02", "UNKNOWN"),
                        ("r5ui03", "MANUAL")):
        acct = provision_account(conn, name, client)
        deletion_case(conn, acct, state)
        out["accounts"][name] = {"token": renewal_token(conn, name),
                                 "deletion_execution_state": state}

    acct = provision_account(conn, "r5ui04", client)
    conn.execute("UPDATE subscriptions SET expires_at=?, lifecycle_status='SUSPENDED' "
                 "WHERE account_id=?",
                 ((NOW - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), acct["id"]))
    conn.commit()
    out["accounts"]["r5ui04"] = {"token": renewal_token(conn, "r5ui04"),
                                 "lifecycle_status": "SUSPENDED"}

    Path("/r5ui/ui-states.json").write_text(json.dumps(out, indent=1))
    print("SEEDED", json.dumps({k: sorted(v) for k, v in out["accounts"].items()}))


if __name__ == "__main__":
    main()
