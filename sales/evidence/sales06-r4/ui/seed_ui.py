"""Seed the five SALES-06 UI-review states into the test-stack DB.

States (all on the genuine storefront/renewal surfaces):
  ui01  price lock ACTIVE            -> Renew page: 按锁定价格
  ui02  price lock PENDING_VERIF.    -> Renew page: 锁价待核验
  ui03  subscription GRACE           -> Renew page: 宽限期 notice
  ui04  subscription DELETION_PENDING-> Renew page: 等待删除审批 notice
  ui05  renewal order paid across the original quote's validity,
        driven through the real R4 M-08 gate -> fulfillment
        MANUAL_REVIEW -> Result page: provision_failed (人工处理)

Writes /r4ui/ui-states.json with the renewal tokens, the ui05
session id and order number for the screenshot driver.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/sales/backend")
sys.path.insert(0, "/sales/backend/tests")

from sales_api import lifecycle, orders, pricing, provisioning, storefront  # noqa: E402
from sales_api.db import connect  # noqa: E402
from jmap_emulator import JmapEmulator, make_client  # noqa: E402
from test_provisioning import make_paid_order  # noqa: E402

DB = sys.argv[1] if len(sys.argv) > 1 else "/r4ui/stack/sales.db"
NOW = datetime.now(timezone.utc)
DOMAIN = "nopei.com"       # public brand domain (renewal-access emails)
PROV_DOMAIN = "p0.local"   # emulator/server domain for provisioning calls


def provision_account(conn, name, client, with_quote=False):
    print("SEEDING", name, flush=True)
    fx = make_paid_order(conn, address=name, now=NOW)
    if with_quote:
        quote = pricing.quote(conn, name, "month", NOW)
        conn.execute("UPDATE orders SET quote_id=? WHERE order_no=?",
                     (quote.quote_id, fx["order_no"]))
        conn.commit()
    status = provisioning.run_job(conn, client, fx["job_id"], "ui-seed", NOW, PROV_DOMAIN)
    assert status == "SUCCEEDED", (name, status)
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=?", (name,)).fetchone())
    return account


def renewal_token(conn, name):
    assert storefront.request_renewal_access(
        conn, f"{name}@{DOMAIN}", "127.0.0.1", NOW) == "accepted"
    row = conn.execute(
        "SELECT payload_json FROM notification_outbox "
        "WHERE kind='RENEWAL_ACCESS' ORDER BY rowid DESC LIMIT 1").fetchone()
    return json.loads(row["payload_json"])["token"]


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
    # One shared emulator for all accounts: principal ids must be
    # unique across the DB (a fresh emulator per account re-issues
    # "a1" and provisioning dies on the uniqueness constraint).
    client = make_client(JmapEmulator())

    acct = provision_account(conn, "ui01", client, with_quote=True)
    lock = lifecycle.get_price_lock(conn, acct["id"])
    assert lock and lock["price_lock_status"] == "ACTIVE", lock
    out["accounts"]["ui01"] = {"token": renewal_token(conn, "ui01")}

    acct = provision_account(conn, "ui02", client, with_quote=True)
    conn.execute("UPDATE price_locks SET price_lock_status='PENDING_VERIFICATION' "
                 "WHERE account_id=?", (acct["id"],))
    conn.commit()
    out["accounts"]["ui02"] = {"token": renewal_token(conn, "ui02")}

    acct = provision_account(conn, "ui03", client)
    conn.execute("DELETE FROM price_locks WHERE account_id=?", (acct["id"],))
    conn.execute("UPDATE subscriptions SET expires_at=?, lifecycle_status='GRACE' "
                 "WHERE account_id=?",
                 ((NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), acct["id"]))
    conn.commit()
    out["accounts"]["ui03"] = {"token": renewal_token(conn, "ui03")}

    acct = provision_account(conn, "ui04", client)
    conn.execute("DELETE FROM price_locks WHERE account_id=?", (acct["id"],))
    conn.execute("UPDATE subscriptions SET expires_at=?, lifecycle_status='DELETION_PENDING' "
                 "WHERE account_id=?",
                 ((NOW - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ"), acct["id"]))
    conn.commit()
    out["accounts"]["ui04"] = {"token": renewal_token(conn, "ui04")}

    # ui05: real crossed-quote renewal through the R4 M-08 gate.
    acct = provision_account(conn, "ui05", client)
    conn.execute("DELETE FROM price_locks WHERE account_id=?", (acct["id"],))
    conn.commit()
    session_id = storefront.new_session(conn, NOW)
    session = storefront.get_session(conn, session_id, NOW)
    storefront.bind_renewal_token(conn, session, renewal_token(conn, "ui05"), NOW)
    storefront.save_session(conn, session, NOW)
    view = storefront.create_renewal_order(
        conn, session, term_code="month", idempotency_key="ui05-order", now=NOW)
    order_no = view["order_no"]
    paid_at = NOW + timedelta(minutes=20)  # quote TTL is 15 minutes
    assert orders.mark_paid(conn, order_no, paid_at)
    lifecycle.enqueue_renewal(conn, order_no, paid_at)
    done = lifecycle.run_due_renewals(conn, client, "ui-seed", paid_at, PROV_DOMAIN)
    order = orders.get_order(conn, order_no)
    assert done == 0 and order["fulfillment_status"] == "MANUAL_REVIEW", (
        done, order["fulfillment_status"])
    out["accounts"]["ui05"] = {"session_id": session_id, "order_no": order_no}

    Path("/r4ui/ui-states.json").write_text(json.dumps(out, indent=1))
    print("SEEDED", json.dumps({k: sorted(v) for k, v in out["accounts"].items()}))


if __name__ == "__main__":
    main()
