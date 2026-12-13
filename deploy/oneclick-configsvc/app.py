#!/usr/bin/env python3
"""SuzuMail one-click configuration profile service (ONECLICK-01).

Generates per-account Apple configuration profiles (.mobileconfig) for
SuzuMail mailboxes and CMS-signs them with a DEDICATED profile-signing
certificate, so Apple Mail on iOS/macOS can set up an account with
one download + one password prompt.

Signing-key custody (R2 rework M-02): the signing key is a standalone
key pair generated solely for profile signing and mounted from its
own host directory. It is NOT any host's TLS private key — in
particular the login (webmail) TLS private key never enters this
container. Apple-side trust display of the dedicated signer is a
separate, owner-verified item (see deploy/ONECLICK-DEPLOY-RUNBOOK.md);
openssl verification of the CMS signature only proves the signature
is well-formed.

The profile contains ONLY public server parameters and the mailbox
address it was generated for. It never contains a password (there is
no password field in the payload at all); Apple Mail asks the user
for the account password once, at install/first-sync time.

Endpoints (the service itself is internal-only; Caddy routes the two
public paths to it):
  GET /config/mobileconfig?email=<addr>   (via https://login.nopei.com)
  GET /email.mobileconfig?email=<addr>    (via https://autoconfig.nopei.com)
  GET /config/healthz                     -> 200 "ok"

Signing: `openssl smime -sign -binary -outform DER -nodetach` with
the certificate files named by CONFIGSVC_SIGN_CERT / CONFIGSVC_SIGN_KEY.
The files are read by openssl on every request, so rotating the
signing certificate needs no restart.

Chain embedding (second-review P2, 2026-12-13): `-signer` reads only
the FIRST certificate from the signer file, so when the signer is a
CA-issued leaf, any intermediates must be passed via `-certfile` or
they silently never reach the CMS SignedData — and a verifier that
has not already cached those intermediates (e.g. an iOS device) can
then fail to build the chain and show the profile as unverified.
sign_profile() therefore resolves a chain file on every request:
CONFIGSVC_SIGN_CHAIN when set (and present), otherwise any extra
certificates bundled after the first one in CONFIGSVC_SIGN_CERT
itself (fullchain-style). Renewal note: pointing CONFIGSVC_SIGN_CHAIN
at the certbot `chain.pem` of the signer's lineage needs no
renewal-time action — certbot regenerates that file in place at
every renewal, and it is re-read per request. A lone dedicated
(self-signed) signer has no chain: nothing is passed and behaviour
is unchanged.

Resource hard bounds (R2 rework M-01): signing operations run under
a global semaphore (CONFIGSVC_SIGN_CONCURRENCY); when no slot frees
within CONFIGSVC_SIGN_ACQUIRE_TIMEOUT seconds the request is refused
with 503 instead of queueing without bound. Accepted connections are
likewise capped (CONFIGSVC_MAX_CONNECTIONS); excess connections get
an immediate raw 503 and are closed. The container's memory/PID caps
(compose) are the last-resort backstop, not the overload mechanism.

Rate limiting is per REAL client IP, not per proxy peer: the Caddy
reverse proxy replaces X-Real-IP with the address of its own TCP
peer (header_up in deploy/proxy/Caddyfile), and this service trusts
that header ONLY when its immediate peer belongs to the configured
trusted-proxy networks (CONFIGSVC_TRUSTED_PROXIES, R2 rework M-06 —
the dedicated proxy<->configsvc network, never "any private
address"). The in-memory counter table is size-capped
(CONFIGSVC_RATE_MAX_KEYS) with expiry sweeps, because the keys are
client-controlled input.

Log hygiene (M-10; R3 rework): request log lines record ONLY the
method, the path (never the query string) and the status code, so a
mailbox address cannot reach the log in plain OR URL-encoded (%40)
form — post-hoc masking of the raw request line cannot catch the
encoded form. The remaining non-request log lines still pass through
an e-mail mask plus a query-string strip as defence in depth.
"""
import ipaddress
import os
import plistlib
import re
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAIL_HOST = os.environ.get("CONFIGSVC_MAIL_HOST", "inbound.nopei.com")
DOMAIN = os.environ.get("CONFIGSVC_DOMAIN", "nopei.com")
CERT_FILE = os.environ.get(
    "CONFIGSVC_SIGN_CERT", "/etc/suzumail-signing/cert.pem"
)
KEY_FILE = os.environ.get(
    "CONFIGSVC_SIGN_KEY", "/etc/suzumail-signing/key.pem"
)
# Optional explicit chain file for `-certfile` (see the module
# docstring). Empty = derive from CERT_FILE when it bundles extra
# certificates beyond the signer.
CHAIN_FILE = os.environ.get("CONFIGSVC_SIGN_CHAIN", "")
PORT = int(os.environ.get("CONFIGSVC_PORT", "8080"))
RATE_LIMIT = int(os.environ.get("CONFIGSVC_RATE_LIMIT", "20"))
RATE_WINDOW = 60.0
# Hard cap on distinct rate-limit keys (pre-review S-03): inserting a
# new key at capacity sweeps expired keys first, then evicts the
# least-recently active ones, so the table can never grow unbounded.
MAX_RATE_KEYS = max(1, int(os.environ.get("CONFIGSVC_RATE_MAX_KEYS", "4096")))
# Per-connection socket timeout for the HTTP handler (pre-review
# G1-F03): without it, a slow-loris connection pins a handler thread.
SOCKET_TIMEOUT = float(os.environ.get("CONFIGSVC_SOCKET_TIMEOUT", "30"))
# Global signing concurrency (R2 rework M-01): each signing spawns an
# openssl subprocess plus temp files, so the number of signs in flight
# is a hard resource budget, independent of the per-client rate limit.
SIGN_CONCURRENCY = max(1, int(os.environ.get("CONFIGSVC_SIGN_CONCURRENCY", "2")))
SIGN_ACQUIRE_TIMEOUT = float(
    os.environ.get("CONFIGSVC_SIGN_ACQUIRE_TIMEOUT", "2")
)
# Accepted-connection ceiling (R2 rework M-01): handler threads are
# bounded; excess connections are refused immediately, never queued.
MAX_CONNECTIONS = max(1, int(os.environ.get("CONFIGSVC_MAX_CONNECTIONS", "32")))
# Bodies are meaningless on this GET/HEAD-only service; anything
# claiming a large one is refused (R2 rework M-01).
MAX_REQUEST_BODY = 65536
# Networks whose peers may speak for the real client via X-Real-IP
# (R2 rework M-06). Default: loopback only (direct local probes). The
# compose template sets this to the dedicated proxy network subnet.
TRUSTED_PROXIES = []
for _cidr in os.environ.get(
    "CONFIGSVC_TRUSTED_PROXIES", "127.0.0.0/8,::1/128"
).split(","):
    _cidr = _cidr.strip()
    if _cidr:
        TRUSTED_PROXIES.append(ipaddress.ip_network(_cidr))

# Fixed UUID namespace for deterministic per-account payload UUIDs
# (regenerated profiles replace the previous install instead of
# stacking duplicates).
NAMESPACE = uuid.UUID("6f1c2f42-9d3a-4b5e-8c7d-2a51e0b47c19")

# Sales naming rules for @nopei.com local parts: 1-32 chars, starts
# with a lowercase letter or digit, then [a-z0-9._%+-].
EMAIL_RE = re.compile(
    r"^[a-z0-9][a-z0-9._%+\-]{0,31}@" + re.escape(DOMAIN) + r"$"
)
EMAIL_TEXT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def mask_emails(text):
    """Mask e-mail addresses for logs (R2 rework M-10): keep the
    first local-part character and the domain, drop the rest."""
    return EMAIL_TEXT_RE.sub(
        lambda m: m.group(0)[0] + "***@" + m.group(0).split("@", 1)[1],
        text,
    )


_hits = {}
_hits_lock = threading.Lock()
_sign_slots = threading.BoundedSemaphore(SIGN_CONCURRENCY)
_conn_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)


def _sweep_hits_locked(now):
    """Drop expired keys, then evict least-recently active ones
    until the table is below MAX_RATE_KEYS. Caller holds the lock."""
    stale = [k for k, q in _hits.items()
             if not q or now - q[-1] > RATE_WINDOW]
    for k in stale:
        del _hits[k]
    while len(_hits) >= MAX_RATE_KEYS:
        oldest = min(_hits, key=lambda k: _hits[k][-1] if _hits[k] else 0.0)
        del _hits[oldest]


def rate_limited(key):
    now = time.monotonic()
    with _hits_lock:
        q = _hits.get(key)
        if q is None:
            if len(_hits) >= MAX_RATE_KEYS:
                _sweep_hits_locked(now)
            q = _hits.setdefault(key, deque())
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        return False


def _is_trusted_proxy(peer):
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(ip in net for net in TRUSTED_PROXIES)


def client_key(peer, headers):
    """Rate-limit identity for one request (pre-review G1-F01,
    narrowed by R2 rework M-06).

    The service is reachable only through the Caddy reverse proxy
    (dedicated internal network, no host ports), and Caddy REPLACES
    X-Real-IP with the address of its own TCP peer, so a requester
    cannot forge the header through the proxy path. It is honoured
    only when the immediate peer is inside CONFIGSVC_TRUSTED_PROXIES
    (the dedicated proxy network); anything else — direct exposure,
    a peer on some other private network, a malformed value — falls
    back to the peer address. Before the G1-F01 fix the peer address
    (always Caddy's) was the key, so all users shared a single rate
    bucket; the pre-R2 rule trusted ANY private peer, which M-06
    narrowed to the actual proxy source.
    """
    if peer and _is_trusted_proxy(peer):
        raw = (headers.get("X-Real-IP") or "").strip()
        if raw:
            try:
                return str(ipaddress.ip_address(raw))
            except ValueError:
                pass
    return peer


def build_profile(email):
    mail_uuid = str(
        uuid.uuid5(NAMESPACE, "suzumail-mobileconfig:mail:" + email)
    ).upper()
    top_uuid = str(
        uuid.uuid5(NAMESPACE, "suzumail-mobileconfig:top:" + email)
    ).upper()
    mail_payload = {
        "PayloadType": "com.apple.mail.managed",
        "PayloadVersion": 1,
        "PayloadIdentifier": "life.suzu.oneclick.mail." + mail_uuid,
        "PayloadUUID": mail_uuid,
        "PayloadDisplayName": "SuzuMail",
        "PayloadDescription": "SuzuMail mailbox " + email,
        "EmailAccountDescription": "SuzuMail (" + email + ")",
        "EmailAccountName": email,
        "EmailAccountType": "EmailTypeIMAP",
        "EmailAddress": email,
        "IncomingMailServerAuthentication": "EmailAuthPassword",
        "IncomingMailServerHostName": MAIL_HOST,
        "IncomingMailServerPortNumber": 993,
        "IncomingMailServerUseSSL": True,
        "IncomingMailServerUsername": email,
        "OutgoingMailServerAuthentication": "EmailAuthPassword",
        "OutgoingMailServerHostName": MAIL_HOST,
        "OutgoingMailServerPortNumber": 465,
        "OutgoingMailServerUseSSL": True,
        "OutgoingMailServerUsername": email,
        "OutgoingPasswordSameAsIncoming": True,
    }
    profile = {
        "PayloadType": "Configuration",
        "PayloadVersion": 1,
        "PayloadIdentifier": "life.suzu.oneclick." + top_uuid,
        "PayloadUUID": top_uuid,
        "PayloadDisplayName": "SuzuMail",
        "PayloadOrganization": "SuzuMail",
        "PayloadDescription": (
            "Sets up the SuzuMail mailbox "
            + email
            + " in Apple Mail. This profile stores no password; "
            "Mail will ask for the mailbox password once."
        ),
        "PayloadContent": [mail_payload],
    }
    return plistlib.dumps(profile, fmt=plistlib.FMT_XML, sort_keys=True)


_CERT_BLOCK_RE = re.compile(
    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.S,
)


def _certfile_path(td):
    """Resolve the `-certfile` argument for the signing command.

    Returns a filesystem path holding the chain certificates to
    embed in the CMS, or None when the signer has no chain (the
    dedicated self-signed signer). `td` is the per-request temp
    directory, used when the chain has to be extracted from a
    fullchain-style CERT_FILE.
    """
    if CHAIN_FILE:
        if os.path.isfile(CHAIN_FILE):
            return CHAIN_FILE
        print(
            "CONFIGSVC_SIGN_CHAIN set but not a file: " + CHAIN_FILE,
            flush=True,
        )
    try:
        with open(CERT_FILE, "rb") as f:
            pem = f.read()
    except OSError:
        return None
    blocks = _CERT_BLOCK_RE.findall(pem)
    if len(blocks) <= 1:
        return None
    chain_path = os.path.join(td, "chain.pem")
    with open(chain_path, "wb") as f:
        f.write(b"\n".join(blocks[1:]) + b"\n")
    return chain_path


def sign_profile(plist_bytes):
    with tempfile.TemporaryDirectory(prefix="oneclick-") as td:
        src = os.path.join(td, "profile.mobileconfig")
        dst = os.path.join(td, "signed.mobileconfig")
        with open(src, "wb") as f:
            f.write(plist_bytes)
        cmd = [
            "openssl", "smime", "-sign", "-binary",
            "-in", src, "-out", dst, "-outform", "DER", "-nodetach",
            "-signer", CERT_FILE, "-inkey", KEY_FILE,
        ]
        certfile = _certfile_path(td)
        if certfile:
            cmd += ["-certfile", certfile]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=20,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "openssl sign failed: "
                + proc.stderr.decode("utf-8", "replace")[:300]
            )
        with open(dst, "rb") as f:
            return f.read()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # StreamRequestHandler applies this as the per-connection socket
    # timeout (pre-review G1-F03).
    timeout = SOCKET_TIMEOUT

    def log_request(self, code="-", size="-"):  # M-10 (R3 rework)
        # Record method, path WITHOUT query string, and status code
        # only. The query string carries the mailbox address; it must
        # never reach the log, literally or URL-encoded.
        try:
            path = urlparse(self.path).path
        except Exception:
            path = "-"
        print("%s - %s %s %s" % (self.address_string(), self.command,
                                 path, code), flush=True)

    def log_message(self, fmt, *args):
        # Non-request lines (protocol errors): strip any query string
        # and keep the e-mail mask as a second line of defence.
        line = "%s - %s" % (self.address_string(), fmt % args)
        line = re.sub(r"\?[^\s\"']*", "", line)
        print(mask_emails(line), flush=True)

    def _send(self, code, body, ctype="text/plain; charset=utf-8",
              extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _body_too_large(self):
        raw = self.headers.get("Content-Length")
        if raw is None:
            return False
        try:
            return int(raw) > MAX_REQUEST_BODY
        except ValueError:
            return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/config/healthz", "/healthz"):
            return self._send(200, b"ok")
        if path not in ("/config/mobileconfig", "/email.mobileconfig"):
            return self._send(404, b"not found")
        if self._body_too_large():
            return self._send(413, b"request too large")
        if rate_limited(client_key(self.client_address[0], self.headers)):
            return self._send(429, b"too many requests")
        email = (parse_qs(parsed.query).get("email") or [""])[0].strip().lower()
        if not EMAIL_RE.match(email or ""):
            return self._send(400, b"invalid email")
        # Global signing budget (M-01): refuse fast when saturated
        # instead of queueing openssl subprocesses without bound.
        if not _sign_slots.acquire(timeout=SIGN_ACQUIRE_TIMEOUT):
            return self._send(503, b"signing busy, retry later")
        try:
            signed = sign_profile(build_profile(email))
        except Exception as exc:  # signing backend failure
            print("sign error for %s: %s" % (mask_emails(email), exc),
                  flush=True)
            return self._send(500, b"signing failed")
        finally:
            _sign_slots.release()
        return self._send(
            200,
            signed,
            ctype="application/x-apple-aspen-config",
            extra={
                "Content-Disposition":
                    'attachment; filename="suzumail.mobileconfig"',
                "Cache-Control": "no-store",
            },
        )

    def do_HEAD(self):
        # Lightweight HEAD (pre-review G1-F03): same routing and
        # validation as GET, but never signs — a HEAD probe must not
        # burn a signing operation. No Content-Length is sent (the
        # signed length is unknowable without signing), so the
        # connection is closed after the headers.
        self.close_connection = True
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/config/healthz", "/healthz"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            return self.end_headers()
        if path not in ("/config/mobileconfig", "/email.mobileconfig"):
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            return self.end_headers()
        if self._body_too_large():
            self.send_response(413)
            return self.end_headers()
        if rate_limited(client_key(self.client_address[0], self.headers)):
            self.send_response(429)
            return self.end_headers()
        email = (parse_qs(parsed.query).get("email") or [""])[0].strip().lower()
        if not EMAIL_RE.match(email or ""):
            self.send_response(400)
            return self.end_headers()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-apple-aspen-config")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="suzumail.mobileconfig"',
        )
        self.send_header("Cache-Control", "no-store")
        return self.end_headers()


class Server(ThreadingHTTPServer):
    """Threading server with a hard accepted-connection ceiling
    (R2 rework M-01). When the ceiling is reached, the connection is
    answered with an immediate raw 503 and closed — never queued."""

    daemon_threads = True

    def process_request(self, request, client_address):
        if not _conn_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: 4\r\n"
                    b"Connection: close\r\n\r\nbusy"
                )
            except OSError:
                pass
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            _conn_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            _conn_slots.release()


if __name__ == "__main__":
    server = Server(("0.0.0.0", PORT), Handler)
    print("oneclick-configsvc listening on %d" % PORT, flush=True)
    server.serve_forever()
