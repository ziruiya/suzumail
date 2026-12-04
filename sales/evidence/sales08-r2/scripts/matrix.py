"""SALES-08 R2 (D-1) live matrix driver -- s08b stack.

Runs inside the driver container on the s08b-net docker network.
Phases are orchestrated from the host (container restarts with
libfaketime offsets move the server clock between phases; quota
state persists in the server data dir across restarts).

Every cell prints one JSON line {"cell","status","detail"} and
appends it to /work/results.jsonl. A phase exits 1 when any of its
cells FAIL. Business-assertion failures are FAIL, never INFO.
"""
import json
import smtplib
import ssl
import sys
import threading
import time
import urllib.request
import urllib.error
import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/tests")

from sales_api import (  # noqa: E402
    abuse, backup, capacity, claims, credentials, enforcement,
    inventory, lifecycle, orders, provisioning, sending_tier,
    verification,
)
from sales_api.db import connect, immediate  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

HOST = "s08b-stalwart"
API = "http://s08b-stalwart:8080"
APP = "http://s08b-app:8094"
DOMAIN = "s08.local"
ADMINPW = "S08b-Live-Admin-42"
WORK = Path("/work")
STATE = {}
RESULTS = WORK / "results.jsonl"

ADMIN = StalwartClient(API, "admin", ADMINPW)
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def now():
    return datetime.now(timezone.utc)


def ev(cell, status, detail=""):
    rec = {"cell": cell, "status": status, "detail": str(detail)[:800]}
    print(json.dumps(rec, ensure_ascii=False), flush=True)
    with RESULTS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return status == "PASS"


def save_state():
    (WORK / "matrix-state.json").write_text(json.dumps(STATE))


def load_state():
    p = WORK / "matrix-state.json"
    if p.exists():
        STATE.update(json.loads(p.read_text()))


# ---------------------------------------------------------------- SMTP

def smtp_send(addr, pw, rcpts, subject, port=465, mail_from=None,
              timeout=30):
    """Returns (ok, code, text). ok=True only when the server accepted
    the message for ALL recipients at end-of-DATA."""
    if isinstance(rcpts, str):
        rcpts = [rcpts]
    sender = mail_from or addr
    msg = (f"From: {sender}\r\nTo: {', '.join(rcpts)}\r\n"
           f"Subject: {subject}\r\n\r\nbody {subject}\r\n")
    try:
        if port == 465:
            srv = smtplib.SMTP_SSL(HOST, port, context=CTX, timeout=timeout)
        else:
            srv = smtplib.SMTP(HOST, port, timeout=timeout)
            srv.starttls(context=CTX)
        with srv:
            srv.login(addr, pw)
            refused = srv.sendmail(sender, rcpts, msg)
        if refused:
            return False, 0, f"rcpt refused: {refused}"
        return True, 250, "accepted"
    except smtplib.SMTPResponseException as exc:
        return False, exc.smtp_code, exc.smtp_error.decode(
            errors="replace")
    except Exception as exc:  # noqa: BLE001
        return False, -1, f"{type(exc).__name__}: {exc}"


def smtp_inbound(sender, rcpt, subject, timeout=30):
    """Unauthenticated port-25 inbound delivery."""
    msg = (f"From: {sender}\r\nTo: {rcpt}\r\nSubject: {subject}\r\n"
           f"\r\nbody {subject}\r\n")
    try:
        with smtplib.SMTP(HOST, 25, timeout=timeout) as srv:
            refused = srv.sendmail(sender, [rcpt], msg)
        if refused:
            return False, 0, f"rcpt refused: {refused}"
        return True, 250, "accepted"
    except smtplib.SMTPResponseException as exc:
        return False, exc.smtp_code, exc.smtp_error.decode(
            errors="replace")
    except Exception as exc:  # noqa: BLE001
        return False, -1, f"{type(exc).__name__}: {exc}"


def exts(n, tag):
    return [f"{tag}{i}@ext.test" for i in range(1, n + 1)]


def is_quota_rej(code, text, kind=None):
    if code not in (452, 552):
        return False
    if "SuzuMail" not in text:
        return False
    return kind is None or kind in text


# ---------------------------------------------------------------- JMAP

def http(method, url, auth=None, data=None):
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers)
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(
            f"{auth[0]}:{auth[1]}".encode()).decode())
    try:
        with urllib.request.build_opener().open(req, timeout=25) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # noqa: BLE001
        return -1, f"{type(e).__name__}: {e}".encode()


def jmap(auth, calls, using=None):
    st, raw = http("POST", f"{API}/jmap", auth=auth, data={
        "using": using or ["urn:ietf:params:jmap:core",
                           "urn:stalwart:jmap"],
        "methodCalls": calls})
    if st != 200:
        raise RuntimeError(f"jmap HTTP {st}: {raw[:200]!r}")
    return json.loads(raw)


def args_of(resp, m):
    for e in resp["methodResponses"]:
        if e[0] == m:
            return e[1]
        if e[0] == "error":
            raise RuntimeError(f"method error: {e[1]}")
    raise RuntimeError(f"missing {m}")


def jmap_account_id(addr, pw):
    st, raw = http("GET", f"{API}/jmap/session", auth=(addr, pw))
    sess = json.loads(raw)
    return sess["primaryAccounts"]["urn:ietf:params:jmap:mail"]


def jmap_subjects(addr, pw, limit=40):
    aid = jmap_account_id(addr, pw)
    r = jmap((addr, pw), [["Email/query", {
        "accountId": aid,
        "sort": [{"property": "receivedAt", "isAscending": False}],
        "limit": limit}, "q"]],
        using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    ids = args_of(r, "Email/query")["ids"]
    if not ids:
        return []
    r = jmap((addr, pw), [["Email/get", {
        "accountId": aid, "ids": ids, "properties": ["subject"]}, "g"]],
        using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    return [e.get("subject") or "" for e in args_of(r, "Email/get")["list"]]


def jmap_submit(addr, pw, rcpts, subject):
    """One JMAP EmailSubmission. Returns (ok, raw_excerpt)."""
    aid = jmap_account_id(addr, pw)
    r = jmap((addr, pw), [["Mailbox/query", {
        "accountId": aid, "filter": {"role": "drafts"}}, "m"]],
        using=["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"])
    drafts = args_of(r, "Mailbox/query")["ids"][0]
    body = {
        "accountId": aid,
        "create": {"d": {
            "mailboxIds": {drafts: True},
            "from": [{"email": addr}],
            "to": [{"email": x} for x in rcpts],
            "subject": subject,
            "bodyValues": {"1": {"value": f"body {subject}"}},
            "textBody": [{"partId": "1", "type": "text/plain"}],
        }},
    }
    r = jmap((addr, pw), [["Email/set", body, "e"]],
             using=["urn:ietf:params:jmap:core",
                    "urn:ietf:params:jmap:mail"])
    created = args_of(r, "Email/set").get("created") or {}
    if "d" not in created:
        return False, f"email notCreated: {json.dumps(r)[:400]}"
    email_id = created["d"]["id"]
    r = jmap((addr, pw), [["Identity/get", {"accountId": aid}, "i"]],
             using=["urn:ietf:params:jmap:core",
                    "urn:ietf:params:jmap:submission"])
    identities = args_of(r, "Identity/get").get("list") or []
    if not identities:
        return False, f"no identity: {json.dumps(r)[:300]}"
    sub = {
        "accountId": aid,
        "create": {"s": {
            "emailId": email_id,
            "identityId": identities[0]["id"],
            "envelope": {
                "mailFrom": {"email": addr},
                "rcptTo": [{"email": x} for x in rcpts],
            },
        }},
    }
    r = jmap((addr, pw), [["EmailSubmission/set", sub, "s"]],
             using=["urn:ietf:params:jmap:core",
                    "urn:ietf:params:jmap:mail",
                    "urn:ietf:params:jmap:submission"])
    args = args_of(r, "EmailSubmission/set")
    if (args.get("created") or {}).get("s"):
        return True, "submission created"
    return False, f"submission notCreated: {json.dumps(args)[:400]}"


# ------------------------------------------------------------- sales side

def conn():
    return connect(WORK / "sales.db")


class FakeDisk:
    def total_bytes(self):
        return 2_000_000_000_000

    def used_bytes(self):
        return 100_000_000_000


def provision(name, pw):
    c = conn()
    try:
        t = now()
        src = inventory.StalwartInventorySource(client=ADMIN,
                                                domain=DOMAIN)
        sync = inventory.sync_inventory(c, src, t)
        assert sync.ok, sync.error
        cust = verification.create_customer(c, t)
        ident = verification.get_or_create_identity(
            c, cust, f"{name}-recovery@example.com", t)
        token = verification.start_verification(c, ident["id"], t)
        assert verification.confirm_verification(c, token, t) == ident["id"]
        inp = capacity.AdmissionInputs(
            committed_quota_bytes=0, host_ok=True, backup_ok=True,
            relay_ok=True, observed_at=t)
        res, rid = capacity.admit_and_reserve(
            c, name, 20_000_000_000, FakeDisk(), inp, t)
        assert res.admitted, res.reason
        ono = orders.create_order(
            c, customer_id=cust, normalized_address=name,
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY",
            quota_bytes=20_000_000_000,
            idempotency_key=f"s08b-{name}",
            recovery_identity_id=ident["id"],
            capacity_reservation_id=rid, now=t)
        assert capacity.mark_paid_capacity(c, rid, t)
        cr = claims.create_claim(c, name, t, order_id=ono)
        assert cr.ok
        cl = claims.get_claim(c, name)
        assert claims.mark_paid_provisioning(c, name, ono,
                                             cl["version"], t)
        credentials.store_preset(
            c, ono, credentials.hash_password(pw, "argon2id"), t)
        assert orders.mark_paid(c, ono, t)
        jid = provisioning.enqueue_provisioning(c, ono, t)
        st = provisioning.run_job(c, ADMIN, jid, "s08b-matrix", t,
                                  DOMAIN)
        assert st == "SUCCEEDED", st
        acct = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address=?",
            (name,)).fetchone())
        return acct
    finally:
        c.close()


def acct_row(name):
    c = conn()
    try:
        return dict(c.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address=?",
            (name,)).fetchone())
    finally:
        c.close()


def remote(pid):
    return ADMIN.get_account(pid) or {}


def remote_perms(pid):
    return remote(pid).get("permissions") or {}


def enabled(pid):
    return {k for k, v in
            (remote_perms(pid).get("enabledPermissions") or {}).items()
            if v}


def disabled(pid):
    return {k for k, v in
            (remote_perms(pid).get("disabledPermissions") or {}).items()
            if v}


PW = "S08b-User-Pass-42!x"


# ---------------------------------------------------------------- phases

FAILS = []


def cell(name, ok, detail=""):
    if not ev(name, "PASS" if ok else "FAIL", detail):
        FAILS.append(name)


def phase_setup():
    # authority ledger init (deployment step, mirrors R1 e2e)
    c = conn()
    try:
        auth_path = backup.resolve_authority_path(c)
        backup.initialize_authority(auth_path)
    finally:
        c.close()
    cell("setup.authority", True, auth_path)
    # domain
    r = jmap(("admin", ADMINPW), [["x:Domain/query", {}, "q"]])
    if not args_of(r, "x:Domain/query")["ids"]:
        jmap(("admin", ADMINPW), [["x:Domain/set", {
            "create": {"d": {"name": DOMAIN}}}, "s"]])
    cell("setup.domain", True, DOMAIN)
    for name in ("hero", "peer", "cap1", "cap2"):
        acct = provision(name, PW)
        STATE[name] = {"pid": acct["stalwart_principal_id"],
                       "id": acct["id"]}
    save_state()
    cell("setup.provision", True, "hero/peer/cap1/cap2 provisioned")
    # local delivery sanity (local recipients are NOT metered)
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, f"peer@{DOMAIN}",
                               "SETUP-LOCAL-1")
    cell("setup.local-delivery", ok, f"{code} {text}")
    time.sleep(2)
    subs = jmap_subjects(f"peer@{DOMAIN}", PW)
    cell("setup.local-inbox", any("SETUP-LOCAL-1" in s for s in subs),
         f"subjects={subs[:5]}")
    # per-message cap L1 on cap1 (fresh): 20 external OK, 21 rejected
    ok, code, text = smtp_send(f"cap1@{DOMAIN}", PW, exts(20, "pm"),
                               "CAP-20")
    cell("m01.per-message-20-ok", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"cap1@{DOMAIN}", PW, exts(21, "pm"),
                               "CAP-21")
    cell("m01.per-message-21-rejected",
         not ok and is_quota_rej(code, text, "per-message"),
         f"{code} {text}")
    # 587 listener creation (takes effect after orchestrator restart)
    create = {"name": "submission", "protocol": "smtp",
              "bind": {"[::]:587": True}, "useTls": True,
              "implicitTls": False}
    r = jmap(("admin", ADMINPW), [["x:NetworkListener/set", {
        "create": {"n": create}}, "s"]])
    args = args_of(r, "x:NetworkListener/set")
    cell("setup.587-listener-created", bool(
        (args.get("created") or {}).get("n")), json.dumps(args)[:300])


def phase_p587():
    ok, code, text = smtp_send(f"peer@{DOMAIN}", PW, f"hero@{DOMAIN}",
                               "VIA-587-LOCAL", port=587)
    cell("m01.587-submission-works", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"cap2@{DOMAIN}", PW, exts(21, "s5"),
                               "CAP587-21", port=587)
    cell("m01.587-per-message-enforced",
         not ok and is_quota_rej(code, text, "per-message"),
         f"{code} {text}")


def phase_p1a():
    # hero fresh L1: one 20-rcpt message drains bucket+hour (day=20)
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(20, "h1"),
                               "P1-DRAIN")
    cell("m04.l1.drain-20-ok", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h2"),
                               "P1-NEXT")
    cell("m04.l1.next-rejected", not ok and is_quota_rej(code, text),
         f"{code} {text}")


def phase_p1a2():
    # same fake time after a restart: counters must have survived
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h3"),
                               "P1-RESTART")
    cell("m02.restart-no-reset", not ok and is_quota_rej(code, text),
         f"{code} {text}")


def phase_p1b():
    # +4 minutes: bucket refilled (20) but the UTC hour is still full
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h4"),
                               "P1-HOUR")
    cell("m04.l1.hourly-boundary",
         not ok and is_quota_rej(code, text, "hourly"),
         f"{code} {text}")


def _send_n(addr, n, tag, pace=0.3):
    oks = 0
    last = ""
    for i in range(n):
        ok, code, text = smtp_send(addr, PW, exts(1, f"{tag}{i}"),
                                   f"{tag}-{i}")
        if ok:
            oks += 1
        last = f"{code} {text}"
        time.sleep(pace)
    return oks, last


def phase_p1c():
    # next fake hour: hour window rolled, day=20 -> +20 = 40
    oks, last = _send_n(f"hero@{DOMAIN}", 20, "h5")
    cell("m04.l1.hour2-20-ok", oks == 20, f"oks={oks} last={last}")
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h6"),
                               "P1-H2-NEXT")
    cell("m04.l1.hour2-next-rejected", not ok and is_quota_rej(code, text),
         f"{code} {text}")


def phase_p1d():
    # third fake hour: day 40 -> 49, +1 = 50 ok, +1 -> daily exceeded
    oks, last = _send_n(f"hero@{DOMAIN}", 9, "h7")
    cell("m04.l1.day-49-ok", oks == 9, f"oks={oks} last={last}")
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h8"),
                               "P1-DAY50")
    cell("m04.l1.day-50-ok", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "h9"),
                               "P1-DAY51")
    cell("m04.l1.daily-boundary",
         not ok and is_quota_rej(code, text, "daily"),
         f"{code} {text}")


def _promote(name, age_days):
    """Backdate the sales ledger account and run evaluate + sync."""
    c = conn()
    try:
        acct = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address=?",
            (name,)).fetchone())
        created = now() - timedelta(days=age_days)
        with immediate(c):
            c.execute(
                "UPDATE mail_accounts SET created_at=?, updated_at=? "
                "WHERE id=?",
                (created.isoformat(), created.isoformat(), acct["id"]))
        outcome = sending_tier.evaluate_account(c, acct["id"], now())
        acct = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (acct["id"],)).fetchone())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                              domain=DOMAIN)
        return outcome, sync, acct
    finally:
        c.close()


def phase_p2():
    acct = provision("l3user", PW)
    STATE["l3user"] = {"pid": acct["stalwart_principal_id"],
                       "id": acct["id"]}
    save_state()
    outcome, sync, acct = _promote("l3user", 40)
    cell("m03.promote-to-l3", outcome == "promoted" and sync in
         ("APPLIED", "NOOP"), f"evaluate={outcome} sync={sync}")
    cell("m03.l3-marker-on-server",
         "suzuTierL3" in enabled(acct["stalwart_principal_id"]),
         f"enabled={enabled(acct['stalwart_principal_id'])}")
    ok, code, text = smtp_send(f"l3user@{DOMAIN}", PW, exts(50, "b1"),
                               "P2-BURST50")
    cell("m04.l3.burst-50-ok", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"l3user@{DOMAIN}", PW, exts(1, "b2"),
                               "P2-BURST-NEXT")
    cell("m04.l3.per-minute-boundary",
         not ok and is_quota_rej(code, text, "per-minute"),
         f"{code} {text}")


def phase_p2b():
    # Seeded: bucket empty, bucket_ts 63s in the past -> the continuous
    # rate (L3 = 20/min) refills ~21 tokens by the first send. The first
    # 20 sends must all pass; continuing to send then drains the drip
    # (1 token per 3s) and must end in a per-minute rejection with the
    # total inside the arithmetic band [20, 26].
    oks, last = _send_n(f"l3user@{DOMAIN}", 20, "b3")
    cell("m04.l3.refill-20-ok", oks == 20, f"oks={oks} last={last}")
    extra = 0
    code = text = None
    for i in range(6):
        ok, code, text = smtp_send(f"l3user@{DOMAIN}", PW,
                                   exts(1, f"b4-{i}"), "P2-REFILL-NEXT")
        if not ok:
            break
        extra += 1
    total = 20 + extra
    cell("m04.l3.refill-next-rejected",
         code is not None and is_quota_rej(code, text, "per-minute")
         and 20 <= total <= 26,
         f"total={total} last={code} {text}")


def phase_p3():
    acct = provision("mix3", PW)
    STATE["mix3"] = {"pid": acct["stalwart_principal_id"],
                     "id": acct["id"]}
    save_state()
    oks, last = _send_n(f"mix3@{DOMAIN}", 15, "m1")
    cell("m02.mixed.smtp-15-ok", oks == 15, f"oks={oks} last={last}")
    oks = 0
    last = ""
    for i in range(5):
        ok, raw = jmap_submit(f"mix3@{DOMAIN}", PW, exts(1, f"m2{i}"),
                              f"MIX-JMAP-{i}")
        oks += 1 if ok else 0
        last = raw
        time.sleep(0.3)
    cell("m02.mixed.jmap-5-ok", oks == 5, f"oks={oks} last={last}")
    ok, raw = jmap_submit(f"mix3@{DOMAIN}", PW, exts(1, "m3"),
                          "MIX-JMAP-OVER")
    cell("m02.mixed.jmap-next-rejected",
         not ok and "forbiddenToSend" in raw and "SuzuMail" in raw, raw)
    ok, code, text = smtp_send(f"mix3@{DOMAIN}", PW, exts(1, "m4"),
                               "MIX-SMTP-OVER")
    cell("m02.mixed.smtp-shares-quota",
         not ok and is_quota_rej(code, text), f"{code} {text}")


def phase_p4():
    acct = provision("conc1", PW)
    STATE["conc1"] = {"pid": acct["stalwart_principal_id"],
                      "id": acct["id"]}
    save_state()
    ok, code, text = smtp_send(f"conc1@{DOMAIN}", PW, exts(19, "c1"),
                               "P4-PRESET19")
    cell("m04.concurrent.preset-19-ok", ok, f"{code} {text}")
    results = []

    def worker(i):
        results.append(smtp_send(f"conc1@{DOMAIN}", PW,
                                 exts(1, f"c2{i}"), f"P4-RACE-{i}"))
    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    accepted = sum(1 for ok, _, _ in results if ok)
    quota_rej = sum(1 for ok, code, text in results
                    if not ok and is_quota_rej(code, text))
    cell("m04.concurrent.exactly-one-wins", accepted == 1,
         f"results={results}")
    cell("m04.concurrent.losers-quota-rejected", quota_rej == 3,
         f"results={results}")


def phase_p5():
    acct = provision("promo1", PW)
    STATE["promo1"] = {"pid": acct["stalwart_principal_id"],
                       "id": acct["id"]}
    save_state()
    ok, code, text = smtp_send(f"promo1@{DOMAIN}", PW, exts(21, "p1"),
                               "P5-BEFORE21")
    cell("m03.before-promotion-21-rejected",
         not ok and is_quota_rej(code, text, "per-message"),
         f"{code} {text}")
    outcome, sync, acct = _promote("promo1", 8)
    cell("m03.promotion-syncs", outcome == "promoted" and sync in
         ("APPLIED", "NOOP"), f"evaluate={outcome} sync={sync}")
    cell("m03.l2-marker-on-server",
         "suzuTierL2" in enabled(acct["stalwart_principal_id"]),
         f"enabled={enabled(acct['stalwart_principal_id'])}")
    ok, code, text = smtp_send(f"promo1@{DOMAIN}", PW, exts(21, "p2"),
                               "P5-AFTER21")
    cell("m03.after-promotion-21-ok", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"promo1@{DOMAIN}", PW, exts(51, "p3"),
                               "P5-AFTER51")
    cell("m03.after-promotion-51-rejected",
         not ok and is_quota_rej(code, text, "per-message"),
         f"{code} {text}")
    # sync7: ledger promoted to L2 but deliberately NOT synced yet
    acct7 = provision("sync7", PW)
    STATE["sync7"] = {"pid": acct7["stalwart_principal_id"],
                      "id": acct7["id"]}
    save_state()
    c = conn()
    try:
        created = now() - timedelta(days=8)
        with immediate(c):
            c.execute(
                "UPDATE mail_accounts SET created_at=?, updated_at=? "
                "WHERE id=?",
                (created.isoformat(), created.isoformat(),
                 acct7["id"]))
        outcome = sending_tier.evaluate_account(c, acct7["id"], now())
    finally:
        c.close()
    cell("m03.sync7-ledger-l2-unsynced", outcome == "promoted",
         f"evaluate={outcome}")


def phase_p6():
    acct = acct_row("promo1")
    pid = acct["stalwart_principal_id"]
    c = conn()
    try:
        out = enforcement.apply_source_restrictions(
            c, ADMIN, acct, enforcement.SOURCE_ABUSE, {"emailSend"},
            False, now(), executor="s08-matrix", domain=DOMAIN)
    finally:
        c.close()
    cell("m03.abuse-applied", out == "APPLIED", f"outcome={out}")
    ok, code, text = smtp_send(f"promo1@{DOMAIN}", PW, exts(1, "a1"),
                               "P6-ABUSE-SEND")
    cell("m03.abuse-send-rejected-not-quota",
         not ok and "SuzuMail" not in text, f"{code} {text}")
    # tier sync must preserve BOTH the marker and the abuse block
    c = conn()
    try:
        acct = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (acct["id"],)).fetchone())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                              domain=DOMAIN)
    finally:
        c.close()
    cell("m03.sync-after-abuse", sync in ("APPLIED", "NOOP"),
         f"sync={sync}")
    cell("m03.abuse-not-lifted-by-sync",
         "emailSend" in disabled(pid) and "suzuTierL2" in enabled(pid),
         f"disabled={disabled(pid)} enabled={enabled(pid)}")
    # GRACE via lifecycle: expire the subscription, run the sweep
    c = conn()
    try:
        sub = c.execute(
            "SELECT * FROM subscriptions WHERE account_id=? ORDER BY "
            "rowid DESC LIMIT 1", (acct["id"],)).fetchone()
        t = now()
        with immediate(c):
            c.execute(
                "UPDATE subscriptions SET expires_at=? WHERE id=?",
                ((t - timedelta(days=1)).isoformat(), sub["id"]))
        counts = lifecycle.run_lifecycle(c, ADMIN, t, domain=DOMAIN)
        acct2 = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (acct["id"],)).fetchone())
    finally:
        c.close()
    cell("m03.grace-reached", acct2["status"] == "GRACE",
         f"status={acct2['status']} counts={counts}")
    cell("m03.grace-marker-preserved",
         "suzuTierL2" in enabled(pid), f"enabled={enabled(pid)}")
    login = ADMIN.classify_user_login(f"promo1@{DOMAIN}", PW)
    cell("m03.grace-login-still-ok", login == "SUCCESS", login)
    # SUSPENDED at +11 days: credentials freeze must survive tier sync
    c = conn()
    try:
        t = now() + timedelta(days=11)
        counts = lifecycle.run_lifecycle(c, ADMIN, t, domain=DOMAIN)
        acct3 = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (acct["id"],)).fetchone())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct3, t,
                                              domain=DOMAIN)
    finally:
        c.close()
    cell("m03.suspended-reached", acct3["status"] == "SUSPENDED",
         f"status={acct3['status']}")
    login = ADMIN.classify_user_login(f"promo1@{DOMAIN}", PW)
    cell("m03.suspended-not-lifted-by-sync", login == "AUTH_FAILED",
         f"login={login} sync={sync}")
    cell("m03.suspended-marker-preserved",
         "suzuTierL2" in enabled(pid), f"enabled={enabled(pid)}")



def phase_p6b():
    # p6 re-run with a REAL clock for the suspend transition: p6 drove
    # run_lifecycle with t = now()+11d, so the main-credential freeze
    # (expiry = lifecycle-now - 1s) landed 11 days in the future and
    # the session stayed valid — a phase artifact, not product
    # behavior. promo2 replicates every p6 precondition (L2 tier
    # synced, ABUSE emailSend block) and suspends the e2e way:
    # subscription backdated, lifecycle run at real now.
    acct = provision("promo3", PW)
    pid = acct["stalwart_principal_id"]
    c = conn()
    try:
        c.execute(
            "UPDATE mail_accounts SET created_at=? WHERE id=?",
            ((now() - timedelta(days=8)).isoformat(), acct["id"]))
        c.commit()
        acct = dict(c.execute("SELECT * FROM mail_accounts WHERE id=?",
                              (acct["id"],)).fetchone())
        outcome = sending_tier.evaluate_account(c, acct["id"], now())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                              domain=DOMAIN)
    finally:
        c.close()
    cell("m03.p6b.promoted-l2", sync == "APPLIED" and
         "suzuTierL2" in enabled(pid), f"sync={sync}")
    c = conn()
    try:
        out = enforcement.apply_source_restrictions(
            c, ADMIN, acct, enforcement.SOURCE_ABUSE, {"emailSend"},
            False, now(), executor="s08-matrix", domain=DOMAIN)
        acct = dict(c.execute("SELECT * FROM mail_accounts WHERE id=?",
                              (acct["id"],)).fetchone())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                              domain=DOMAIN)
    finally:
        c.close()
    cell("m03.p6b.abuse-preserved-by-sync",
         out == "APPLIED" and "emailSend" in disabled(pid)
         and "suzuTierL2" in enabled(pid),
         f"out={out} sync={sync}")
    c = conn()
    try:
        sub = c.execute(
            "SELECT * FROM subscriptions WHERE account_id=? ORDER BY "
            "rowid DESC LIMIT 1", (acct["id"],)).fetchone()
        t = now()
        with immediate(c):
            c.execute(
                "UPDATE subscriptions SET expires_at=? WHERE id=?",
                ((t - timedelta(days=1)).isoformat(), sub["id"]))
        lifecycle.run_lifecycle(c, ADMIN, t, domain=DOMAIN)
        with immediate(c):
            c.execute(
                "UPDATE subscriptions SET expires_at=? WHERE id=?",
                ((t - timedelta(days=10)).isoformat(), sub["id"]))
        lifecycle.run_lifecycle(c, ADMIN, t, domain=DOMAIN)
        acct3 = dict(c.execute("SELECT * FROM mail_accounts WHERE id=?",
                               (acct["id"],)).fetchone())
        sync = sending_tier.sync_account_tier(c, ADMIN, acct3, t,
                                              domain=DOMAIN)
    finally:
        c.close()
    cell("m03.p6b.suspended-reached", acct3["status"] == "SUSPENDED",
         f"status={acct3['status']}")
    login = ADMIN.classify_user_login(f"promo3@{DOMAIN}", PW)
    cell("m03.p6b.suspended-not-lifted-by-sync",
         login == "AUTH_FAILED" and sync in ("APPLIED", "NOOP"),
         f"login={login} sync={sync}")
    cell("m03.p6b.suspended-marker-and-abuse-preserved",
         "suzuTierL2" in enabled(pid) and "emailSend" in disabled(pid),
         f"enabled={enabled(pid)}")


def phase_p7pre():
    # Fresh account for the outage test. NOTE: sync7 could not be used
    # — the lifecycle sweeps in p6/p6b legitimately tier-sync every
    # account each tick (production behavior), so sync7 already had
    # DONE TIER_SYNC ops before the outage. sync8 is provisioned and
    # evaluated (ledger says L2) but never swept.
    acct = provision("sync8", PW)
    c = conn()
    try:
        c.execute(
            "UPDATE mail_accounts SET created_at=? WHERE id=?",
            ((now() - timedelta(days=8)).isoformat(), acct["id"]))
        c.commit()
        outcome = sending_tier.evaluate_account(c, acct["id"], now())
    finally:
        c.close()
    cell("m03.sync8-ledger-l2-unsynced", outcome == "promoted",
         f"evaluate={outcome}")


def phase_p7a():
    # server is DOWN (orchestrator stopped it): sync must not succeed
    acct = acct_row("sync8")
    c = conn()
    try:
        out = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                             domain=DOMAIN)
        ops = c.execute(
            "SELECT state FROM account_remote_ops WHERE account_id=? "
            "AND op_kind='TIER_SYNC'", (acct["id"],)).fetchall()
    finally:
        c.close()
    cell("m03.sync-outage-not-done",
         out in ("UNKNOWN", "FAILED") and
         all(r["state"] != "DONE" for r in ops),
         f"out={out} ops={[r['state'] for r in ops]}")


def phase_p7b():
    # server is back: reconcile resolves the UNKNOWN op, then a later
    # tick (lease expired) converges the sync.
    acct = acct_row("sync8")
    pid = acct["stalwart_principal_id"]
    c = conn()
    try:
        t = now() + timedelta(minutes=10)
        pending = c.execute(
            "SELECT * FROM account_remote_ops WHERE account_id=? "
            "AND op_kind='TIER_SYNC' AND state NOT IN ('DONE', 'MANUAL')",
            (acct["id"],)).fetchall()
        for op in pending:
            lifecycle.reconcile_remote_ops(c, ADMIN, dict(op), t)
        out = sending_tier.sync_account_tier(c, ADMIN, acct, t,
                                             domain=DOMAIN)
    finally:
        c.close()
    cell("m03.sync-converges-after-recovery", out in ("APPLIED", "NOOP"),
         f"out={out}")
    cell("m03.sync8-marker-on-server", "suzuTierL2" in enabled(pid),
         f"enabled={enabled(pid)}")


def phase_p8():
    acct = provision("inner1", PW)
    pid = acct["stalwart_principal_id"]
    c = conn()
    try:
        with immediate(c):
            c.execute(
                "UPDATE mail_accounts SET account_kind='INTERNAL' "
                "WHERE id=?", (acct["id"],))
        acct = dict(c.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (acct["id"],)).fetchone())
        out = sending_tier.sync_account_tier(c, ADMIN, acct, now(),
                                             domain=DOMAIN)
        ops = c.execute(
            "SELECT count(*) AS n FROM account_remote_ops WHERE "
            "account_id=? AND op_kind='TIER_SYNC'",
            (acct["id"],)).fetchone()["n"]
    finally:
        c.close()
    cell("m03.internal-sync-skipped", out == "SKIPPED" and ops == 0,
         f"out={out} ops={ops}")
    # operator grants the exemption through the admin channel
    ADMIN.set_account_permissions(pid, {
        "@type": "Merge",
        "enabledPermissions": {"suzuTierExempt": True}})
    ok, code, text = smtp_send(f"inner1@{DOMAIN}", PW, exts(25, "i1"),
                               "P8-EXEMPT25")
    cell("m03.internal-exempt-25-ok", ok, f"{code} {text}")
    oks, last = _send_n(f"inner1@{DOMAIN}", 30, "i2")
    cell("m03.internal-exempt-30singles-ok", oks == 30,
         f"oks={oks} last={last}")


def phase_p9():
    ok, code, text = smtp_inbound("outsider@ext.test", f"hero@{DOMAIN}",
                                  "P9-INBOUND-MARKER")
    cell("m04.inbound-accepted-despite-full-quota", ok,
         f"{code} {text}")
    time.sleep(2)
    subs = jmap_subjects(f"hero@{DOMAIN}", PW)
    cell("m04.inbound-delivered",
         any("P9-INBOUND-MARKER" in s for s in subs),
         f"subjects={subs[:5]}")


def phase_p10():
    acct = provision("cred1", PW)
    pid = acct["stalwart_principal_id"]
    domid = ADMIN.domain_id_for(DOMAIN)
    # alias + app password + api key via the admin channel
    ADMIN.call([["x:Account/set", {"update": {pid: {
        "aliases": {"0": {"enable": True, "name": "credalias",
                          "domainId": domid}},
        "credentials": {
            "1": {"@type": "AppPassword", "secret": "App-Pass-42!x"},
            "2": {"@type": "ApiKey", "secret": "Api-Key-42!x"},
        }}}}, "u"]])
    time.sleep(1)
    ok, code, text = smtp_send(f"cred1@{DOMAIN}", PW, exts(20, "k1"),
                               "P10-ALIAS-DRAIN",
                               mail_from=f"credalias@{DOMAIN}")
    cell("m01.alias-debits-same-account", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"cred1@{DOMAIN}", PW, exts(1, "k2"),
                               "P10-MAIN-AFTER-ALIAS")
    cell("m01.main-blocked-after-alias-drain",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    ok, code, text = smtp_send(f"cred1@{DOMAIN}", "App-Pass-42!x",
                               exts(1, "k3"), "P10-APP-PW")
    cell("m01.app-password-shares-quota",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    ok, raw = jmap_submit(f"cred1@{DOMAIN}", "Api-Key-42!x",
                          exts(1, "k4"), "P10-APIKEY")
    cell("m01.api-key-shares-quota", not ok, raw)



def phase_p10b():
    # p10 retry on a fresh account: the original phase patched the
    # account with nested map values, which this API silently ignores
    # — updates must use flat path keys (the style sales_api itself
    # uses in _account_patch). Landing is now asserted by readback.
    acct = provision("cred2", PW)
    pid = acct["stalwart_principal_id"]
    domid = ADMIN.domain_id_for(DOMAIN)
    ADMIN.call([["x:Account/set", {"update": {pid: {
        "aliases/1": {"enable": True, "name": "cred2alias",
                      "domainId": domid},
        "credentials/1": {"@type": "AppPassword",
                          "secret": "App-Pass-42!x"},
        "credentials/2": {"@type": "ApiKey", "secret": "Api-Key-42!x"},
    }}}, "u"]])
    time.sleep(1)
    acct_obj = remote(pid)
    creds = acct_obj.get("credentials") or {}
    types = sorted(v.get("@type") for v in creds.values())
    cell("m01.extra-credentials-landed",
         (acct_obj.get("aliases") or {}) != {}
         and "AppPassword" in types and "ApiKey" in types,
         f"aliases={acct_obj.get('aliases')} cred_types={types}")
    ok, code, text = smtp_send(f"cred2@{DOMAIN}", PW, exts(20, "k1"),
                               "P10B-ALIAS-DRAIN",
                               mail_from=f"cred2alias@{DOMAIN}")
    cell("m01.alias-debits-same-account", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"cred2@{DOMAIN}", PW, exts(1, "k2"),
                               "P10B-MAIN-AFTER-ALIAS")
    cell("m01.main-blocked-after-alias-drain",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    ok, code, text = smtp_send(f"cred2@{DOMAIN}", "App-Pass-42!x",
                               exts(1, "k3"), "P10B-APP-PW")
    cell("m01.app-password-shares-quota",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    ok, raw = jmap_submit(f"cred2@{DOMAIN}", "Api-Key-42!x",
                          exts(1, "k4"), "P10B-APIKEY")
    cell("m01.api-key-shares-quota",
         not ok and "forbiddenToSend" in raw and "SuzuMail" in raw, raw)



def _create_secondary(addr, method, call_id):
    r = jmap((addr, PW), [[method, {"create": {call_id: {
        "description": "p10c"}}}, "c"]])
    created = args_of(r, method).get("created") or {}
    if call_id not in created:
        return None
    return created[call_id].get("secret")



def jmap_bearer(api_key, calls, using=None):
    body = json.dumps({
        "using": using or ["urn:ietf:params:jmap:core",
                           "urn:ietf:params:jmap:mail",
                           "urn:ietf:params:jmap:submission"],
        "methodCalls": calls}).encode()
    req = urllib.request.Request(f"{API}/jmap", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.build_opener().open(req, timeout=25) as r:
        return json.loads(r.read())


def jmap_submit_bearer(addr, api_key, rcpts, subject):
    """EmailSubmission/set authenticated with an ApiKey Bearer token."""
    req = urllib.request.Request(f"{API}/jmap/session", method="GET")
    req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.build_opener().open(req, timeout=25) as r:
        sess = json.loads(r.read())
    aid = sess["primaryAccounts"]["urn:ietf:params:jmap:mail"]
    r = jmap_bearer(api_key, [["Mailbox/query", {
        "accountId": aid, "filter": {"role": "drafts"}}, "m"]])
    drafts = args_of(r, "Mailbox/query")["ids"][0]
    r = jmap_bearer(api_key, [["Identity/get", {"accountId": aid}, "i"]])
    identity_id = (args_of(r, "Identity/get").get("list") or [{}])[0]["id"]
    r = jmap_bearer(api_key, [["Email/set", {
        "accountId": aid,
        "create": {"d": {
            "mailboxIds": {drafts: True},
            "from": [{"email": addr}],
            "to": [{"email": x} for x in rcpts],
            "subject": subject,
            "bodyValues": {"1": {"value": f"body {subject}"}},
            "textBody": [{"partId": "1", "type": "text/plain"}],
        }}}, "e"]])
    created = args_of(r, "Email/set").get("created") or {}
    if "d" not in created:
        return False, f"email notCreated: {json.dumps(r)[:300]}"
    r = jmap_bearer(api_key, [["EmailSubmission/set", {
        "accountId": aid,
        "create": {"s": {
            "emailId": created["d"]["id"],
            "identityId": identity_id,
            "envelope": {"mailFrom": {"email": addr},
                         "rcptTo": [{"email": x} for x in rcpts]},
        }}}, "s"]])
    args = args_of(r, "EmailSubmission/set")
    if (args.get("created") or {}).get("s"):
        return True, "submission created"
    return False, f"submission notCreated: {json.dumps(args)[:400]}"


def phase_p10d():
    # ApiKey leg of p10, on cred3 whose bucket the alias drain already
    # emptied in p10c: a fresh ApiKey (Bearer auth) must hit the same
    # exhausted quota.
    api_secret = _create_secondary(f"cred3@{DOMAIN}",
                                   "x:ApiKey/set", "k")
    cell("m01.api-key-created", bool(api_secret),
         f"len={len(api_secret or '')}")
    ok, raw = jmap_submit_bearer(f"cred3@{DOMAIN}", api_secret,
                                 exts(1, "k5"), "P10D-APIKEY")
    cell("m01.api-key-shares-quota",
         not ok and "forbiddenToSend" in raw and "SuzuMail" in raw, raw)


def phase_p10c():
    # Final form of the multi-credential matrix: alias via the admin
    # path patch (proven in the probe), secondary credentials via the
    # user-side x:AppPassword/set and x:ApiKey/set methods (the only
    # supported creation path; secrets are server-generated).
    acct = provision("cred3", PW)
    pid = acct["stalwart_principal_id"]
    domid = ADMIN.domain_id_for(DOMAIN)
    ADMIN.call([["x:Account/set", {"update": {pid: {
        "aliases/0": {"enable": True, "name": "cred3alias",
                      "domainId": domid}}}}, "u"]])
    time.sleep(1)
    acct_obj = remote(pid)
    cell("m01.alias-landed", (acct_obj.get("aliases") or {}) != {},
         f"aliases={acct_obj.get('aliases')}")
    ok, code, text = smtp_send(f"cred3@{DOMAIN}", PW, exts(20, "k1"),
                               "P10C-ALIAS-DRAIN",
                               mail_from=f"cred3alias@{DOMAIN}")
    cell("m01.alias-debits-same-account", ok, f"{code} {text}")
    ok, code, text = smtp_send(f"cred3@{DOMAIN}", PW, exts(1, "k2"),
                               "P10C-MAIN-AFTER-ALIAS")
    cell("m01.main-blocked-after-alias-drain",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    app_secret = _create_secondary(f"cred3@{DOMAIN}",
                                   "x:AppPassword/set", "a")
    cell("m01.app-password-created", bool(app_secret),
         f"len={len(app_secret or '')}")
    ok, code, text = smtp_send(f"cred3@{DOMAIN}", app_secret,
                               exts(1, "k3"), "P10C-APP-PW")
    cell("m01.app-password-shares-quota",
         not ok and is_quota_rej(code, text), f"{code} {text}")
    api_secret = _create_secondary(f"cred3@{DOMAIN}",
                                   "x:ApiKey/set", "k")
    cell("m01.api-key-created", bool(api_secret),
         f"len={len(api_secret or '')}")
    ok, raw = jmap_submit(f"cred3@{DOMAIN}", api_secret,
                          exts(1, "k4"), "P10C-APIKEY")
    cell("m01.api-key-shares-quota",
         not ok and "forbiddenToSend" in raw and "SuzuMail" in raw, raw)



def phase_p11():
    # Precondition (orchestrator): hero's quota row was corrupted in
    # the store while the server was stopped. A send must fail closed
    # with the 451 verification error — never sail through unlimited,
    # never reset the counters.
    ok, code, text = smtp_send(f"hero@{DOMAIN}", PW, exts(1, "z1"),
                               "P11-CORRUPT-STATE")
    cell("m02.corrupt-state-fails-closed",
         not ok and code == 451 and "could not be verified" in text,
         f"{code} {text}")


PHASES = {
    "setup": phase_setup, "p587": phase_p587, "p1a": phase_p1a,
    "p1a2": phase_p1a2, "p1b": phase_p1b, "p1c": phase_p1c,
    "p1d": phase_p1d, "p2": phase_p2, "p2b": phase_p2b, "p6b": phase_p6b, "p7pre": phase_p7pre,
    "p3": phase_p3, "p4": phase_p4, "p5": phase_p5, "p6": phase_p6,
    "p7a": phase_p7a, "p7b": phase_p7b, "p8": phase_p8,
    "p9": phase_p9, "p10": phase_p10, "p10b": phase_p10b, "p10c": phase_p10c, "p10d": phase_p10d, "p11": phase_p11,
}

if __name__ == "__main__":
    load_state()
    phase = sys.argv[1]
    PHASES[phase]()
    sys.exit(1 if FAILS else 0)
