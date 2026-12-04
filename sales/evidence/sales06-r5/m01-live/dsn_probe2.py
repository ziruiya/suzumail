"""SALES-06 R5 / M-01 probe part 2.

(a) Submission arm with step-by-step transcript.
(b) Capture the full raw DSN from the sender mailbox (IMAP).
(c) Restore the target via a real renewal and prove neither probe
    message was ingested during SUSPENDED.
"""
from __future__ import annotations

import imaplib
import smtplib
import ssl
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/app")

from sales_api import lifecycle, orders  # noqa: E402
from sales_api.db import connect  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = "http://127.0.0.1:19083"
ADMIN = StalwartClient(API, "admin", "R5-Live-Admin-42")
DOMAIN = "p0.local"
WORK = Path("/r5work")
SENDER = "r5sender"
TARGET = "r5target"
PW = "R5-Probe-Pass-42!"


def now():
    return datetime.now(timezone.utc)


def submission_arm():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    msg = (f"From: {SENDER}@{DOMAIN}\r\nTo: {TARGET}@{DOMAIN}\r\n"
           f"Subject: R5-DSN-SUBMISSION\r\n\r\nsubmission arm body\r\n")
    # The fresh bootstrap instance's 587 listener does not complete
    # a handshake (default TLS config); the implicit-TLS submissions
    # listener on 465 is the working submission entry.
    s = smtplib.SMTP_SSL("127.0.0.1", 1465, timeout=25, context=ctx)
    print("connect banner ok (465 implicit TLS)", flush=True)
    print("ehlo:", s.ehlo()[0], flush=True)
    print("login:", s.login(f"{SENDER}@{DOMAIN}", PW), flush=True)
    refused = s.sendmail(f"{SENDER}@{DOMAIN}", [f"{TARGET}@{DOMAIN}"], msg)
    print("SUBMISSION sendmail refused =", refused, flush=True)
    s.quit()


def capture_dsn_raw():
    m = imaplib.IMAP4_SSL("127.0.0.1", 18996, ssl_context=ssl._create_unverified_context())
    m.login(f"{SENDER}@{DOMAIN}", PW)
    m.select("INBOX")
    typ, data = m.search(None, "ALL")
    print("sender message ids:", data, flush=True)
    for num in data[0].split():
        typ, msg = m.fetch(num, "(RFC822)")
        raw = msg[0][1].decode("utf-8", "replace")
        if "Failed to deliver" in raw or "MAILER-DAEMON" in raw:
            (WORK / "dsn-raw.eml").write_text(raw)
            print("=== RAW DSN SAVED len:", len(raw), "===", flush=True)
            print(raw[:3500], flush=True)
    m.logout()


def restore_and_check():
    conn = connect(WORK / "sales.db")
    target = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=?", (TARGET,)).fetchone())
    t = now()
    order_no = orders.create_order(
        conn, customer_id=target["customer_id"], normalized_address=TARGET,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=20_000_000_000,
        idempotency_key="r5-dsn-restore-2", now=t, order_type="RENEWAL",
        quote_id=None)
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?",
                 (target["id"], order_no))
    conn.commit()
    assert orders.mark_paid(conn, order_no, t)
    lifecycle.enqueue_renewal(conn, order_no, t)
    done = lifecycle.run_due_renewals(conn, ADMIN, "r5-dsn", t, DOMAIN)
    print("RENEWAL DONE:", done, flush=True)
    sub = lifecycle._latest_subscription(conn, target["id"])
    print("TARGET STATE AFTER:", sub["lifecycle_status"], flush=True)

    m = imaplib.IMAP4_SSL("127.0.0.1", 18996, ssl_context=ssl._create_unverified_context())
    m.login(f"{TARGET}@{DOMAIN}", PW)
    m.select("INBOX")
    typ, data = m.search(None, "ALL")
    subjects = []
    for num in data[0].split():
        typ, msg = m.fetch(num, "(BODY[HEADER.FIELDS (SUBJECT)])")
        subjects.append(msg[0][1].decode("utf-8", "replace").strip())
    print("TARGET SUBJECTS:", subjects, flush=True)
    joined = " ".join(subjects)
    print("MARKER PORT25 INGESTED:", "R5-DSN-PORT25" in joined, flush=True)
    print("MARKER SUBMISSION INGESTED:", "R5-DSN-SUBMISSION" in joined, flush=True)
    m.logout()


if __name__ == "__main__":
    submission_arm()
    capture_dsn_raw()
    restore_and_check()
