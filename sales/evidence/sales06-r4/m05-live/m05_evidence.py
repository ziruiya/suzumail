"""SALES-06 R3 M-05-R1 deletion isolation live evidence (p0 test stack only).

Runs INSIDE the p0 container network on UMIDORI. Drives the real sales
backend code (provisioning.run_job + lifecycle.run_lifecycle /
approve_deletion / execute_deletion) against the real Stalwart, seeds
user data over real user JMAP/SMTP, deletes via the sales deletion
case path, re-provisions the same address to a new tenant, and asserts
isolation item by item. Prints one JSON object per evidence line.
"""
from __future__ import annotations

import base64
import hashlib
import imaplib
import json
import os
import smtplib
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app")

from sales_api import capacity, claims, credentials, inventory, lifecycle, orders, pricing, provisioning, reserved, verification  # noqa: E402
from sales_api.db import connect, migrate  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = os.environ["SALES_STALWART_API_URL"].rstrip("/")
ADMIN = (os.environ["SALES_STALWART_API_USER"], os.environ["SALES_STALWART_API_PASSWORD"])
HOST = os.environ.get("SALES_LIVE_IMAP_HOST", "suzumail-p0-stalwart")
DOMAIN = os.environ.get("SALES_LIVE_DOMAIN", "p0.local")
NAME = "m05probe"
ADDR = f"{NAME}@{DOMAIN}"
OLD_PW = "M05-Old-Pass-42!"
NEW_PW = "M05-New-Pass-99!"
QUOTA = 20_000_000_000
MARKER_SUBJECT = "M05SECRET-OLD-RULE"
ATTACH_BODY = b"M05-OLD-ATTACHMENT-CONTENT-0123456789"
ATTACH_SHA = hashlib.sha256(ATTACH_BODY).hexdigest()

OUT: list[dict] = []


def ev(tag, status, detail=""):
    OUT.append({"tag": tag, "status": status, "detail": str(detail)[:600]})
    print(json.dumps(OUT[-1], ensure_ascii=False), flush=True)


def now():
    return datetime.now(timezone.utc)


def http(method, url, auth=None, data=None, form=None, raw=None, ctype=None, headers_extra=None):
    body, headers = None, {}
    if data is not None:
        body = json.dumps(data).encode(); headers["Content-Type"] = "application/json"
    if form is not None:
        body = urllib.parse.urlencode(form).encode(); headers["Content-Type"] = "application/x-www-form-urlencoded"
    if raw is not None:
        body = raw; headers["Content-Type"] = ctype or "application/octet-stream"
    if headers_extra:
        headers.update(headers_extra)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}".encode()


def jmap(auth, calls, using=None):
    status, raw = http("POST", f"{API}/jmap", auth=auth, data={
        "using": using or ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
        "methodCalls": calls})
    if status != 200:
        raise RuntimeError(f"jmap HTTP {status}: {raw[:200]!r}")
    return json.loads(raw)


def args_of(resp, method):
    for entry in resp["methodResponses"]:
        if entry[0] == method:
            return entry[1]
        if entry[0] == "error":
            raise RuntimeError(f"method error: {entry[1]}")
    raise RuntimeError(f"missing {method}")


def session_account(auth):
    status, raw = http("GET", f"{API}/jmap/session", auth=auth)
    if status != 200:
        raise RuntimeError(f"session HTTP {status}")
    sess = json.loads(raw)
    return sess, next(iter(sess["accounts"]))


def user_call(auth, acct, method, args, using=None):
    return jmap(auth, [[method, {**args, "accountId": acct}, "c"]], using=using)


def upload_blob(auth, acct, content: bytes, ctype: str) -> str:
    status, raw = http("POST", f"{API}/jmap/upload/{acct}", auth=auth, raw=content, ctype=ctype)
    if status not in (200, 201):
        raise RuntimeError(f"upload HTTP {status}: {raw[:200]!r}")
    return json.loads(raw)["blobId"]


def smtp_send(address, password, to_addr, subject, body="x", attach=False):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    with smtplib.SMTP_SSL(HOST, 465, context=ctx, timeout=25) as s:
        s.login(address, password)
        if attach:
            b64 = base64.b64encode(ATTACH_BODY).decode()
            msg = (f"From: {address}\r\nTo: {to_addr}\r\nSubject: {subject}\r\n"
                   "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=BB\r\n\r\n"
                   "--BB\r\nContent-Type: text/plain\r\n\r\nseed body\r\n"
                   "--BB\r\nContent-Type: application/octet-stream\r\n"
                   "Content-Transfer-Encoding: base64\r\n"
                   "Content-Disposition: attachment; filename=m05-old.bin\r\n\r\n"
                   f"{b64}\r\n--BB--\r\n")
        else:
            msg = f"From: {address}\r\nTo: {to_addr}\r\nSubject: {subject}\r\n\r\n{body}\r\n"
        s.sendmail(address, [to_addr], msg)


def imap_login_ok(address, password) -> bool:
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    try:
        with imaplib.IMAP4_SSL(HOST, 993, ssl_context=ctx) as m:
            m.login(address, password); return True
    except Exception:
        return False


def bearer_status(token) -> int:
    status, _ = http("POST", f"{API}/jmap", data={
        "using": ["urn:ietf:params:jmap:core"],
        "methodCalls": [["Core/echo", {"x": 1}, "e"]]},
        headers_extra={"Authorization": f"Bearer {token}"})
    return status


class FakeDisk:
    def total_bytes(self): return 2_000_000_000_000
    def used_bytes(self): return 100_000_000_000


WORK = Path(os.environ.get("M05_WORK", "/tmp/m05work"))
PHASE = os.environ.get("M05_PHASE", "all")
STATE = WORK / "state.json"


def fresh_conn():
    WORK.mkdir(parents=True, exist_ok=True)
    conn = connect(WORK / "sales.db"); migrate(conn)
    pricing.seed_pricing(conn); reserved.seed_reserved(conn, now())
    capacity.seed_plan(conn); capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")
    return conn


ADMIN_CLIENT = StalwartClient(API, ADMIN[0], ADMIN[1])


def build_and_provision(conn, password, recovery_email, tag):
    t = now()
    source = inventory.StalwartInventorySource(client=ADMIN_CLIENT, domain=DOMAIN)
    sync = inventory.sync_inventory(conn, source, t)
    assert sync.ok, f"sync failed: {sync.error}"
    customer = verification.create_customer(conn, t)
    identity = verification.get_or_create_identity(conn, customer, recovery_email, t)
    token = verification.start_verification(conn, identity["id"], t)
    assert verification.confirm_verification(conn, token, t) == identity["id"]
    inputs = capacity.AdmissionInputs(committed_quota_bytes=0, host_ok=True,
                                      backup_ok=True, relay_ok=True, observed_at=t)
    result, rid = capacity.admit_and_reserve(conn, NAME, QUOTA, FakeDisk(), inputs, t)
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=NAME,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key=f"m05-{tag}", recovery_identity_id=identity["id"],
        capacity_reservation_id=rid, now=t)
    assert capacity.mark_paid_capacity(conn, rid, t)
    claim_res = claims.create_claim(conn, NAME, t, order_id=order_no)
    if not claim_res.ok:
        # resale path: claim is TOMBSTONE/RELEASED -> convert via paid flow
        claim = claims.get_claim(conn, NAME)
        ev(f"{tag} pre-claim state", "INFO", f"type={claim['claim_type']} status={claim['claim_status']}")
        ok = claims.mark_paid_provisioning(conn, NAME, order_no, claim["version"], t)
        assert ok, "mark_paid_provisioning on tombstone claim failed"
    else:
        claim = claims.get_claim(conn, NAME)
        assert claims.mark_paid_provisioning(conn, NAME, order_no, claim["version"], t)
    credentials.store_preset(conn, order_no, credentials.hash_password(password, "argon2id"), t)
    assert orders.mark_paid(conn, order_no, t)
    job_id = provisioning.enqueue_provisioning(conn, order_no, t)
    status = provisioning.run_job(conn, ADMIN_CLIENT, job_id, "m05-worker", t, DOMAIN)
    job = provisioning.get_job(conn, job_id)
    return status, order_no, (job or {}).get("stalwart_principal_id")


def mailbox_id(auth, acct, role):
    r = user_call(auth, acct, "Mailbox/query", {"filter": {"role": role}}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    ids = args_of(r, "Mailbox/query").get("ids") or []
    return ids[0] if ids else None


def all_email_ids(auth, acct):
    r = user_call(auth, acct, "Email/query", {}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    return args_of(r, "Email/query").get("ids") or []



def phase_b(baseline) -> int:
    st = json.loads(STATE.read_text())
    pid_old = st["pid_old"]; acct_old = st["acct_old"]
    email_ids = st["email_ids"]; attach_blob = st["attach_blob"]
    sieve_id = st["sieve_id"]; contact_id = st["contact_id"]; event_id = st["event_id"]
    app_secret = st["app_secret"]; api_key_secret = st["api_key_secret"]
    access_old = st["access_old"]; refresh_old = st["refresh_old"]
    oauth_client = st["oauth_client"]
    conn = fresh_conn()
    acct_row = dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?", (st["acct_id"],)).fetchone())
    tomb = conn.execute("SELECT * FROM tombstones WHERE normalized_address=?", (NAME,)).fetchone()
    ev("PB tombstone carried over", "PASS" if tomb and tomb["reuse_allowed"] == 1 else "FAIL",
       f"epoch={tomb['ownership_epoch'] if tomb else '-'}")

    # ============ Phase 3: resale to new tenant via sales provisioning ====
    status2, order2, pid_new = build_and_provision(conn, NEW_PW, "m05-new-buyer@example.com", "new")
    ev("P3 sales provisioning new tenant (same address)", "PASS" if status2 == "SUCCEEDED" and pid_new and pid_new != pid_old else "FAIL",
       f"status={status2} pid_new={pid_new}")
    new_row = conn.execute("SELECT * FROM mail_accounts WHERE order_id=?", (order2,)).fetchone()
    ev("P3 ownership epoch incremented", "PASS" if new_row and new_row["ownership_epoch"] == acct_row["ownership_epoch"] + 1 else "FAIL",
       f"old_epoch={acct_row['ownership_epoch']} new_epoch={new_row['ownership_epoch'] if new_row else '-'}")
    new_auth = (ADDR, NEW_PW)
    _, acct_new = session_account(new_auth)
    ev("P3 new tenant JMAP session", "PASS", f"accountId={acct_new} differs_from_old={acct_new != acct_old}")

    # ============ Phase 4: isolation assertions ==========================
    ids_new = all_email_ids(new_auth, acct_new)
    ev("A1 new tenant email list empty", "PASS" if ids_new == [] else "FAIL", f"ids={ids_new}")
    r = user_call(new_auth, acct_new, "Email/get", {"ids": email_ids, "properties": ["id"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    nf = args_of(r, "Email/get").get("notFound") or []
    ev("A2 old email ids notFound for new tenant", "PASS" if sorted(nf) == sorted(email_ids) else "FAIL", f"notFound={nf}")
    if attach_blob:
        st, _ = http("GET", f"{API}/jmap/download/{acct_new}/{urllib.parse.quote(attach_blob, safe='')}/m05-old.bin", auth=new_auth)
        ev("A3 old attachment blob unreachable for new tenant", "PASS" if st != 200 else "FAIL", f"http={st}")
        r = user_call(new_auth, acct_new, "Blob/lookup", {"blobIds": [attach_blob]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:blob"])
        look = args_of(r, "Blob/lookup")
        ev("A3b old blob lookup empty for new tenant", "PASS" if not (look.get("found") or {}) else "FAIL", str(look)[:200])
    r = user_call(new_auth, acct_new, "ContactCard/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
    cids = args_of(r, "ContactCard/query").get("ids") or []
    ev("A4 new tenant contacts empty", "PASS" if cids == [] else "FAIL", f"ids={cids}")
    if contact_id:
        r = user_call(new_auth, acct_new, "ContactCard/get", {"ids": [contact_id]},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
        nf = args_of(r, "ContactCard/get").get("notFound") or []
        ev("A4b old contact id notFound", "PASS" if nf == [contact_id] else "FAIL", f"notFound={nf}")
    r = user_call(new_auth, acct_new, "CalendarEvent/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
    evids = args_of(r, "CalendarEvent/query").get("ids") or []
    ev("A5 new tenant calendar events empty", "PASS" if evids == [] else "FAIL", f"ids={evids}")
    if event_id:
        r = user_call(new_auth, acct_new, "CalendarEvent/get", {"ids": [event_id]},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
        nf = args_of(r, "CalendarEvent/get").get("notFound") or []
        ev("A5b old event id notFound", "PASS" if nf == [event_id] else "FAIL", f"notFound={nf}")
    r = user_call(new_auth, acct_new, "SieveScript/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:sieve"])
    sids = args_of(r, "SieveScript/query").get("ids") or []
    ev("A6 new tenant sieve scripts = initial state", "PASS" if sieve_id not in sids else "FAIL", f"ids={sids}")
    boxes = user_call(new_auth, acct_new, "Mailbox/query", {}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    box_ids = args_of(boxes, "Mailbox/query").get("ids") or []
    r = user_call(new_auth, acct_new, "Mailbox/get", {"ids": box_ids, "properties": ["id", "name", "role"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    box_names = sorted(b.get("name") for b in (args_of(r, "Mailbox/get").get("list") or []))
    ev("A6b new tenant mailboxes = defaults only (no OldRule)", "PASS" if "OldRule" not in box_names else "FAIL", f"boxes={box_names}")
    # old rule must not process new tenant mail
    smtp_send(ADDR, NEW_PW, ADDR, MARKER_SUBJECT + " trigger for new tenant")
    got = []
    for _ in range(12):
        time.sleep(2)
        got = all_email_ids(new_auth, acct_new)
        if got:
            break
    r = user_call(new_auth, acct_new, "Email/get", {"ids": got, "properties": ["id", "mailboxIds"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    inbox_new = mailbox_id(new_auth, acct_new, "inbox")
    in_inbox = bool(got) and all(inbox_new in (e.get("mailboxIds") or {}) for e in (args_of(r, "Email/get").get("list") or []))
    ev("A6c old sieve rule does NOT process new tenant mail (lands INBOX)",
       "PASS" if in_inbox else "FAIL", f"ids={got} inbox={inbox_new}")
    ev("A7 old main password rejected (JMAP classify)", "PASS" if ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW) == "AUTH_FAILED" else "FAIL",
       ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW))
    ev("A7b old main password rejected (IMAP)", "PASS" if not imap_login_ok(ADDR, OLD_PW) else "FAIL", "")
    ev("A8 old app password rejected (IMAP)", "PASS" if not imap_login_ok(ADDR, app_secret) else "FAIL", "")
    ev("A8b old app password rejected (JMAP session)", "PASS" if http("GET", f"{API}/jmap/session", auth=(ADDR, app_secret))[0] == 401 else "FAIL",
       f"http={http('GET', f'{API}/jmap/session', auth=(ADDR, app_secret))[0]}")
    if api_key_secret:
        st = http("GET", f"{API}/jmap/session", auth=(ADDR, api_key_secret))[0]
        ev("A8c old api key rejected (JMAP session)", "PASS" if st == 401 else "FAIL", f"http={st}")
    if access_old:
        st = bearer_status(access_old)
        ev("A9 old OAuth access token rejected", "PASS" if st in (401, 403) else "FAIL", f"http={st}")
    if refresh_old and oauth_client:
        st, _ = http("POST", f"{API}/auth/token", form={
            "grant_type": "refresh_token", "refresh_token": refresh_old, "client_id": oauth_client})
        ev("A9b old OAuth refresh token rejected", "PASS" if st in (400, 401) else "FAIL", f"http={st}")
    smtp_send(ADDR, NEW_PW, ADDR, "M05 new tenant own mail")
    own = []
    for _ in range(12):
        time.sleep(2)
        own = all_email_ids(new_auth, acct_new)
        if len(own) >= 2:
            break
    r = user_call(new_auth, acct_new, "Email/get", {"ids": own, "properties": ["id", "subject"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    subjects = sorted(str(e.get("subject")) for e in (args_of(r, "Email/get").get("list") or []))
    expect = sorted([MARKER_SUBJECT + " trigger for new tenant", "M05 new tenant own mail"])
    ev("A10 new tenant sees exactly own 2 mails (by subject; Stalwart reuses short email ids across tenants, id-string overlap is NOT leakage)",
       "PASS" if len(own) == 2 and subjects == expect else "FAIL", f"subjects={subjects}")

    # ============ Phase 5: cleanup =======================================
    try:
        ADMIN_CLIENT.delete_account(pid_new)
        ev("P5 cleanup new tenant principal deleted (admin, cleanup only)", "PASS" if ADMIN_CLIENT.get_account(pid_new) is None else "FAIL", "")
    except Exception as exc:  # noqa: BLE001
        ev("P5 cleanup", "FAIL", f"{type(exc).__name__}: {exc}")
    names = sorted(str(a.get("name")) for a in ADMIN_CLIENT.list_accounts())
    ev("P5 baseline restored", "PASS" if names == baseline else "FAIL", f"names={names} baseline={baseline}")

    fails = [e for e in OUT if e["status"] == "FAIL"]
    print(f"== M05 ISOLATION phase B: {len(fails)} FAIL ==", flush=True)
    return 1 if fails else 0


def main() -> int:
    baseline = sorted(str(a.get("name")) for a in ADMIN_CLIENT.list_accounts())
    ev("baseline accounts", "INFO", baseline)

    if PHASE == "b":
        return phase_b(baseline)
    conn = fresh_conn()
    # ============ Phase 1: old tenant via sales provisioning ============
    status, order1, pid_old = build_and_provision(conn, OLD_PW, "m05-old-buyer@example.com", "old")
    ev("P1 sales provisioning old tenant", "PASS" if status == "SUCCEEDED" and pid_old else "FAIL",
       f"status={status} pid={pid_old} order={order1}")
    acct_row = conn.execute("SELECT * FROM mail_accounts WHERE order_id=?", (order1,)).fetchone()
    ev("P1 sales account row", "INFO", f"epoch={acct_row['ownership_epoch']} status={acct_row['status']}")
    old_auth = (ADDR, OLD_PW)
    _, acct_old = session_account(old_auth)
    ev("P1 old tenant JMAP session", "PASS", f"accountId={acct_old}")

    # ---- seed: mailbox OldRule + sieve rule fileinto OldRule ----
    inbox_old = mailbox_id(old_auth, acct_old, "inbox")
    r = user_call(old_auth, acct_old, "Mailbox/set", {"create": {"m": {"name": "OldRule"}}}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    created = args_of(r, "Mailbox/set").get("created") or {}
    oldrule_box = created.get("m", {}).get("id")
    ev("P1 seed mailbox OldRule", "PASS" if oldrule_box else "FAIL", f"id={oldrule_box} raw={str(args_of(r,'Mailbox/set'))[:200]}")

    sieve_src = ('require ["fileinto"];\r\n'
                 f'if header :contains "Subject" "{MARKER_SUBJECT}" '
                 '{ fileinto "OldRule"; stop; }\r\n')
    sieve_blob = upload_blob(old_auth, acct_old, sieve_src.encode(), "application/sieve")
    r = user_call(old_auth, acct_old, "SieveScript/set",
                  {"create": {"s": {"name": "m05-old-rule", "blobId": sieve_blob}}},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:sieve"])
    sc = args_of(r, "SieveScript/set").get("created") or {}
    sieve_id = sc.get("s", {}).get("id")
    ev("P1 seed sieve script", "PASS" if sieve_id else "FAIL", f"id={sieve_id} raw={str(args_of(r,'SieveScript/set'))[:250]}")
    if sieve_id:
        r = user_call(old_auth, acct_old, "SieveScript/set",
                      {"update": {sieve_id: {"isActive": True}}},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:sieve"])
        upd = args_of(r, "SieveScript/set")
        ev("P1 sieve activated", "PASS" if sieve_id in (upd.get("updated") or {}) else "FAIL", str(upd)[:250])

    # ---- seed: 2 emails (1 with attachment via SMTP, 1 marker for sieve) ----
    smtp_send(ADDR, OLD_PW, ADDR, "M05 seed mail with attachment", attach=True)
    smtp_send(ADDR, OLD_PW, ADDR, MARKER_SUBJECT + " trigger", body="rule trigger")
    email_ids, marker_ids = [], []
    for _ in range(15):
        time.sleep(2)
        email_ids = all_email_ids(old_auth, acct_old)
        if len(email_ids) >= 2:
            break
    ev("P1 seed emails delivered", "PASS" if len(email_ids) >= 2 else "FAIL", f"ids={email_ids}")
    r = user_call(old_auth, acct_old, "Email/get",
                  {"ids": email_ids, "properties": ["id", "subject", "mailboxIds", "attachments", "blobId"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    emails = args_of(r, "Email/get").get("list") or []
    attach_blob, attach_email = None, None
    for e in emails:
        if e.get("attachments"):
            attach_email = e["id"]; attach_blob = e["attachments"][0]["blobId"]
        if MARKER_SUBJECT in str(e.get("subject")):
            marker_ids.append(e["id"])
            in_oldrule = oldrule_box in (e.get("mailboxIds") or {})
            ev("P1 sieve rule effective pre-deletion (fileinto OldRule)",
               "PASS" if in_oldrule else "FAIL", f"mailboxIds={e.get('mailboxIds')}")
    ev("P1 attachment present", "PASS" if attach_blob else "FAIL", f"email={attach_email} blob={attach_blob}")
    if attach_blob:
        st, raw = http("GET", f"{API}/jmap/download/{acct_old}/{urllib.parse.quote(attach_blob, safe='')}/m05-old.bin", auth=old_auth)
        got_sha = hashlib.sha256(raw).hexdigest() if st == 200 else ""
        ev("P1 attachment download + sha256", "PASS" if got_sha == ATTACH_SHA else "FAIL",
           f"http={st} sha_match={got_sha == ATTACH_SHA}")

    # ---- seed: contact + calendar event ----
    r = user_call(old_auth, acct_old, "AddressBook/get", {"ids": None},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
    books = args_of(r, "AddressBook/get").get("list") or []
    ab_id = books[0]["id"] if books else None
    contact_id = None
    if ab_id:
        r = user_call(old_auth, acct_old, "ContactCard/set",
                      {"create": {"c": {"@type": "Card", "version": "1.0",
                                        "addressBookIds": {ab_id: True},
                                        "name": {"components": [
                                            {"kind": "given", "value": "M05Old"},
                                            {"kind": "surname", "value": "Contact"}]},
                                        "emails": {"e1": {"address": "m05-contact@example.com"}}}}},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
        cc = args_of(r, "ContactCard/set")
        contact_id = (cc.get("created") or {}).get("c", {}).get("id")
        ev("P1 seed contact", "PASS" if contact_id else "FAIL", f"id={contact_id} raw={str(cc)[:250]}")
    else:
        ev("P1 seed contact", "FAIL", "no address book")

    r = user_call(old_auth, acct_old, "Calendar/get", {"ids": None},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
    cals = args_of(r, "Calendar/get").get("list") or []
    cal_id = cals[0]["id"] if cals else None
    event_id = None
    if cal_id:
        r = user_call(old_auth, acct_old, "CalendarEvent/set",
                      {"create": {"e": {"calendarIds": {cal_id: True},
                                        "title": "M05 Old Event",
                                        "start": "2027-03-01T10:00:00",
                                        "timeZone": "Asia/Tokyo",
                                        "duration": "PT1H",
                                        "status": "confirmed",
                                        "freeBusyStatus": "busy",
                                        "privacy": "public",
                                        "showWithoutTime": False}}},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
        ce = args_of(r, "CalendarEvent/set")
        event_id = (ce.get("created") or {}).get("e", {}).get("id")
        ev("P1 seed calendar event", "PASS" if event_id else "FAIL", f"id={event_id} raw={str(ce)[:300]}")
    else:
        ev("P1 seed calendar event", "FAIL", "no calendar")

    # ---- seed: app password + api key + oauth tokens ----
    r = jmap(old_auth, [["x:AppPassword/set", {"create": {"a": {"description": "m05-old"}}}, "c"]])
    app_secret = args_of(r, "x:AppPassword/set")["created"]["a"]["secret"]
    ev("P1 seed app password", "PASS" if app_secret else "FAIL", "secret issued (value not logged)")
    api_key_secret = None
    try:
        r = jmap(old_auth, [["x:ApiKey/set", {"create": {"k": {"description": "m05-old"}}}, "c"]])
        api_key_secret = args_of(r, "x:ApiKey/set")["created"]["k"]["secret"]
        ev("P1 seed api key", "PASS" if api_key_secret else "FAIL", "secret issued (value not logged)")
    except Exception as exc:  # noqa: BLE001
        ev("P1 seed api key", "LIMIT", f"{type(exc).__name__}: {str(exc)[:150]}")

    st, raw = http("POST", f"{API}/auth/register", data={
        "client_name": "m05-evidence", "redirect_uris": ["http://127.0.0.1/callback"],
        "grant_types": ["authorization_code", "urn:ietf:params:oauth:grant-type:device_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})
    oauth_client = json.loads(raw).get("client_id") if st in (200, 201) else None
    access_old = refresh_old = None
    if oauth_client:
        st, raw = http("POST", f"{API}/auth/device", form={
            "client_id": oauth_client, "scope": "openid profile email"})
        dev = json.loads(raw)
        st2, raw2 = http("POST", f"{API}/api/auth", data={
            "type": "authDevice", "accountName": ADDR, "accountSecret": OLD_PW,
            "code": dev["user_code"], "consent": True})
        if st2 == 200 and b'"verified"' in raw2:
            for _ in range(12):
                st3, raw3 = http("POST", f"{API}/auth/token", form={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": dev["device_code"], "client_id": oauth_client})
                if st3 == 200:
                    tok = json.loads(raw3); access_old, refresh_old = tok.get("access_token"), tok.get("refresh_token"); break
                time.sleep(2)
    ev("P1 seed oauth tokens", "PASS" if access_old else "FAIL", f"access={'yes' if access_old else 'no'} refresh={'yes' if refresh_old else 'no'} bearer_http={bearer_status(access_old) if access_old else '-'}")
    ev("P1 old credentials baseline login", "PASS" if ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW) == "SUCCESS" and imap_login_ok(ADDR, app_secret) else "FAIL",
       f"jmap={ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW)} imap_app={'ok' if imap_login_ok(ADDR, app_secret) else 'no'}")

    # ============ Phase 2: sales lifecycle -> deletion case -> execute ====
    sub = conn.execute("SELECT * FROM subscriptions WHERE account_id=?", (acct_row["id"],)).fetchone()
    t_exp = datetime.fromisoformat(sub["expires_at"].replace("Z", "+00:00"))
    for delta, label in ((1, "grace"), (10, "suspended"), (31, "deletion_pending")):
        tt = t_exp + timedelta(days=delta)
        counts = lifecycle.run_lifecycle(conn, ADMIN_CLIENT, tt, DOMAIN)
        ev(f"P2 lifecycle +{delta}d", "INFO", counts)
    case_list = lifecycle.list_deletion_cases(conn, "PENDING")
    ev("P2 deletion case PENDING", "PASS" if len(case_list) == 1 else "FAIL", f"cases={len(case_list)}")
    case = case_list[0]
    ok_appr = lifecycle.approve_deletion(conn, case["id"], "m05-operator", now())
    ev("P2 approve deletion (sales path)", "PASS" if ok_appr else "FAIL", f"case={case['id']}")
    res = lifecycle.execute_deletion(conn, ADMIN_CLIENT, case["id"], now())
    ev("P2 execute deletion (sales path)", "PASS" if res.get("ok") else "FAIL", res)
    case_after = conn.execute("SELECT * FROM deletion_cases WHERE id=?", (case["id"],)).fetchone()
    tomb = conn.execute("SELECT * FROM tombstones WHERE normalized_address=?", (NAME,)).fetchone()
    acct_after = conn.execute("SELECT status FROM mail_accounts WHERE id=?", (acct_row["id"],)).fetchone()
    manifest = lifecycle.list_deletion_manifest(conn)
    ev("P2 deletion ledger readback", "PASS" if (
        case_after["status"] == "EXECUTED" and case_after["execution_state"] == "CONFIRMED"
        and tomb and tomb["reuse_allowed"] == 1 and tomb["purged_at"] and tomb["purge_verified_at"]
        and acct_after["status"] == "DELETED") else "FAIL",
       f"case={case_after['status']}/{case_after['execution_state']} tomb_epoch={tomb['ownership_epoch'] if tomb else '-'} reuse={tomb['reuse_allowed'] if tomb else '-'} manifest_rows={len(manifest)} account={acct_after['status']}")
    ev("P2 principal gone (admin readback)", "PASS" if ADMIN_CLIENT.get_account(pid_old) is None else "FAIL",
       f"get_account({pid_old})=None expected")
    ev("P2 address owner none (admin readback)", "PASS" if ADMIN_CLIENT.find_address_owner(ADDR) is None else "FAIL", "")
    ev("P2 old login after deletion", "PASS" if ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW) == "AUTH_FAILED" else "FAIL",
       ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW))

    if PHASE == "a":
        STATE.write_text(json.dumps({
            "pid_old": pid_old, "order1": order1, "acct_id": acct_row["id"],
            "epoch_old": acct_row["ownership_epoch"], "acct_old": acct_old,
            "email_ids": email_ids, "attach_blob": attach_blob,
            "sieve_id": sieve_id, "contact_id": contact_id, "event_id": event_id,
            "app_secret": app_secret, "api_key_secret": api_key_secret,
            "access_old": access_old, "refresh_old": refresh_old,
            "oauth_client": oauth_client, "case_id": case["id"],
        }))
        ev("Phase A complete (state persisted for phase B)", "PASS", "")
        return 0

    # ============ Phase 3: resale to new tenant via sales provisioning ====
    status2, order2, pid_new = build_and_provision(conn, NEW_PW, "m05-new-buyer@example.com", "new")
    ev("P3 sales provisioning new tenant (same address)", "PASS" if status2 == "SUCCEEDED" and pid_new and pid_new != pid_old else "FAIL",
       f"status={status2} pid_new={pid_new}")
    new_row = conn.execute("SELECT * FROM mail_accounts WHERE order_id=?", (order2,)).fetchone()
    ev("P3 ownership epoch incremented", "PASS" if new_row and new_row["ownership_epoch"] == acct_row["ownership_epoch"] + 1 else "FAIL",
       f"old_epoch={acct_row['ownership_epoch']} new_epoch={new_row['ownership_epoch'] if new_row else '-'}")
    new_auth = (ADDR, NEW_PW)
    _, acct_new = session_account(new_auth)
    ev("P3 new tenant JMAP session", "PASS", f"accountId={acct_new} differs_from_old={acct_new != acct_old}")

    # ============ Phase 4: isolation assertions ==========================
    ids_new = all_email_ids(new_auth, acct_new)
    ev("A1 new tenant email list empty", "PASS" if ids_new == [] else "FAIL", f"ids={ids_new}")
    r = user_call(new_auth, acct_new, "Email/get", {"ids": email_ids, "properties": ["id"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    nf = args_of(r, "Email/get").get("notFound") or []
    ev("A2 old email ids notFound for new tenant", "PASS" if sorted(nf) == sorted(email_ids) else "FAIL", f"notFound={nf}")
    if attach_blob:
        st, _ = http("GET", f"{API}/jmap/download/{acct_new}/{urllib.parse.quote(attach_blob, safe='')}/m05-old.bin", auth=new_auth)
        ev("A3 old attachment blob unreachable for new tenant", "PASS" if st != 200 else "FAIL", f"http={st}")
        r = user_call(new_auth, acct_new, "Blob/lookup", {"blobIds": [attach_blob]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:blob"])
        look = args_of(r, "Blob/lookup")
        ev("A3b old blob lookup empty for new tenant", "PASS" if not (look.get("found") or {}) else "FAIL", str(look)[:200])
    r = user_call(new_auth, acct_new, "ContactCard/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
    cids = args_of(r, "ContactCard/query").get("ids") or []
    ev("A4 new tenant contacts empty", "PASS" if cids == [] else "FAIL", f"ids={cids}")
    if contact_id:
        r = user_call(new_auth, acct_new, "ContactCard/get", {"ids": [contact_id]},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:contacts"])
        nf = args_of(r, "ContactCard/get").get("notFound") or []
        ev("A4b old contact id notFound", "PASS" if nf == [contact_id] else "FAIL", f"notFound={nf}")
    r = user_call(new_auth, acct_new, "CalendarEvent/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
    evids = args_of(r, "CalendarEvent/query").get("ids") or []
    ev("A5 new tenant calendar events empty", "PASS" if evids == [] else "FAIL", f"ids={evids}")
    if event_id:
        r = user_call(new_auth, acct_new, "CalendarEvent/get", {"ids": [event_id]},
                      using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:calendars"])
        nf = args_of(r, "CalendarEvent/get").get("notFound") or []
        ev("A5b old event id notFound", "PASS" if nf == [event_id] else "FAIL", f"notFound={nf}")
    r = user_call(new_auth, acct_new, "SieveScript/query", {},
                  using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:sieve"])
    sids = args_of(r, "SieveScript/query").get("ids") or []
    ev("A6 new tenant sieve scripts = initial state", "PASS" if sieve_id not in sids else "FAIL", f"ids={sids}")
    boxes = user_call(new_auth, acct_new, "Mailbox/query", {}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    box_ids = args_of(boxes, "Mailbox/query").get("ids") or []
    r = user_call(new_auth, acct_new, "Mailbox/get", {"ids": box_ids, "properties": ["id", "name", "role"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    box_names = sorted(b.get("name") for b in (args_of(r, "Mailbox/get").get("list") or []))
    ev("A6b new tenant mailboxes = defaults only (no OldRule)", "PASS" if "OldRule" not in box_names else "FAIL", f"boxes={box_names}")
    # old rule must not process new tenant mail
    smtp_send(ADDR, NEW_PW, ADDR, MARKER_SUBJECT + " trigger for new tenant")
    got = []
    for _ in range(12):
        time.sleep(2)
        got = all_email_ids(new_auth, acct_new)
        if got:
            break
    r = user_call(new_auth, acct_new, "Email/get", {"ids": got, "properties": ["id", "mailboxIds"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    inbox_new = mailbox_id(new_auth, acct_new, "inbox")
    in_inbox = bool(got) and all(inbox_new in (e.get("mailboxIds") or {}) for e in (args_of(r, "Email/get").get("list") or []))
    ev("A6c old sieve rule does NOT process new tenant mail (lands INBOX)",
       "PASS" if in_inbox else "FAIL", f"ids={got} inbox={inbox_new}")
    ev("A7 old main password rejected (JMAP classify)", "PASS" if ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW) == "AUTH_FAILED" else "FAIL",
       ADMIN_CLIENT.classify_user_login(ADDR, OLD_PW))
    ev("A7b old main password rejected (IMAP)", "PASS" if not imap_login_ok(ADDR, OLD_PW) else "FAIL", "")
    ev("A8 old app password rejected (IMAP)", "PASS" if not imap_login_ok(ADDR, app_secret) else "FAIL", "")
    ev("A8b old app password rejected (JMAP session)", "PASS" if http("GET", f"{API}/jmap/session", auth=(ADDR, app_secret))[0] == 401 else "FAIL",
       f"http={http('GET', f'{API}/jmap/session', auth=(ADDR, app_secret))[0]}")
    if api_key_secret:
        st = http("GET", f"{API}/jmap/session", auth=(ADDR, api_key_secret))[0]
        ev("A8c old api key rejected (JMAP session)", "PASS" if st == 401 else "FAIL", f"http={st}")
    if access_old:
        st = bearer_status(access_old)
        ev("A9 old OAuth access token rejected", "PASS" if st in (401, 403) else "FAIL", f"http={st}")
    if refresh_old and oauth_client:
        st, _ = http("POST", f"{API}/auth/token", form={
            "grant_type": "refresh_token", "refresh_token": refresh_old, "client_id": oauth_client})
        ev("A9b old OAuth refresh token rejected", "PASS" if st in (400, 401) else "FAIL", f"http={st}")
    smtp_send(ADDR, NEW_PW, ADDR, "M05 new tenant own mail")
    own = []
    for _ in range(12):
        time.sleep(2)
        own = all_email_ids(new_auth, acct_new)
        if len(own) >= 2:
            break
    r = user_call(new_auth, acct_new, "Email/get", {"ids": own, "properties": ["id", "subject"]}, using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    subjects = sorted(str(e.get("subject")) for e in (args_of(r, "Email/get").get("list") or []))
    expect = sorted([MARKER_SUBJECT + " trigger for new tenant", "M05 new tenant own mail"])
    ev("A10 new tenant sees exactly own 2 mails (by subject; Stalwart reuses short email ids across tenants, id-string overlap is NOT leakage)",
       "PASS" if len(own) == 2 and subjects == expect else "FAIL", f"subjects={subjects}")

    # ============ Phase 5: cleanup =======================================
    try:
        ADMIN_CLIENT.delete_account(pid_new)
        ev("P5 cleanup new tenant principal deleted (admin, cleanup only)", "PASS" if ADMIN_CLIENT.get_account(pid_new) is None else "FAIL", "")
    except Exception as exc:  # noqa: BLE001
        ev("P5 cleanup", "FAIL", f"{type(exc).__name__}: {exc}")
    names = sorted(str(a.get("name")) for a in ADMIN_CLIENT.list_accounts())
    ev("P5 baseline restored", "PASS" if names == baseline else "FAIL", f"names={names} baseline={baseline}")

    fails = [e for e in OUT if e["status"] == "FAIL"]
    print(f"== M05 ISOLATION: {len(OUT) - len(fails)} ok/limit/info, {len(fails)} FAIL ==", flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
