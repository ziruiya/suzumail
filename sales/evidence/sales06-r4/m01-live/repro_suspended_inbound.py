"""Repro: does inbound port-25 mail sent while SUSPENDED ever land?"""
import json, smtplib, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app")
from sales_api import lifecycle, orders  # noqa: E402
from sales_api.db import connect  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = "http://127.0.0.1:19082"
ADMIN = StalwartClient(API, "admin", "R4-Live-Admin-42")
DOMAIN = "p0.local"
ADDR = "r4probe@p0.local"
PW = "R4-Matrix-Pass-42!"
MARKER = "R4-REPRO-SUSP-INBOUND"

conn = connect(Path("/r4live/lmwork/sales.db"))
account = dict(conn.execute(
    "SELECT * FROM mail_accounts WHERE normalized_address='r4probe'").fetchone())
t = datetime.now(timezone.utc)
conn.execute(
    "UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",
    ((t - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), account["id"]))
conn.commit()
lifecycle.run_lifecycle(conn, ADMIN, t, DOMAIN)
sub = lifecycle._latest_subscription(conn, account["id"])
print("STATE:", sub["lifecycle_status"], flush=True)
assert sub["lifecycle_status"] == "SUSPENDED"

with smtplib.SMTP("127.0.0.1", 10025, timeout=25) as s:
    refused = s.sendmail("ext@other.local", [ADDR],
                         f"From: ext@other.local\r\nTo: {ADDR}\r\nSubject: {MARKER}\r\n\r\nrepro\r\n")
print("SMTP REFUSED:", refused, flush=True)

t = datetime.now(timezone.utc)
order_no = orders.create_order(
    conn, customer_id=account["customer_id"], normalized_address="r4probe",
    plan_code="mail20", plan_version=1, duration_months=1,
    amount_minor=990, currency="CNY", quota_bytes=account["quota_bytes"],
    idempotency_key="repro-renewal", now=t, order_type="RENEWAL")
conn.execute("UPDATE orders SET account_id=? WHERE order_no=?", (account["id"], order_no))
assert orders.mark_paid(conn, order_no, t)
lifecycle.enqueue_renewal(conn, order_no, t)
done = lifecycle.run_due_renewals(conn, ADMIN, "repro", t, DOMAIN)
print("RENEWAL DONE:", done, flush=True)

# poll inbox via basic-auth JMAP (account restored)
import base64, urllib.request
def subjects():
    req = urllib.request.Request(f"{API}/jmap", method="POST", headers={"Content-Type": "application/json"})
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{ADDR}:{PW}".encode()).decode())
    body = json.dumps({"using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
                       "methodCalls": [["Email/query", {"accountId": account["stalwart_principal_id"], "sort": [{"property": "receivedAt", "isAscending": False}], "limit": 25}, "q"],
                                       ["Email/get", {"accountId": account["stalwart_principal_id"], "#ids": {"resultOf": "q", "name": "Email/query", "path": "/ids"}, "properties": ["subject"]}, "g"]]}).encode()
    with urllib.request.urlopen(req, data=body, timeout=25) as resp:
        r = json.loads(resp.read())
    return [e.get("subject") or "" for e in r["methodResponses"][1][1]["list"]]

deadline = time.time() + 150
found = False
while time.time() < deadline:
    subs = subjects()
    if any(MARKER in s for s in subs):
        found = True
        break
    time.sleep(5)
print("MARKER FOUND:", found, flush=True)
print("SUBJECTS:", subjects(), flush=True)
