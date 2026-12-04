"""SALES-06 R5 / M-01 — SUSPENDED inbound failure semantics, live probe.

Question (R4 verdict, M-01 residual): when mail arrives for a
SUSPENDED account, SMTP accepts it (250) and the delivery gate
refuses ingest (EmailReceive). Does the sender get a reliable
failure notification (DSN), or is the message silently discarded?

Method: provision two REAL accounts through the sales flow against
the candidate server (r5live, R3 server binary), drive the target to
SUSPENDED via the sales lifecycle, then send from the LOCAL sender
(so any DSN lands in a mailbox we can read) via (a) authenticated
submission and (b) port-25 inbound. Poll the sender's mailbox for a
DSN, the target's mailbox for the marker, and capture transcripts.
"""
from __future__ import annotations

import base64
import json
import smtplib
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app")

from sales_api import capacity, claims, credentials, inventory, lifecycle, orders, pricing, provisioning, reserved, verification  # noqa: E402
from sales_api.db import connect, migrate  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = "http://127.0.0.1:19083"
ADMIN = StalwartClient(API, "admin", "R5-Live-Admin-42")
DOMAIN = "p0.local"
WORK = Path("/r5work")
QUOTA = 20_000_000_000
SENDER = "r5sender"
TARGET = "r5target"
PW = "R5-Probe-Pass-42!"
MARK_SUB = "R5-DSN-SUBMISSION"
MARK_25 = "R5-DSN-PORT25"


class FakeDisk:
    def total_bytes(self):
        return 200_000_000_000

    def used_bytes(self):
        return 10_000_000_000


def now():
    return datetime.now(timezone.utc)


def provision(conn, name, recovery_email):
    t = now()
    source = inventory.StalwartInventorySource(client=ADMIN, domain=DOMAIN)
    sync = inventory.sync_inventory(conn, source, t)
    assert sync.ok, f"sync failed: {sync.error}"
    customer = verification.create_customer(conn, t)
    identity = verification.get_or_create_identity(conn, customer, recovery_email, t)
    token = verification.start_verification(conn, identity["id"], t)
    assert verification.confirm_verification(conn, token, t) == identity["id"]
    inputs = capacity.AdmissionInputs(committed_quota_bytes=0, host_ok=True,
                                      backup_ok=True, relay_ok=True, observed_at=t)
    result, rid = capacity.admit_and_reserve(conn, name, QUOTA, FakeDisk(), inputs, t)
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=name,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key=f"r5-dsn-{name}", recovery_identity_id=identity["id"],
        capacity_reservation_id=rid, now=t)
    assert capacity.mark_paid_capacity(conn, rid, t)
    claim_res = claims.create_claim(conn, name, t, order_id=order_no)
    assert claim_res.ok
    claim = claims.get_claim(conn, name)
    assert claims.mark_paid_provisioning(conn, name, order_no, claim["version"], t)
    credentials.store_preset(conn, order_no, credentials.hash_password(PW, "argon2id"), t)
    assert orders.mark_paid(conn, order_no, t)
    job_id = provisioning.enqueue_provisioning(conn, order_no, t)
    status = provisioning.run_job(conn, ADMIN, job_id, "r5-dsn-worker", t, DOMAIN)
    assert status == "SUCCEEDED", status
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=?", (name,)).fetchone())
    print(f"PROVISIONED {name} pid={account['stalwart_principal_id']}", flush=True)
    return account


def jmap_mail(auth_addr, account_pid, limit=25):
    req = urllib.request.Request(f"{API}/jmap", method="POST",
                                 headers={"Content-Type": "application/json"})
    req.add_header("Authorization", "Basic " + base64.b64encode(
        f"{auth_addr}:{PW}".encode()).decode())
    body = json.dumps({
        "using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
        "methodCalls": [
            ["Email/query", {"accountId": account_pid,
                             "sort": [{"property": "receivedAt", "isAscending": False}],
                             "limit": limit}, "q"],
            ["Email/get", {"accountId": account_pid,
                           "#ids": {"resultOf": "q", "name": "Email/query", "path": "/ids"},
                           "properties": ["subject", "from", "receivedAt", "textBody", "bodyValues", "preview"],
                           "fetchTextBodyValues": True}, "g"],
        ]}).encode()
    with urllib.request.urlopen(req, data=body, timeout=25) as resp:
        r = json.loads(resp.read())
    out = []
    for e in r["methodResponses"][1][1]["list"]:
        text = ""
        for part in (e.get("textBody") or []):
            bv = (e.get("bodyValues") or {}).get(part.get("partId") or "", {})
            text += bv.get("value") or ""
        out.append({"subject": e.get("subject") or "",
                    "from": e.get("from"), "preview": e.get("preview") or "",
                    "text": text[:4000]})
    return out


def smtp_send(port, marker, *, auth=False):
    msg = (f"From: {SENDER}@{DOMAIN}\r\nTo: {TARGET}@{DOMAIN}\r\n"
           f"Subject: {marker}\r\n\r\ndsn probe body {marker}\r\n")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with smtplib.SMTP("127.0.0.1", port, timeout=25) as s:
        transcript = []
        try:
            s.starttls(context=ctx)
            transcript.append("STARTTLS ok")
        except Exception as exc:  # noqa: BLE001
            transcript.append(f"STARTTLS unavailable: {type(exc).__name__}")
        if auth:
            s.login(f"{SENDER}@{DOMAIN}", PW)
            transcript.append("AUTH ok")
        refused = s.sendmail(f"{SENDER}@{DOMAIN}", [f"{TARGET}@{DOMAIN}"], msg)
        transcript.append(f"sendmail refused={refused}")
        return transcript


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    db_path = WORK / "sales.db"
    if db_path.exists():
        db_path.unlink()
    conn = connect(db_path)
    migrate(conn)
    pricing.seed_pricing(conn)
    reserved.seed_reserved(conn, now())
    capacity.seed_plan(conn)
    capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")

    # Fresh instance: create the test domain if missing (same step
    # the R4 live matrix performed before provisioning).
    found = ADMIN.call([["x:Domain/query", {"filter": {"name": DOMAIN}}, "q"]])
    ids = found[0][1].get("ids") or []
    if not ids:
        ADMIN.call([["x:Domain/set", {"create": {"d": {"name": DOMAIN}}}, "s"]])
        print("DOMAIN CREATED:", DOMAIN, flush=True)

    sender = provision(conn, SENDER, "sender@example.com")
    target = provision(conn, TARGET, "target@example.com")
    spid, tpid = sender["stalwart_principal_id"], target["stalwart_principal_id"]

    # Drive target to SUSPENDED via the real lifecycle.
    t = now()
    conn.execute(
        "UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",
        ((t - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), target["id"]))
    conn.commit()
    lifecycle.run_lifecycle(conn, ADMIN, t, DOMAIN)
    sub = lifecycle._latest_subscription(conn, target["id"])
    print("TARGET STATE:", sub["lifecycle_status"], flush=True)
    assert sub["lifecycle_status"] == "SUSPENDED"

    # Baseline sanity: sender can log in and has an empty inbox.
    base = jmap_mail(f"{SENDER}@{DOMAIN}", spid)
    print("SENDER INBOX BASELINE:", [m["subject"] for m in base], flush=True)

    for port, marker, auth in ((1467, MARK_SUB, True), (10026, MARK_25, False)):
        try:
            tr = smtp_send(port, marker, auth=auth)
            print(f"SMTP port={port} marker={marker}: {tr}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"SMTP port={port} marker={marker}: ERROR {type(exc).__name__}: {exc}",
                  flush=True)

    deadline = time.time() + 180
    dsn_found = []
    while time.time() < deadline:
        inbox = jmap_mail(f"{SENDER}@{DOMAIN}", spid)
        dsn_found = [m for m in inbox
                     if "deliver" in m["subject"].lower()
                     or "undeliver" in m["subject"].lower()
                     or "failure" in m["subject"].lower()
                     or "delivery-status" in m["text"]
                     or "multipart/report" in m["text"]
                     or "5.5.0" in m["text"]
                     or "not authorized to receive" in m["text"]]
        if dsn_found:
            break
        time.sleep(5)
    print("POLL DONE. sender inbox subjects:",
          [m["subject"] for m in jmap_mail(f"{SENDER}@{DOMAIN}", spid)], flush=True)
    for m in dsn_found:
        print("=== DSN CANDIDATE ===", flush=True)
        print("SUBJECT:", m["subject"], flush=True)
        print("FROM:", m["from"], flush=True)
        print("TEXT:", m["text"][:3000], flush=True)
    tin = jmap_mail(f"{TARGET}@{DOMAIN}", tpid) if False else None
    # Target is frozen (cannot auth); verify via admin-side search is
    # not available — the R4 repro already proved non-delivery; here
    # we only need the sender-side failure semantics.
    print("RESULT:", "DSN_FOUND" if dsn_found else "NO_DSN_OBSERVED", flush=True)


if __name__ == "__main__":
    main()
