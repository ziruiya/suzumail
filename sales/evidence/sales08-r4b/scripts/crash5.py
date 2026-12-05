"""SALES-08 R3 crash-recovery / queue-failure driver (hooks stack).

Runs inside the s08c-driver container against the s08d-hooks server
(a test-hooks build of the candidate source: the shipped candidate
binary contains no pause hooks). The orchestrator kills the server
container at exact points of the debit -> queue -> settle sequence
and this driver verifies the aftermath.

Modes:
  setup                create domain + crash1/crashpeer accounts
  send SUBJECT [SIZE]  one submission: 1 external + 1 local rcpt
  sendonly SUBJECT N   one submission: N external rcpts (small body)
  subjects             list crashpeer's mailbox subjects (JSON)
"""
import json
import smtplib
import ssl
import sys
import urllib.request
import base64

sys.path.insert(0, "/app")

from sales_api import credentials  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

HOST = "s08d-hooks"
API = "http://s08d-hooks:8080"
DOMAIN = "s08.local"
ADMINPW = "S08d-Hooks-Admin-42"
PW = "S08c-User-Pass-42!x"
ADMIN = StalwartClient(API, "admin", ADMINPW)
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def out(obj):
    print(json.dumps(obj), flush=True)


def setup():
    r = ADMIN.call([["x:Domain/query", {}, "q"]])
    args = r[0][1] if isinstance(r, list) else {}
    ids = (args.get("ids") if isinstance(args, dict) else None) or []
    if not ids:
        ADMIN.call([["x:Domain/set",
                     {"create": {"d": {"name": DOMAIN}}}, "s"]])
    domid = ADMIN.domain_id_for(DOMAIN)
    for name in ("crash1", "crashpeer"):
        existing = ADMIN.call([["x:Account/query",
                                {"filter": {"name": name}}, "q"]])
        a = existing[0][1] if isinstance(existing, list) else {}
        if (a.get("ids") or []):
            continue
        ADMIN.create_account(
            name, domid, credentials.hash_password(PW, "argon2id"),
            20_000_000_000, "sales08-r4 crash driver")
    out({"setup": "ok", "domain": DOMAIN})


def send(subject, size=0, external_only=0):
    if external_only:
        rcpts = [f"ext{i}@ext.test" for i in range(external_only)]
    else:
        rcpts = ["ext1@ext.test", f"crashpeer@{DOMAIN}"]
    if size:
        # incompressible padding: repeated bytes would be zstd-
        # compressed by the store and defeat the full-store setup
        import secrets
        body = secrets.token_urlsafe(size)[:size]
    else:
        body = f"body {subject}"
    msg = (f"From: crash1@{DOMAIN}\r\nTo: {', '.join(rcpts)}\r\n"
           f"Subject: {subject}\r\n\r\n{body}\r\n")
    try:
        with smtplib.SMTP_SSL(HOST, 465, context=CTX, timeout=900) as srv:
            srv.login(f"crash1@{DOMAIN}", PW)
            refused = srv.sendmail(f"crash1@{DOMAIN}", rcpts, msg)
        if refused:
            out({"ok": False, "code": 0, "text": f"refused {refused}"})
            return 1
        out({"ok": True, "code": 250, "text": "accepted"})
        return 0
    except smtplib.SMTPResponseException as exc:
        out({"ok": False, "code": exc.smtp_code,
             "text": exc.smtp_error.decode(errors="replace")})
        return 1
    except Exception as exc:  # noqa: BLE001
        out({"ok": False, "code": -1,
             "text": f"{type(exc).__name__}: {exc}"})
        return 1


def setpeerquota(nbytes):
    existing = ADMIN.call([["x:Account/query",
                            {"filter": {"name": "crashpeer"}}, "q"]])
    a = existing[0][1] if isinstance(existing, list) else {}
    ids = a.get("ids") or []
    if not ids:
        out({"ok": False, "text": "crashpeer not found"})
        return 1
    pid = ids[0]
    ADMIN.call([["x:Account/set",
                 {"update": {pid: {"quotas": {"maxDiskQuota": int(nbytes)}}}},
                 "s"]])
    out({"ok": True, "pid": pid, "quota": int(nbytes)})
    return 0


def jmap(auth, calls):
    req = {"using": ["urn:ietf:params:jmap:core",
                     "urn:ietf:params:jmap:mail"],
           "methodCalls": calls}
    r = urllib.request.Request(
        f"{API}/jmap", data=json.dumps(req).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Basic " + base64.b64encode(
                     f"{auth[0]}:{auth[1]}".encode()).decode()})
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read())


def session_account_id(auth):
    r = urllib.request.Request(
        f"{API}/jmap/session",
        headers={"Authorization": "Basic " + base64.b64encode(
            f"{auth[0]}:{auth[1]}".encode()).decode()})
    with urllib.request.urlopen(r, timeout=30) as resp:
        sess = json.loads(resp.read())
    primary = sess.get("primaryAccounts") or {}
    return (primary.get("urn:ietf:params:jmap:mail")
            or primary.get("urn:ietf:params:jmap:core"))


def subjects():
    auth = (f"crashpeer@{DOMAIN}", PW)
    acct = session_account_id(auth)
    r = jmap(auth, [["Email/query",
                     {"accountId": acct, "filter": {}}, "q"]])
    ids = r["methodResponses"][0][1].get("ids") or []
    if not ids:
        out({"subjects": []})
        return 0
    r = jmap(auth, [["Email/get",
                     {"accountId": acct, "ids": ids,
                      "properties": ["subject"]}, "g"]])
    lst = r["methodResponses"][0][1].get("list") or []
    out({"subjects": [e.get("subject") for e in lst]})
    return 0


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "setup":
        setup()
    elif mode == "send":
        size = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        sys.exit(send(sys.argv[2], size))
    elif mode == "sendonly":
        sys.exit(send(sys.argv[2], 0, int(sys.argv[3])))
    elif mode == "sendbig":
        sys.exit(send(sys.argv[2], int(sys.argv[4]),
                      int(sys.argv[3])))
    elif mode == "setpeerquota":
        sys.exit(setpeerquota(int(sys.argv[2])))
    elif mode == "subjects":
        sys.exit(subjects())
