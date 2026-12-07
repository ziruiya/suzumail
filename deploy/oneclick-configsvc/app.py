#!/usr/bin/env python3
"""SuzuMail one-click configuration profile service (ONECLICK-01).

Generates per-account Apple configuration profiles (.mobileconfig) for
SuzuMail mailboxes and CMS-signs them with the login host's Let's
Encrypt certificate, so Apple Mail on iOS/macOS can set up an account
with one download + one password prompt.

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
The files are read by openssl on every request, so certificate
renewals (certbot) are picked up without a restart.
"""
import os
import plistlib
import re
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
    "CONFIGSVC_SIGN_CERT", "/certs/fullchain.pem"
)
KEY_FILE = os.environ.get("CONFIGSVC_SIGN_KEY", "/certs/privkey.pem")
PORT = int(os.environ.get("CONFIGSVC_PORT", "8080"))
RATE_LIMIT = int(os.environ.get("CONFIGSVC_RATE_LIMIT", "20"))
RATE_WINDOW = 60.0

# Fixed UUID namespace for deterministic per-account payload UUIDs
# (regenerated profiles replace the previous install instead of
# stacking duplicates).
NAMESPACE = uuid.UUID("6f1c2f42-9d3a-4b5e-8c7d-2a51e0b47c19")

# Sales naming rules for @nopei.com local parts: 1-32 chars, starts
# with a lowercase letter or digit, then [a-z0-9._%+-].
EMAIL_RE = re.compile(
    r"^[a-z0-9][a-z0-9._%+\-]{0,31}@" + re.escape(DOMAIN) + r"$"
)

_hits = {}
_hits_lock = threading.Lock()


def rate_limited(ip):
    now = time.monotonic()
    with _hits_lock:
        q = _hits.setdefault(ip, deque())
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        return False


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


def sign_profile(plist_bytes):
    with tempfile.TemporaryDirectory(prefix="oneclick-") as td:
        src = os.path.join(td, "profile.mobileconfig")
        dst = os.path.join(td, "signed.mobileconfig")
        with open(src, "wb") as f:
            f.write(plist_bytes)
        proc = subprocess.run(
            [
                "openssl", "smime", "-sign", "-binary",
                "-in", src, "-out", dst, "-outform", "DER", "-nodetach",
                "-signer", CERT_FILE, "-inkey", KEY_FILE,
            ],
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

    def log_message(self, fmt, *args):  # keep stdout logs terse
        line = "%s - %s" % (self.address_string(), fmt % args)
        print(line, flush=True)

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

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/config/healthz", "/healthz"):
            return self._send(200, b"ok")
        if path not in ("/config/mobileconfig", "/email.mobileconfig"):
            return self._send(404, b"not found")
        if rate_limited(self.client_address[0]):
            return self._send(429, b"too many requests")
        email = (parse_qs(parsed.query).get("email") or [""])[0].strip().lower()
        if not EMAIL_RE.match(email or ""):
            return self._send(400, b"invalid email")
        try:
            signed = sign_profile(build_profile(email))
        except Exception as exc:  # signing backend failure
            print("sign error for %s: %s" % (email, exc), flush=True)
            return self._send(500, b"signing failed")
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

    do_HEAD = do_GET


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("oneclick-configsvc listening on %d" % PORT, flush=True)
    server.serve_forever()
