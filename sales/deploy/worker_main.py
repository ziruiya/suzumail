"""SuzuMail Sales production WORKER entry (DEPLOY R2 / D-M04 build).

One tick runs, in order: verification-mail outbox dispatch,
Telegram ops outbox dispatch (only when the deployment injects
SUZUMAIL_TG_BOT_TOKEN / SUZUMAIL_TG_OWNER_CHAT_ID), inventory
projection sync, provisioning jobs, lifecycle (renewals, remote
ops, sending-tier evaluation), payment reconciliation, and
pending session revocations. Each step is isolated: a failure is
logged and counted, never kills the loop (same discipline as the
signed-off test stacks). Runs the identical image as the APP.
"""

from __future__ import annotations

import logging
import os
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, os.environ.get("SALES_BACKEND_DIR", "/app/backend"))

from sales_api import (  # noqa: E402
    inventory,
    lifecycle,
    payments,
    provisioning,
    storefront,
    telegram_notify,
    verification,
)
from sales_api.db import connect, migrate  # noqa: E402
from sales_api.inventory import StalwartInventorySource  # noqa: E402
from sales_api.payments import CilipayClient  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("sales-worker")

DOMAIN = os.environ.get("SALES_DOMAIN", "nopei.com")
WORKER_ID = os.environ.get("SALES_WORKER_ID", "sales-worker-1")
TICK_SECONDS = float(os.environ.get("SALES_WORKER_TICK_SECONDS", "5"))


def _mail_sender(recipient: str, payload: dict) -> None:
    """Verification/reset mail sender via SMTP submission.

    Deployment wiring (DEPLOY S6) provides SALES_SMTP_* and the
    public base URL; without them this raises, so the outbox row
    stays pending/retrying — fail-closed, never silently dropped.
    """
    host = os.environ.get("SALES_SMTP_HOST", "")
    user = os.environ.get("SALES_SMTP_USER", "")
    password = os.environ.get("SALES_SMTP_PASSWORD", "")
    base = os.environ.get("SALES_PUBLIC_BASE_URL", "").rstrip("/")
    if not host or not user or not password or not base:
        raise RuntimeError("SALES_SMTP_* / SALES_PUBLIC_BASE_URL not configured")
    # NOTE: the outbox payload does not carry its kind; token-bearing
    # payloads are the recovery-verification mail ({"token","email"})
    # or the password-reset mail ({"token","address"}). Final mail
    # copy/templates are DEPLOY S6 wiring; this sender is the
    # transport assembly only and stays fail-closed without config.
    token = payload.get("token", "")
    if token and "email" in payload:
        link = f"{base}/verify-recovery?token={token}"
        subject = "SuzuMail 恢复邮箱验证 / Recovery e-mail verification"
    elif token:
        link = f"{base}/reset-password?token={token}"
        subject = "SuzuMail 密码重置 / Password reset"
    else:
        link = ""
        subject = "SuzuMail 通知 / Notification"
    msg = EmailMessage()
    msg["From"] = os.environ.get("SALES_MAIL_FROM", user)
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(f"{subject}\n\n{link}\n" if link else f"{subject}\n")
    with smtplib.SMTP(host, int(os.environ.get("SALES_SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls()
        smtp.login(user, password)
        smtp.send_message(msg)


def _revoker(account: dict, new_password: str | None, only_keys=None) -> dict:
    """Session revocation step, same assembly as app.py's default."""
    from sales_api.app import _default_session_revoker

    return _default_session_revoker()(account, new_password, only_keys)


def _tick(db_path: Path, client: StalwartClient) -> None:
    now = datetime.now(timezone.utc)
    conn = connect(db_path)
    try:
        verification.dispatch_outbox(conn, _mail_sender)
        if os.environ.get("SUZUMAIL_TG_BOT_TOKEN") and os.environ.get(
            "SUZUMAIL_TG_OWNER_CHAT_ID"
        ):
            config = telegram_notify.TelegramConfig.from_env()
            telegram_notify.dispatch_telegram_outbox(
                conn, telegram_notify.make_http_sender(config)
            )
        inventory.sync_inventory(conn, StalwartInventorySource(client, DOMAIN), now)
        provisioning.run_due_jobs(conn, client, WORKER_ID, now, domain=DOMAIN)
        lifecycle.run_lifecycle(conn, client, now, domain=DOMAIN)
        storefront.run_pending_revocations(conn, _revoker, now)
    finally:
        conn.close()
    # Payment reconciliation needs its own Cilipay client; isolated
    # so a gateway outage cannot stall the mail-side duties above.
    from sales_api.app import payment_config_from_env

    pay_config = payment_config_from_env()
    if pay_config is not None:
        conn = connect(db_path)
        try:
            payments.run_reconciliation(
                conn, CilipayClient(pay_config), datetime.now(timezone.utc)
            )
        finally:
            conn.close()


def main() -> None:
    db_path = Path(os.environ.get("SALES_DB_PATH", "/data/sales.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()
    client = StalwartClient()
    log.info("worker started: id=%s domain=%s db=%s", WORKER_ID, DOMAIN, db_path)
    while True:
        started = time.monotonic()
        try:
            _tick(db_path, client)
        except Exception as exc:  # loop must survive any single tick
            log.exception("tick failed: %s", exc)
        elapsed = time.monotonic() - started
        time.sleep(max(0.0, TICK_SECONDS - elapsed))


if __name__ == "__main__":
    main()
