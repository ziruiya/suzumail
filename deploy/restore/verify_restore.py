#!/usr/bin/env python3
"""SuzuMail restore verification suite (repo version).

Compares a scratch-restored Stalwart against the source stack and
fails (exit 1) on the first category that does not match:

  1. per-mailbox message counts + Message-ID set hashes (IMAP)
  2. sampled messages byte-for-byte (full RFC822 via IMAP)
  3. attachment integrity: a message carrying an attachment is
     fetched on both sides; the attachment payload hash must match
     (proves blob store content, not just metadata)
  4. account authentication with the account's real password
     (JMAP session) — proves credential/auth data survived
  5. contacts: JMAP addressbook object count, source vs scratch
  6. calendar: JMAP calendar-event object count, source vs scratch
  7. settings readback on scratch vs the frozen manifest values
  8. key material: DKIM signature objects and TLS certificate
     objects, source vs scratch (management API)

Configuration via environment (defaults match the P0 test stack):
  SRC_IMAP_HOST/PORT   (127.0.0.1/18993)   SCR_IMAP_HOST/PORT ($SCRATCH_IP/993)
  SRC_HTTP             management base of source  (http://127.0.0.1:19080)
  SCR_HTTP             management base of scratch (http://$SCRATCH_IP:8080)
  ADMIN_USER/ADMIN_PASS  management credentials (both sides)
  TEST_ACCOUNT/TEST_PASSWORD  a real account for auth/contacts/calendar
  MANIFEST             path to config/settings-manifest.json values
                       to spot-check (JSON: {"x:Email": {...}, ...});
                       skipped when unset
"""
import base64
import email
import hashlib
import http.client
import imaplib
import json
import os
import re
import ssl
import sys
import urllib.request

FAIL = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def env(k, d):
    return os.environ.get(k, d)


SRC_IMAP = (env("SRC_IMAP_HOST", "127.0.0.1"), int(env("SRC_IMAP_PORT", "18993")))
SCR_IMAP = (env("SCR_IMAP_HOST", env("SCRATCH_IP", "127.0.0.1")), int(env("SCR_IMAP_PORT", "993")))
SRC_HTTP = env("SRC_HTTP", "http://127.0.0.1:19080")
SCR_HTTP = env("SCR_HTTP", "http://%s:8080" % env("SCRATCH_IP", "127.0.0.1"))
ADMIN = (env("ADMIN_USER", "admin"), env("ADMIN_PASS", ""))
ADMIN_ACCT = env("ADMIN_ACCT", "d333333")
ACCOUNT = env("TEST_ACCOUNT", "")
PASSWORD = env("TEST_PASSWORD", "")

CTX = ssl._create_unverified_context()


def imap_audit(host, port):
    m = imaplib.IMAP4_SSL(host, port, ssl_context=CTX)
    m.login(ACCOUNT, PASSWORD)
    result = {}
    typ, boxes = m.list()
    names = [b.decode().rsplit(' "/" ', 1)[-1].strip().strip('"') for b in boxes]
    for name in names:
        m.select(f'"{name}"', readonly=True)
        typ, d = m.search(None, "ALL")
        nums = d[0].split()
        mids = []
        CH = 2000
        for i in range(0, len(nums), CH):
            chunk = nums[i:i + CH]
            rng = chunk[0].decode() + ":" + chunk[-1].decode()
            typ, data = m.fetch(rng, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for item in data:
                if isinstance(item, tuple):
                    mm = re.search(rb"Message-ID:\s*<([^>]+)>", item[1], re.I)
                    if mm:
                        mids.append(mm.group(1).decode())
        mids.sort()
        result[name] = {
            "count": len(nums), "mid_count": len(mids),
            "mid_sha256": hashlib.sha256("\n".join(mids).encode()).hexdigest()}
    m.logout()
    return result


def fetch_by_mid(host, port, mid):
    """Fetch a message by Message-ID via client-side scan.
    (Server-side HEADER Message-ID search proved unreliable on
    Stalwart — it returns empty for existing messages.)"""
    m = imaplib.IMAP4_SSL(host, port, ssl_context=CTX)
    m.login(ACCOUNT, PASSWORD)
    raw = None
    typ, boxes = m.list()
    names = [b.decode().rsplit(' "/" ', 1)[-1].strip().strip('"') for b in boxes]
    for name in names:
        m.select(f'"{name}"', readonly=True)
        typ, d = m.search(None, "ALL")
        for n in d[0].split():
            typ, data = m.fetch(n, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            hdr = b"".join(p[1] for p in data if isinstance(p, tuple)).decode("utf-8", "replace")
            mm = re.search(r"Message-ID:\s*<([^>]+)>", hdr, re.I)
            if mm and mm.group(1) == mid:
                typ, data = m.fetch(n, "(RFC822)")
                raw = b"".join(p[1] for p in data if isinstance(p, tuple))
                break
        if raw is not None:
            break
    m.logout()
    return raw


def find_attachment_mid(host, port):
    """First Message-ID (any mailbox) whose message has an
    attachment part, or None. All mailboxes are searched: spam
    filtering may file drill fixtures into Junk Mail."""
    m = imaplib.IMAP4_SSL(host, port, ssl_context=CTX)
    m.login(ACCOUNT, PASSWORD)
    _, boxes = m.list()
    names = []
    for raw in boxes:
        nm = raw.decode("utf-8", "replace").rsplit(' "/" ', 1)[-1].strip().strip('"')
        names.append(nm)
    found = None
    for name in names:
        m.select(f'"{name}"', readonly=True)
        typ, d = m.search(None, "ALL")
        for n in d[0].split()[:2000]:
            typ, data = m.fetch(n, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID CONTENT-TYPE)])")
            hdr = b"".join(p[1] for p in data if isinstance(p, tuple)).decode("utf-8", "replace")
            if "multipart/mixed" in hdr.lower():
                mm = re.search(r"Message-ID:\s*<([^>]+)>", hdr, re.I)
                if mm:
                    found = mm.group(1)
                    break
        if found:
            break
    m.logout()
    return found


def attachment_hash(raw):
    msg = email.message_from_bytes(raw)
    for part in msg.walk():
        disp = part.get_content_disposition()
        if disp == "attachment":
            payload = part.get_payload(decode=True) or b""
            return hashlib.sha256(payload).hexdigest(), part.get_filename()
    return None, None


def http_json(base, path, user, pw, method="GET", body=None):
    url = base + path
    req = urllib.request.Request(url, method=method)
    req.add_header("Authorization",
                   "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode())
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data=data, context=CTX, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


def jmap(base, user, pw, calls, account_id=None):
    if account_id:
        calls = [[m, dict(a, accountId=account_id), t] for m, a, t in calls]
    body = {"using": ["urn:ietf:params:jmap:core",
                      "urn:ietf:params:jmap:mail",
                      "urn:ietf:params:jmap:contacts",
                      "urn:ietf:params:jmap:calendars"],
            "methodCalls": calls}
    return http_json(base, "/jmap", user, pw, method="POST", body=body)


def session_account_id(base, user, pw):
    sess = http_json(base, "/jmap/session", user, pw)
    accounts = sess.get("accounts") or {}
    return next(iter(accounts), None)


def mgmt_call(base, method, args):
    """Management objects via the Stalwart JMAP extension surface
    (urn:stalwart:jmap, admin pseudo-account) — the shape proven in
    the P0/P1 drills."""
    body = {"using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
            "methodCalls": [[method, dict(args, accountId=ADMIN_ACCT), "0"]]}
    out = http_json(base, "/jmap", ADMIN[0], ADMIN[1], method="POST", body=body)
    return out["methodResponses"][0][1]


def mgmt_objects(base, expr):
    mr = mgmt_call(base, f"{expr}/get", {"ids": None})
    return len(mr.get("list", []))


def main():
    if not ACCOUNT or not PASSWORD or not ADMIN[1]:
        print("TEST_ACCOUNT / TEST_PASSWORD / ADMIN_PASS must be set")
        return 2

    # 1. counts + Message-ID hashes
    src = imap_audit(*SRC_IMAP)
    scr = imap_audit(*SCR_IMAP)
    check("mailbox counts + Message-ID hashes identical",
          src == scr,
          "" if src == scr else f"src={ {k: v['count'] for k, v in src.items()} } scr={ {k: v['count'] for k, v in scr.items()} }")

    # 2. sampled messages byte-for-byte (first/middle/last of INBOX)
    total = src.get("INBOX", {}).get("count", 0)
    if total:
        m = imaplib.IMAP4_SSL(*SRC_IMAP, ssl_context=CTX)
        m.login(ACCOUNT, PASSWORD)
        m.select('"INBOX"', readonly=True)
        typ, d = m.search(None, "ALL")
        nums = d[0].split()
        picks = [nums[0], nums[len(nums) // 2], nums[-1]]
        mids = []
        for n in picks:
            typ, data = m.fetch(n, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            hdr = b"".join(p[1] for p in data if isinstance(p, tuple))
            mids.append(re.search(rb"Message-ID:\s*<([^>]+)>", hdr, re.I).group(1).decode())
        m.logout()
        same = True
        for mid in mids:
            a = fetch_by_mid(*SRC_IMAP, mid)
            b = fetch_by_mid(*SCR_IMAP, mid)
            if not a or a != b:
                same = False
        check("sampled messages byte-for-byte identical", same)

    # 3. attachment integrity
    mid = find_attachment_mid(*SRC_IMAP)
    if mid:
        ha, fa = attachment_hash(fetch_by_mid(*SRC_IMAP, mid))
        hb, fb = attachment_hash(fetch_by_mid(*SCR_IMAP, mid))
        check("attachment payload identical", ha is not None and ha == hb,
              f"{fa} sha256={ha}")
    else:
        check("attachment payload identical", False,
              "no attachment message found in source INBOX sample")

    # 4. authentication with the real account password (JMAP session)
    try:
        sess = http_json(SCR_HTTP, "/jmap/session", ACCOUNT, PASSWORD)
        check("account password auth works on scratch (JMAP session)",
              bool(sess.get("accounts")))
    except Exception as e:
        check("account password auth works on scratch (JMAP session)", False, str(e))

    # 5+6. contacts & calendar counts via JMAP (account credentials)
    try:
        scr_aid = session_account_id(SCR_HTTP, ACCOUNT, PASSWORD)
        src_aid = session_account_id(SRC_HTTP, ACCOUNT, PASSWORD)
    except Exception:
        scr_aid = src_aid = None
    for label, method, args in (
            ("contacts", "ContactCard/get", {"ids": None}),
            ("calendar events", "CalendarEvent/query", {})):
        try:
            if method.endswith("/get"):
                r = jmap(SCR_HTTP, ACCOUNT, PASSWORD, [[method, args, "0"]], scr_aid)
                scr_n = len(r["methodResponses"][0][1].get("list", []))
                r = jmap(SRC_HTTP, ACCOUNT, PASSWORD, [[method, args, "0"]], src_aid)
                src_n = len(r["methodResponses"][0][1].get("list", []))
            else:
                r = jmap(SCR_HTTP, ACCOUNT, PASSWORD, [[method, args, "0"]], scr_aid)
                scr_n = len(r["methodResponses"][0][1].get("ids", []))
                r = jmap(SRC_HTTP, ACCOUNT, PASSWORD, [[method, args, "0"]], src_aid)
                src_n = len(r["methodResponses"][0][1].get("ids", []))
            check(f"{label}: JMAP counts equal (src={src_n} scr={scr_n})",
                  src_n == scr_n)
        except Exception as e:
            check(f"{label}: JMAP counts equal", False, str(e))

    # 7. settings readback spot-check (when a manifest is provided)
    manifest_path = env("MANIFEST", "")
    if manifest_path and os.path.exists(manifest_path):
        manifest = json.load(open(manifest_path))
        okall = True
        for obj, fields in manifest.get("spot_check", {}).items():
            mr = mgmt_call(SCR_HTTP, f"{obj}/get", {"ids": ["singleton"]})
            got = (mr.get("list") or [{}])[0]
            for k, want in fields.items():
                if got.get(k) != want:
                    okall = False
                    print(f"  setting mismatch {obj}.{k}: want {want} got {got.get(k)}")
        check("settings readback matches frozen values", okall)

    # 8. key material objects
    for label, expr in (("DKIM signature objects", "x:DkimSignature"),
                        ("TLS certificate objects", "x:TlsCertificate")):
        try:
            a = mgmt_objects(SRC_HTTP, expr)
            b = mgmt_objects(SCR_HTTP, expr)
            check(f"{label}: counts equal (src={a} scr={b})", a == b)
        except Exception as e:
            check(f"{label}: counts equal", False, str(e))

    print("\n" + ("VERIFY PASSED" if not FAIL else f"VERIFY FAILED: {FAIL}"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
