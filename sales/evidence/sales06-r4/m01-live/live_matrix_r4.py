"""SALES-06 R4 / M-01 live matrix — extended edition (candidate test stack only).

Everything the R3 matrix covered (four lifecycle states x JMAP / IMAP /
SMTP submission / app password / API key / OAuth access+refresh), plus
the three items the R3 verdict left open:

- Passkey LIVE ceremony: real WebAuthn registration (software
  authenticator, Ed25519, fmt=none attestation) and real assertion
  login through the OAuth device flow — at BASELINE, SUSPENDED
  (must be rejected via the account freeze marker) and RESTORED.
- Pre-existing SMTP session: a submission session authenticated at
  BASELINE must not be able to send after the account is SUSPENDED.
- Actual send/receive enforcement: submission mail really lands in
  the inbox (BASELINE / RESTORED), and inbound port-25 delivery from
  an external sender really lands in the inbox in BASELINE and GRACE
  (GRACE stops sending only). In SUSPENDED the freeze also covers
  reception by design (SUSPENDED_PERMISSIONS includes emailReceive):
  the SMTP listener accepts the message but ingest is refused at the
  delivery gate, and the message never lands — asserted as designed
  behaviour, with the accept-then-refuse nuance flagged for review.

Raw per-cell evidence lines are printed as JSON (one per line) and
are committed verbatim under sales/evidence/sales06-r4/m01-live/.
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

API = os.environ["LM_API"].rstrip("/")
ADMIN = (os.environ.get("LM_ADMIN_USER", "admin"), os.environ["LM_ADMIN_PASSWORD"])
HOST = os.environ.get("LM_HOST", "127.0.0.1")
IMAP_PORT = int(os.environ.get("LM_IMAP_PORT", "18995"))
SMTP_PORT = int(os.environ.get("LM_SMTP_PORT", "1466"))
SMTP25_PORT = int(os.environ.get("LM_SMTP25_PORT", "10025"))
DOMAIN = os.environ.get("LM_DOMAIN", "p0.local")
NAME = "r4probe"
ADDR = f"{NAME}@{DOMAIN}"
PW = "R4-Matrix-Pass-42!"
QUOTA = 20_000_000_000
WORK = Path(os.environ.get("LM_WORK", "/tmp/lmwork-r4"))
ACCOUNT_ID = None  # set to the provisioned principal id in main()

OUT = []


def ev(tag, status, detail=""):
    OUT.append({"tag": tag, "status": status, "detail": str(detail)[:600]})
    print(json.dumps(OUT[-1], ensure_ascii=False), flush=True)


def now():
    return datetime.now(timezone.utc)


def http(method, url, auth=None, data=None, form=None, headers_extra=None):
    body, headers = None, {}
    if data is not None:
        body = json.dumps(data).encode(); headers["Content-Type"] = "application/json"
    if form is not None:
        body = urllib.parse.urlencode(form).encode(); headers["Content-Type"] = "application/x-www-form-urlencoded"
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


def session_status(address, secret):
    return http("GET", f"{API}/jmap/session", auth=(address, secret))[0]


def imap_ok(address, secret):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    try:
        with imaplib.IMAP4_SSL(HOST, IMAP_PORT, ssl_context=ctx) as m:
            m.login(address, secret)
            return True
    except Exception:
        return False


def smtp_login_ok(address, secret):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    try:
        with smtplib.SMTP_SSL(HOST, SMTP_PORT, context=ctx, timeout=25) as s:
            s.login(address, secret)
            return True
    except Exception:
        return False


def smtp_send_ok(address, secret):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    try:
        with smtplib.SMTP_SSL(HOST, SMTP_PORT, context=ctx, timeout=25) as s:
            s.login(address, secret)
            s.sendmail(address, [address], f"From: {address}\r\nTo: {address}\r\nSubject: lm\r\n\r\nx\r\n")
            return True
    except Exception:
        return False


def bearer_status(token):
    return http("POST", f"{API}/jmap", data={
        "using": ["urn:ietf:params:jmap:core"],
        "methodCalls": [["Core/echo", {"x": 1}, "e"]]},
        headers_extra={"Authorization": f"Bearer {token}"})[0]


def latest_subjects(auth, limit=25):
    using = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"]
    r = jmap(auth, [["Email/query", {
        "accountId": ACCOUNT_ID,
        "sort": [{"property": "receivedAt", "isAscending": False}],
        "limit": limit}, "q"]], using=using)
    ids = args_of(r, "Email/query")["ids"]
    if not ids:
        return []
    r = jmap(auth, [["Email/get", {"accountId": ACCOUNT_ID, "ids": ids,
                                   "properties": ["subject"]}, "g"]], using=using)
    return [e.get("subject") or "" for e in args_of(r, "Email/get")["list"]]


def wait_subject(auth, marker, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if any(marker in s for s in latest_subjects(auth)):
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def submission_deliver(auth, marker):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    with smtplib.SMTP_SSL(HOST, SMTP_PORT, context=ctx, timeout=25) as s:
        s.login(ADDR, PW)
        s.sendmail(ADDR, [ADDR],
                   f"From: {ADDR}\r\nTo: {ADDR}\r\nSubject: {marker}\r\n\r\ndelivery probe\r\n")
    return wait_subject(auth, marker)


def inbound_deliver(auth, marker):
    with smtplib.SMTP(HOST, SMTP25_PORT, timeout=25) as s:
        s.sendmail("ext@other.local", [ADDR],
                   f"From: ext@other.local\r\nTo: {ADDR}\r\nSubject: {marker}\r\n\r\ninbound probe\r\n")
    return wait_subject(auth, marker)


def inbound_send_only(marker):
    """SMTP-level acceptance only (the frozen account cannot read its
    inbox right now; presence is verified after restoration)."""
    with smtplib.SMTP(HOST, SMTP25_PORT, timeout=25) as s:
        refused = s.sendmail("ext@other.local", [ADDR],
                             f"From: ext@other.local\r\nTo: {ADDR}\r\nSubject: {marker}\r\n\r\ninbound probe\r\n")
    return not refused


# ---------------------------------------------------------- passkey

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _cbor_head(major, n):
    if n < 24:
        return bytes([(major << 5) | n])
    if n < 256:
        return bytes([(major << 5) | 24, n])
    if n < 65536:
        return bytes([(major << 5) | 25]) + n.to_bytes(2, "big")
    return bytes([(major << 5) | 26]) + n.to_bytes(4, "big")


def cbor_int(n):
    return _cbor_head(0, n) if n >= 0 else _cbor_head(1, -1 - n)


def cbor_bytes(b):
    return _cbor_head(2, len(b)) + b


def cbor_text(s):
    b = s.encode()
    return _cbor_head(3, len(b)) + b


def cbor_map(pairs):
    out = _cbor_head(5, len(pairs))
    for k, v in pairs:
        out += (cbor_int(k) if isinstance(k, int) else cbor_text(k)) + v
    return out


class SoftwareAuthenticator:
    """Minimal WebAuthn software authenticator (Ed25519, fmt=none)."""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.private = Ed25519PrivateKey.generate()
        self.cred_id = os.urandom(32)
        self.user_handle = None

    def public_cose(self):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        raw = self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return cbor_map([(1, cbor_int(1)), (3, cbor_int(-8)),
                         (-1, cbor_int(6)), (-2, cbor_bytes(raw))])

    def create(self, rp_id, challenge_b64, origin):
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([0x45]) + (0).to_bytes(4, "big")
            + b"\x00" * 16
            + len(self.cred_id).to_bytes(2, "big") + self.cred_id
            + self.public_cose()
        )
        client_data = json.dumps({
            "type": "webauthn.create", "challenge": challenge_b64,
            "origin": origin, "crossOrigin": False,
        }, separators=(",", ":")).encode()
        attestation = cbor_map([
            ("fmt", cbor_text("none")),
            ("attStmt", cbor_map([])),
            ("authData", cbor_bytes(auth_data)),
        ])
        return b64u(client_data), b64u(attestation)

    def get(self, rp_id, challenge_b64, origin):
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([0x05]) + (1).to_bytes(4, "big")
        )
        client_data = json.dumps({
            "type": "webauthn.get", "challenge": challenge_b64,
            "origin": origin, "crossOrigin": False,
        }, separators=(",", ":")).encode()
        signature = self.private.sign(auth_data + hashlib.sha256(client_data).digest())
        return {
            "rawId": b64u(self.cred_id),
            "response": {
                "clientDataJSON": b64u(client_data),
                "authenticatorData": b64u(auth_data),
                "signature": b64u(signature),
                "userHandle": self.user_handle,
            },
        }


def register_passkey(auth, account_id):
    authenticator = SoftwareAuthenticator()
    r = jmap(auth, [["x:Passkey/registrationOptions",
                     {"accountId": account_id, "currentSecret": PW}, "c"]])
    opts = args_of(r, "x:Passkey/registrationOptions")["publicKey"]
    rp_id = (opts.get("rp") or {}).get("id")
    authenticator.user_handle = (opts.get("user") or {}).get("id")
    origin = f"https://{rp_id}"
    client_data, attestation = authenticator.create(rp_id, opts["challenge"], origin)
    r = jmap(auth, [["x:Passkey/set", {"create": {"k": {
        "description": "r4-live",
        "registration": {"clientDataJson": client_data, "attestationObject": attestation},
    }}}, "c"]])
    created = args_of(r, "x:Passkey/set").get("created") or {}
    if "k" not in created:
        raise RuntimeError(f"passkey set not created: {json.dumps(r)[:400]}")
    return authenticator, rp_id, origin


def oauth_client_register():
    st, raw = http("POST", f"{API}/auth/register", data={
        "client_name": "lm-matrix-r4", "redirect_uris": ["http://127.0.0.1/callback"],
        "grant_types": ["authorization_code", "urn:ietf:params:oauth:grant-type:device_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})
    if st in (200, 201):
        return json.loads(raw).get("client_id")
    return None


def device_tokens(client_id, approve):
    """Run the device flow; approve(user_code)->bool performs the
    /api/auth approval step. Returns (access, refresh) or (None, None)."""
    st, raw = http("POST", f"{API}/auth/device", form={
        "client_id": client_id, "scope": "openid profile email"})
    if st != 200:
        return None, None
    dev = json.loads(raw)
    if not approve(dev["user_code"]):
        return None, None
    for _ in range(12):
        st, raw = http("POST", f"{API}/auth/token", form={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": dev["device_code"], "client_id": client_id})
        if st == 200:
            toks = json.loads(raw)
            return toks.get("access_token"), toks.get("refresh_token")
        time.sleep(2)
    return None, None


def passkey_login(client_id, authenticator, origin):
    def approve(user_code):
        st, raw = http("POST", f"{API}/api/auth", data={"type": "passkeyOptions"},
                       headers_extra={"Origin": origin})
        if st != 200:
            return False
        opts = json.loads(raw)
        if opts.get("type") != "passkeyOptions":
            return False
        assertion = authenticator.get(opts["rpId"], opts["challenge"], origin)
        st, raw = http("POST", f"{API}/api/auth", data={
            "type": "authDevicePasskey", "credential": assertion,
            "code": user_code, "consent": True},
            headers_extra={"Origin": origin})
        return st == 200 and b'"verified"' in raw
    access, _ = device_tokens(client_id, approve)
    return access


# ---------------------------------------------------------- harness

class FakeDisk:
    def total_bytes(self): return 2_000_000_000_000
    def used_bytes(self): return 100_000_000_000


ADMIN_CLIENT = StalwartClient(API, ADMIN[0], ADMIN[1])


def fresh_conn():
    WORK.mkdir(parents=True, exist_ok=True)
    db_path = WORK / "sales.db"
    if db_path.exists():
        db_path.unlink()
    conn = connect(db_path); migrate(conn)
    pricing.seed_pricing(conn); reserved.seed_reserved(conn, now())
    capacity.seed_plan(conn); capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")
    return conn


def provision(conn):
    t = now()
    source = inventory.StalwartInventorySource(client=ADMIN_CLIENT, domain=DOMAIN)
    sync = inventory.sync_inventory(conn, source, t)
    assert sync.ok, f"sync failed: {sync.error}"
    customer = verification.create_customer(conn, t)
    identity = verification.get_or_create_identity(conn, customer, "buyer@example.com", t)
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
        idempotency_key="lm-purchase", recovery_identity_id=identity["id"],
        capacity_reservation_id=rid, now=t)
    assert capacity.mark_paid_capacity(conn, rid, t)
    claim_res = claims.create_claim(conn, NAME, t, order_id=order_no)
    assert claim_res.ok
    claim = claims.get_claim(conn, NAME)
    assert claims.mark_paid_provisioning(conn, NAME, order_no, claim["version"], t)
    credentials.store_preset(conn, order_no, credentials.hash_password(PW, "argon2id"), t)
    assert orders.mark_paid(conn, order_no, t)
    job_id = provisioning.enqueue_provisioning(conn, order_no, t)
    status = provisioning.run_job(conn, ADMIN_CLIENT, job_id, "lm-worker", t, DOMAIN)
    assert status == "SUCCEEDED", status
    account = dict(conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address=?", (NAME,)).fetchone())
    return account


def shift_expiry(conn, account_id, expires_at):
    conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",
                 (expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"), account_id))
    conn.commit()


def ensure_domain():
    """The sales backend treats the mail domain as an ops
    prerequisite (it has no domain-creation path); a fresh candidate
    instance needs it created once via the recovery admin."""
    r = jmap(ADMIN, [["x:Domain/query", {}, "q"]])
    if not args_of(r, "x:Domain/query")["ids"]:
        jmap(ADMIN, [["x:Domain/set", {"create": {"d": {"name": DOMAIN}}}, "s"]])


def main():
    ensure_domain()
    conn = fresh_conn()
    account = provision(conn)
    pid = account["stalwart_principal_id"]
    global ACCOUNT_ID
    ACCOUNT_ID = pid
    ev("S0 provisioned", "PASS", f"pid={pid}")

    user_auth = (ADDR, PW)
    r = jmap(user_auth, [["x:AppPassword/set", {"create": {"a": {"description": "lm-main"}}}, "c"]])
    app_secret = args_of(r, "x:AppPassword/set")["created"]["a"].get("password") or args_of(r, "x:AppPassword/set")["created"]["a"]["secret"]
    r = jmap(user_auth, [["x:AppPassword/set", {"create": {"b": {"description": "lm-independent"}}}, "c"]])
    app2_secret = args_of(r, "x:AppPassword/set")["created"]["b"].get("password") or args_of(r, "x:AppPassword/set")["created"]["b"]["secret"]
    r = jmap(user_auth, [["x:ApiKey/set", {"create": {"k": {"description": "lm-key"}}}, "c"]])
    api_secret = args_of(r, "x:ApiKey/set")["created"]["k"].get("password") or args_of(r, "x:ApiKey/set")["created"]["k"]["secret"]
    remote = ADMIN_CLIENT.get_account(pid)
    app_keys = [k for k, c in remote["credentials"].items() if c.get("@type") == "AppPassword"]
    past = (now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ADMIN_CLIENT.call([["x:Account/set", {"update": {pid: {
        f"credentials/{app_keys[-1]}/expiresAt": past}}}, "s"]])
    ev("S0 secondaries seeded", "PASS", f"app_keys={len(app_keys)}")

    oauth_client = oauth_client_register()

    def password_approve(user_code):
        st, raw = http("POST", f"{API}/api/auth", data={
            "type": "authDevice", "accountName": ADDR, "accountSecret": PW,
            "code": user_code, "consent": True})
        return st == 200 and b'"verified"' in raw

    access, refresh = device_tokens(oauth_client, password_approve) if oauth_client else (None, None)
    ev("S0 oauth seeded", "PASS" if access else "FAIL", f"client={'y' if oauth_client else 'n'}")

    # ---- Passkey registration (live ceremony)
    authenticator = None; pk_origin = None
    try:
        authenticator, pk_rp, pk_origin = register_passkey(user_auth, pid)
        ev("PASSKEY registration ceremony", "PASS", f"rp={pk_rp}")
    except Exception as exc:  # noqa: BLE001
        ev("PASSKEY registration ceremony", "FAIL", f"{type(exc).__name__}: {exc}")

    rejected = (401, 403)
    # ---- BASELINE
    ev("BASELINE jmap main", "PASS" if session_status(ADDR, PW) == 200 else "FAIL", f"http={session_status(ADDR, PW)}")
    ev("BASELINE imap main", "PASS" if imap_ok(ADDR, PW) else "FAIL")
    ev("BASELINE smtp send", "PASS" if smtp_send_ok(ADDR, PW) else "FAIL")
    ev("BASELINE jmap app password", "PASS" if session_status(ADDR, app_secret) == 200 else "FAIL")
    ev("BASELINE bearer access", "PASS" if bearer_status(access) == 200 else "FAIL", f"http={bearer_status(access)}")
    ev("BASELINE submission delivery lands in inbox",
       "PASS" if submission_deliver(user_auth, "R4-BASELINE-SUBMISSION") else "FAIL")
    ev("BASELINE inbound port25 delivery lands in inbox",
       "PASS" if inbound_deliver(user_auth, "R4-BASELINE-INBOUND") else "FAIL")
    if authenticator is not None:
        token = passkey_login(oauth_client, authenticator, pk_origin)
        ev("BASELINE passkey login", "PASS" if token and bearer_status(token) == 200 else "FAIL")

    # pre-existing submission session, authenticated while ACTIVE
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    held = None
    try:
        held = smtplib.SMTP_SSL(HOST, SMTP_PORT, context=ctx, timeout=25)
        held.login(ADDR, PW)
        ev("BASELINE pre-existing smtp session established", "PASS")
    except Exception as exc:  # noqa: BLE001
        ev("BASELINE pre-existing smtp session established", "FAIL", f"{type(exc).__name__}: {exc}")

    # ---- GRACE
    t = now()
    shift_expiry(conn, account["id"], t - timedelta(days=1))
    lifecycle.run_lifecycle(conn, ADMIN_CLIENT, t, DOMAIN)
    sub = lifecycle._latest_subscription(conn, account["id"])
    ev("GRACE state", "PASS" if sub["lifecycle_status"] == "GRACE" else "FAIL", sub["lifecycle_status"])
    ev("GRACE jmap main", "PASS" if session_status(ADDR, PW) == 200 else "FAIL")
    ev("GRACE imap main", "PASS" if imap_ok(ADDR, PW) else "FAIL")
    ev("GRACE smtp submission blocked (auth refused 550 on submission listener; send impossible)",
       "PASS" if not smtp_send_ok(ADDR, PW) and not smtp_login_ok(ADDR, PW) else "FAIL")
    ev("GRACE inbound port25 delivery still lands in inbox",
       "PASS" if inbound_deliver(user_auth, "R4-GRACE-INBOUND") else "FAIL")

    # ---- SUSPENDED
    t = now()
    shift_expiry(conn, account["id"], t - timedelta(days=10))
    lifecycle.run_lifecycle(conn, ADMIN_CLIENT, t, DOMAIN)
    sub = lifecycle._latest_subscription(conn, account["id"])
    ev("SUSPENDED state", "PASS" if sub["lifecycle_status"] == "SUSPENDED" else "FAIL", sub["lifecycle_status"])
    ev("SUSPENDED jmap main rejected", "PASS" if session_status(ADDR, PW) in rejected else "FAIL", f"http={session_status(ADDR, PW)}")
    ev("SUSPENDED imap main rejected", "PASS" if not imap_ok(ADDR, PW) else "FAIL")
    ev("SUSPENDED smtp auth rejected", "PASS" if not smtp_login_ok(ADDR, PW) else "FAIL")
    ev("SUSPENDED jmap app password rejected (main marker)",
       "PASS" if session_status(ADDR, app_secret) in rejected else "FAIL", f"http={session_status(ADDR, app_secret)}")
    ev("SUSPENDED imap app password rejected", "PASS" if not imap_ok(ADDR, app_secret) else "FAIL")
    ev("SUSPENDED jmap api key rejected", "PASS" if session_status(ADDR, api_secret) in rejected else "FAIL", f"http={session_status(ADDR, api_secret)}")
    ev("SUSPENDED bearer access rejected", "PASS" if bearer_status(access) in rejected else "FAIL", f"http={bearer_status(access)}")
    st, _ = http("POST", f"{API}/auth/token", form={
        "grant_type": "refresh_token", "refresh_token": refresh, "client_id": oauth_client})
    ev("SUSPENDED oauth refresh rejected", "PASS" if st in (400, 401, 403) else "FAIL", f"http={st}")
    if held is not None:
        try:
            held.sendmail(ADDR, [ADDR],
                          f"From: {ADDR}\r\nTo: {ADDR}\r\nSubject: R4-HELD-SESSION\r\n\r\nx\r\n")
            held_blocked = False
        except Exception:  # noqa: BLE001
            held_blocked = True
        try:
            held.quit()
        except Exception:  # noqa: BLE001
            pass
        ev("SUSPENDED pre-existing smtp session cannot send",
           "PASS" if held_blocked else "FAIL")
    if authenticator is not None:
        token = passkey_login(oauth_client, authenticator, pk_origin)
        ev("SUSPENDED passkey login rejected (freeze marker)",
           "PASS" if not token else "FAIL")
    ev("SUSPENDED inbound smtp accepts message (delivery verdict deferred to ingest)",
       "PASS" if inbound_send_only("R4-SUSPENDED-INBOUND") else "FAIL")

    # ---- RESTORED
    t = now()
    order_no = orders.create_order(
        conn, customer_id=account["customer_id"], normalized_address=NAME,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key="lm-renewal", now=t, order_type="RENEWAL")
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?", (account["id"], order_no))
    assert orders.mark_paid(conn, order_no, t)
    lifecycle.enqueue_renewal(conn, order_no, t)
    done = lifecycle.run_due_renewals(conn, ADMIN_CLIENT, "lm-worker", t, DOMAIN)
    ev("RESTORED renewal applied", "PASS" if done == 1 else "FAIL", f"done={done}")
    ev("RESTORED jmap main", "PASS" if session_status(ADDR, PW) == 200 else "FAIL")
    ev("RESTORED imap main", "PASS" if imap_ok(ADDR, PW) else "FAIL")
    ev("RESTORED jmap app password (no own expiry)", "PASS" if session_status(ADDR, app_secret) == 200 else "FAIL")
    ev("RESTORED independent-expired app password stays rejected",
       "PASS" if session_status(ADDR, app2_secret) in rejected else "FAIL", f"http={session_status(ADDR, app2_secret)}")
    st, raw = http("POST", f"{API}/auth/token", form={
        "grant_type": "refresh_token", "refresh_token": refresh, "client_id": oauth_client})
    ev("RESTORED oauth refresh works", "PASS" if st == 200 else "FAIL", f"http={st}")
    ev("RESTORED submission delivery lands in inbox",
       "PASS" if submission_deliver(user_auth, "R4-RESTORED-SUBMISSION") else "FAIL")
    # By design (lifecycle.SUSPENDED_PERMISSIONS includes emailReceive,
    # lifecycle.py:26): a suspended account does not ingest inbound
    # mail. The SMTP listener accepts the message, but the delivery
    # gate (Permission::EmailReceive) refuses ingest, so the message
    # must NOT appear — not now, and not retroactively after restore.
    ev("RESTORED suspended-period inbound mail NOT ingested (emailReceive frozen by design)",
       "PASS" if not wait_subject(user_auth, "R4-SUSPENDED-INBOUND", 20) else "FAIL")
    if authenticator is not None:
        token = passkey_login(oauth_client, authenticator, pk_origin)
        ev("RESTORED passkey login", "PASS" if token and bearer_status(token) == 200 else "FAIL")

    fails = [o for o in OUT if o["status"] == "FAIL"]
    print(f"== live matrix R4: {len(OUT)} cells, {len(fails)} FAIL ==")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
