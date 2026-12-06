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
    account_access,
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


# ------------------------------------------------------------------ mail
# Outbox mail assembly (DEPLOY R3 / D-M04-R1).
#
# The signed-off dispatcher (verification.dispatch_outbox) hands its
# sender only (recipient, payload) — it does not pass the outbox
# kind. Kind routing therefore lives here, in the deployment
# assembly layer: the worker dispatches once per kind through the
# dispatcher's `kinds` filter, with a sender closure bound to that
# kind. The mail type is NEVER guessed from payload fields.
#
# Token-bearing kinds build their links exclusively through the
# signed-off unified constructor account_access.build_access_link
# (fragment `#token=` only; a plaintext query-string token link is
# forbidden —
# SALES-05 / M-08). The remaining kinds are token-free notices whose
# body is composed from the payload facts of that kind.

_TOKEN_PAGES = {
    "RECOVERY_VERIFY": "/verify-recovery",
    "PASSWORD_RESET": "/reset-password",
    "RENEWAL_ACCESS": "/renew",
}

_SUBJECTS = {
    "RECOVERY_VERIFY": "SuzuMail 恢复邮箱验证 / Recovery e-mail verification",
    # 邮箱内标记信（2026-12-06 验证后移）：主题即横幅的识别标记，
    # Bulwark 覆盖层横幅脚本按发件人＋本主题在邮箱内定位此信。
    "RECOVERY_VERIFY_INBOX": "SuzuMail 请确认您的恢复邮箱 / Please confirm your recovery e-mail",
    "PASSWORD_RESET": "SuzuMail 密码重置 / Password reset",
    "RENEWAL_ACCESS": "SuzuMail 续租确认 / Renewal confirmation",
    "PROVISIONED_WELCOME": "SuzuMail 开通完成 / Your mailbox is ready",
    "RENEWAL_APPLIED": "SuzuMail 续租完成 / Renewal applied",
    "LIFECYCLE_NOTICE": "SuzuMail 账户通知 / Account notice",
    "PASSWORD_CHANGED": "SuzuMail 密码已变更 / Password changed",
}

# Assembly invariant: every mail kind the dispatcher may hand out has
# exactly one route here. A new kind registered in the signed-off
# MAIL_KINDS without an assembly route fails the worker at import
# time instead of degrading into payload guessing at runtime.
assert set(_SUBJECTS) == set(verification.MAIL_KINDS), (
    "mail assembly routes out of sync with verification.MAIL_KINDS"
)


def _smtp_send(recipient: str, subject: str, body: str) -> None:
    """SMTP submission transport.

    Deployment wiring (DEPLOY S6) provides SALES_SMTP_* and the
    public base URL; without them this raises, so the outbox row
    stays pending/retrying — fail-closed, never silently dropped.
    """
    host = os.environ.get("SALES_SMTP_HOST", "")
    user = os.environ.get("SALES_SMTP_USER", "")
    password = os.environ.get("SALES_SMTP_PASSWORD", "")
    if not host or not user or not password:
        raise RuntimeError("SALES_SMTP_* not configured")
    msg = EmailMessage()
    msg["From"] = os.environ.get("SALES_MAIL_FROM", user)
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(host, int(os.environ.get("SALES_SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls()
        smtp.login(user, password)
        smtp.send_message(msg)


def _notice_lines(payload: dict) -> list[str]:
    """Fact lines for token-free notice kinds, in a fixed order."""
    labels = (
        ("address", "邮箱地址 / Address"),
        ("event", "事件 / Event"),
        ("plan_code", "套餐 / Plan"),
        ("starts_at", "生效 / Starts"),
        ("expires_at", "到期 / Expires"),
        ("grace_until", "宽限至 / Grace until"),
        ("deletion_at", "删除日 / Deletion"),
    )
    return [f"{label}: {payload[key]}" for key, label in labels if payload.get(key)]


def _make_mail_sender(kind: str):
    """Build the sender closure for exactly one outbox kind."""
    subject = _SUBJECTS[kind]
    page = _TOKEN_PAGES.get(kind)

    def sender(recipient: str, payload: dict) -> None:
        if kind == "RECOVERY_VERIFY_INBOX":
            # 标记信（R5/M-01 凭据分离）：只给人看的说明＋非凭据的
            # 标记句柄行。确认链接只发送到恢复邮箱本身，本信不带
            # 任何令牌/链接；横幅脚本从正文提取 #marker= 句柄，
            # 用它查状态与触发重发（句柄不能确认身份）。
            marker_id = payload.get("marker_id")
            if not marker_id:
                raise RuntimeError(
                    "RECOVERY_VERIFY_INBOX payload carries no marker_id"
                )
            body = (
                f"{subject}\n\n"
                "您的 SuzuMail 邮箱已开通。购买时登记的恢复邮箱"
                f"（{payload.get('email', '')}）尚未确认——未确认前"
                "不能用于找回密码。确认链接已单独发送到该恢复邮箱，"
                "请打开那封邮件点击链接完成确认。\n"
                "Your SuzuMail mailbox is ready. The recovery e-mail "
                f"you registered ({payload.get('email', '')}) is not "
                "confirmed yet; it cannot be used for password "
                "recovery until confirmed. The confirmation link was "
                "sent to that recovery e-mail address itself — open "
                "that message and follow its link to confirm.\n\n"
                "邮箱界面顶部的横幅可以查看确认状态与重新发送确认信。\n"
                "The banner at the top of this mailbox shows the "
                "confirmation status and can resend the confirmation "
                "e-mail.\n\n"
                f"SuzuMail ref #marker={marker_id}\n"
            )
        elif page is not None:
            base = os.environ.get("SALES_PUBLIC_BASE_URL", "").rstrip("/")
            if not base:
                raise RuntimeError("SALES_PUBLIC_BASE_URL not configured")
            token = payload.get("token")
            if not token:
                raise RuntimeError(f"{kind} outbox payload carries no token")
            link = account_access.build_access_link(base, page, token)
            body = f"{subject}\n\n{link}\n"
        else:
            lines = [subject, ""] + _notice_lines(payload)
            body = "\n".join(lines) + "\n"
        _smtp_send(recipient, subject, body)

    return sender


def _dispatch_mail(conn) -> int:
    """Dispatch the mail outbox once per kind (kind routing).

    Each kind is claimed separately through the signed-off
    dispatcher's `kinds` filter so the sender bound to that kind —
    and only that kind — composes the message.
    """
    sent = 0
    for kind in verification.MAIL_KINDS:
        sent += verification.dispatch_outbox(
            conn, _make_mail_sender(kind), kinds=(kind,)
        )
    return sent


def _make_revoker():
    """Session revocation step: the app.py default revoker OBJECT.

    GPT 全审 M2-6：此前这里包了一层裸函数再转发——包装函数没有
    list_secondary_keys / supports_key_filter 属性，storefront 的
    撤销义务执行据此判定「执行者不支持快照」，生产重试撤销因此
    绕过凭据快照保护、全量删除二级凭据（可误删密码重置后合法
    新增的凭据），且测试栈用的是另一装配、验收未覆盖此差异。
    修复＝直接把默认 revoker 本体交给 run_pending_revocations，
    与 app.py 的装配逐字一致，快照保护在生产同样生效。"""
    from sales_api.app import _default_session_revoker

    return _default_session_revoker()


def _tick(db_path: Path, client: StalwartClient) -> None:
    now = datetime.now(timezone.utc)
    conn = connect(db_path)
    try:
        _dispatch_mail(conn)
        if os.environ.get("SUZUMAIL_TG_BOT_TOKEN") and os.environ.get(
            "SUZUMAIL_TG_OWNER_CHAT_ID"
        ):
            config = telegram_notify.TelegramConfig.from_env()
            telegram_notify.dispatch_telegram_outbox(
                conn, telegram_notify.make_http_sender(config)
            )
        inventory.sync_inventory(conn, StalwartInventorySource(client, DOMAIN), now)
        provisioning.run_due_jobs(conn, client, WORKER_ID, now, domain=DOMAIN)
        # GPT 全审 M2-5：生产 worker 此前从不调用 run_due_renewals
        # ——已付款的续费 job 无人履约（付费续费永不生效）。调用序
        # 与已签收的测试栈/证据装配一致：开通 job → 续费履约 →
        # 生命周期推进。
        lifecycle.run_due_renewals(conn, client, WORKER_ID, now, domain=DOMAIN)
        lifecycle.run_lifecycle(conn, client, now, domain=DOMAIN)
        storefront.run_pending_revocations(conn, _make_revoker(), now)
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
