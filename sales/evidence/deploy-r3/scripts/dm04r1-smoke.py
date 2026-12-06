"""DEPLOY R3 / D-M04-R1 in-image targeted smoke.

Runs inside suzumail/sales:1.0.0-r3. Seeds an outbox with one row per
representative kind, captures SMTP at the smtplib boundary, runs the
production worker's mail dispatch, and asserts:

- token kinds route by KIND (never by payload fields): a
  PASSWORD_RESET row whose payload also carries a decoy "email" field
  must still produce the /reset-password link;
- every token link is built by the unified constructor: fragment
  `#token=` form, correct page per kind, and no `?token=` anywhere;
- a token-free notice kind (PASSWORD_CHANGED) is sent with no token
  link at all;
- all rows end SENT and the dispatch count matches.
"""

import hashlib
import json
import os
import smtplib
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app/deploy")
sys.path.insert(0, "/app/backend")

os.environ.setdefault("SALES_SMTP_HOST", "smtp.invalid")
os.environ.setdefault("SALES_SMTP_USER", "noreply@nopei.com")
os.environ.setdefault("SALES_SMTP_PASSWORD", "dummy")
os.environ.setdefault("SALES_PUBLIC_BASE_URL", "https://mail.nopei.com")

import worker_main  # noqa: E402
from sales_api.db import connect, migrate, utc_iso  # noqa: E402

CAPTURED = []


class FakeSMTP:
    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        CAPTURED.append(msg)


smtplib.SMTP = FakeSMTP

DB = Path("/tmp/dm04r1-smoke.db")
if DB.exists():
    DB.unlink()
conn = connect(DB)
migrate(conn)

now = datetime.now(timezone.utc)
ts = utc_iso(now)
expires = utc_iso(now + timedelta(seconds=1800))

CASES = [
    # kind, recipient, payload, expected page (None = no token link)
    ("RECOVERY_VERIFY", "verify@example.com",
     {"token": "TOKVERIFY1", "email": "verify@example.com"},
     "/verify-recovery"),
    ("PASSWORD_RESET", "reset@example.com",
     # decoy "email" field: the retired assembly guessed this as the
     # recovery-verification mail; kind routing must not.
     {"token": "TOKRESET22", "address": "ume@nopei.com",
      "email": "decoy@example.com"},
     "/reset-password"),
    ("RENEWAL_ACCESS", "renew@example.com",
     {"token": "TOKRENEW333", "address": "ume@nopei.com"},
     "/renew"),
    ("PASSWORD_CHANGED", "changed@example.com",
     {"address": "ume@nopei.com"}, None),
]

for kind, recipient, payload, _page in CASES:
    token_id = None
    if "token" in payload:
        token_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO verification_tokens (id, recovery_identity_id,"
            " purpose, token_hash, expires_at, consumed_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, NULL, ?)",
            (token_id, "smoke-identity", kind,
             hashlib.sha256(payload["token"].encode()).hexdigest(),
             expires, ts),
        )
    conn.execute(
        "INSERT INTO notification_outbox (id, kind, recipient,"
        " payload_json, status, created_at, token_id)"
        " VALUES (?, ?, ?, ?, 'PENDING', ?, ?)",
        (uuid.uuid4().hex, kind, recipient, json.dumps(payload), ts,
         token_id),
    )
conn.commit()

sent = worker_main._dispatch_mail(conn)
assert sent == len(CASES), f"dispatch count {sent} != {len(CASES)}"
assert len(CAPTURED) == len(CASES), f"captured {len(CAPTURED)}"

by_to = {m["To"]: m for m in CAPTURED}
for kind, recipient, payload, page in CASES:
    msg = by_to[recipient]
    body = msg.get_content()
    assert "?token=" not in body, f"{kind}: query token leaked: {body!r}"
    if page is None:
        assert "token" not in body.lower(), f"{kind}: unexpected token in {body!r}"
        print(f"PASS {kind}: notice sent, no token link")
    else:
        expected = (
            f"https://mail.nopei.com{page}#token={payload['token']}"
        )
        assert expected in body, f"{kind}: expected {expected!r} in {body!r}"
        print(f"PASS {kind}: {expected}")

rows = conn.execute(
    "SELECT kind, status FROM notification_outbox ORDER BY kind"
).fetchall()
assert all(r["status"] == "SENT" for r in rows), [dict(r) for r in rows]
print("PASS all outbox rows SENT; dispatch count =", sent)
print("DM04R1_SMOKE: ALL_PASS")
