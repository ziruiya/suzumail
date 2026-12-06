"""恢复邮箱验证（契约 §D recovery_identities / §E 绑定恢复邮箱）。

口径：令牌 256 位随机、库里只存 SHA-256 摘要、一次性；重发冷却
60 秒，新令牌签发即作废同身份未消费的旧令牌。令牌原文只出现
在 notification_outbox 的待发 payload 里，发送成功后由调度器抹除。

2026-12-06 主人改令（验证后移）：恢复邮箱在购买时只登记、不验证；
付款开通后才签发验证令牌，用户在邮箱界面顶部横幅引导下、或验证
邮件链接完成确认。确认前该恢复邮箱不得用于找回密码。令牌有效
期随之后移为 72 小时（确认动作发生在开通后、由用户择时完成，
30 分钟必然过期；摘要存储/一次性/重发作废旧令牌的体系不变）。

2026-12-06 R5 返工（Dot 终审 M-01，凭据分离）：确认令牌是恢复
邮箱所有权的证明，**只许投递到恢复邮箱本身**。新邮箱内的标记信
（RECOVERY_VERIFY_INBOX）只携带非凭据的标记句柄 marker_id（令牌
行 id），供邮箱横幅查状态与触发重发——句柄不能确认任何身份：
确认只认令牌原文（摘要比对）。初版「同令牌双投」已废止：那会让
只登录新邮箱的人在未证明拥有外部恢复邮箱的情况下完成确认。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from .db import immediate, parse_iso, utc_iso

TOKEN_TTL_SECONDS = 259200  # 72 小时（2026-12-06 验证后移改令）
RESEND_COOLDOWN_SECONDS = 60
PURPOSE_RECOVERY_VERIFY = "RECOVERY_EMAIL_VERIFY"


class CooldownError(RuntimeError):
    pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_customer(conn: sqlite3.Connection, now: datetime) -> str:
    customer_id = uuid.uuid4().hex
    ts = utc_iso(now)
    with immediate(conn):
        conn.execute(
            "INSERT INTO customers (id, created_at, updated_at) VALUES (?, ?, ?)",
            (customer_id, ts, ts),
        )
    return customer_id


def get_or_create_identity(
    conn: sqlite3.Connection, customer_id: str, email: str, now: datetime
) -> dict:
    email = email.strip().lower()
    ts = utc_iso(now)
    with immediate(conn):
        row = conn.execute(
            "SELECT * FROM recovery_identities WHERE customer_id=? AND email=?",
            (customer_id, email),
        ).fetchone()
        if row is not None:
            return dict(row)
        identity_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO recovery_identities (id, customer_id, email, verified_at, "
            "created_at, updated_at) VALUES (?, ?, ?, NULL, ?, ?)",
            (identity_id, customer_id, email, ts, ts),
        )
    row = conn.execute(
        "SELECT * FROM recovery_identities WHERE id=?", (identity_id,)
    ).fetchone()
    return dict(row)


def get_identity(conn: sqlite3.Connection, identity_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM recovery_identities WHERE id=?", (identity_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def is_verified(identity: dict | None) -> bool:
    return bool(identity and identity.get("verified_at"))


def _scrub_payload(payload_json: str) -> str:
    payload = json.loads(payload_json)
    payload.pop("token", None)
    return json.dumps(payload)


def _cancel_outbox_for_tokens(
    conn: sqlite3.Connection, token_ids: list[str]
) -> None:
    """令牌失效联动：其待发邮件取消并抹除原文（M-07 秘密清理闭环）。"""
    for token_id in token_ids:
        rows = conn.execute(
            "SELECT id, payload_json FROM notification_outbox WHERE token_id=? "
            "AND status IN ('PENDING', 'SENDING')",
            (token_id,),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE notification_outbox SET status='CANCELLED', "
                "payload_json=?, claimed_at=NULL, claim_id=NULL WHERE id=?",
                (_scrub_payload(row["payload_json"]), row["id"]),
            )


def start_verification(
    conn: sqlite3.Connection,
    identity_id: str,
    now: datetime,
    *,
    also_deliver_to: str | None = None,
) -> str:
    """签发验证令牌并写 Outbox；返回令牌原文（仅供受控内部接口/测试）。

    冷却内重复签发抛 CooldownError；签发新令牌时删除同身份未消费旧
    令牌，并联动取消其待发邮件、抹除其中的令牌原文（M-07）。
    also_deliver_to 给定时（开通后场景＝新开通的邮箱地址），再排
    一封 RECOVERY_VERIFY_INBOX 标记信到该地址，供邮箱界面顶部
    横幅发现待确认事项。**标记信只带 marker_id（本次令牌行 id，
    非凭据）与邮箱事实，绝不带令牌原文**（R5/M-01 凭据分离）：
    确认令牌只投递恢复邮箱本身。
    """
    ts = utc_iso(now)
    with immediate(conn):
        identity = get_identity(conn, identity_id)
        if identity is None:
            raise ValueError("恢复身份不存在")
        # GPT 全审 M1-38（R2 返工 A01）：冷却**双层并存**，任一
        # 层命中即拒绝——
        #   ① identity 级：本 identity 最近一枚**未消费**令牌在冷
        #      却内 → 拒绝（原有独立保护，R1 曾被邮箱级单条查询
        #      替换：全局最新令牌若属另一 identity 且已消费，会
        #      掩盖本 identity 尚在冷却内的未消费令牌，使其被新
        #      签发提前作废——GPT 终审实证此独立性破坏）；
        #   ② 邮箱级：同一规范化邮箱（跨 identity）最近一枚未消
        #      费令牌在冷却内 → 拒绝（防换会话/换 identity 绕过）。
        # 两层排序均为 created_at DESC, id DESC——id 是 uuid hex，
        # 构成稳定次级键，相同 created_at 下结果确定。
        # 已消费豁免口径（GPT 已 APPROVED）：只看未消费令牌——
        # 令牌已被消费＝邮箱持有者刚证明控制权，新签发是正当新
        # 流程（同邮箱连续购买第二单），不冷却；两层同此口径。
        for scope_sql, scope_params in (
            (
                "t.recovery_identity_id=?",
                (identity_id,),
            ),
            (
                "r.email=?",
                (identity["email"],),
            ),
        ):
            last = conn.execute(
                "SELECT t.created_at FROM verification_tokens t "
                "JOIN recovery_identities r ON r.id = t.recovery_identity_id "
                f"WHERE {scope_sql} AND t.purpose=? "
                "AND t.consumed_at IS NULL "
                "ORDER BY t.created_at DESC, t.id DESC LIMIT 1",
                (*scope_params, PURPOSE_RECOVERY_VERIFY),
            ).fetchone()
            if last is not None:
                age = (now - parse_iso(last["created_at"])).total_seconds()
                if age < RESEND_COOLDOWN_SECONDS:
                    raise CooldownError("验证邮件发送过于频繁，请稍后再试")
        old = conn.execute(
            "SELECT id FROM verification_tokens WHERE recovery_identity_id=? "
            "AND purpose=? AND consumed_at IS NULL",
            (identity_id, PURPOSE_RECOVERY_VERIFY),
        ).fetchall()
        _cancel_outbox_for_tokens(conn, [r["id"] for r in old])
        conn.execute(
            "DELETE FROM verification_tokens WHERE recovery_identity_id=? "
            "AND purpose=? AND consumed_at IS NULL",
            (identity_id, PURPOSE_RECOVERY_VERIFY),
        )
        token = secrets.token_urlsafe(32)
        token_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO verification_tokens (id, recovery_identity_id, purpose, "
            "token_hash, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                token_id,
                identity_id,
                PURPOSE_RECOVERY_VERIFY,
                _token_hash(token),
                utc_iso(now + timedelta(seconds=TOKEN_TTL_SECONDS)),
                ts,
            ),
        )
        conn.execute(
            "INSERT INTO notification_outbox (id, kind, recipient, payload_json, "
            "status, created_at, token_id) VALUES (?, 'RECOVERY_VERIFY', ?, ?, "
            "'PENDING', ?, ?)",
            (
                uuid.uuid4().hex,
                identity["email"],
                json.dumps({"token": token, "email": identity["email"]}),
                ts,
                token_id,
            ),
        )
        if also_deliver_to:
            conn.execute(
                "INSERT INTO notification_outbox (id, kind, recipient, "
                "payload_json, status, created_at, token_id) VALUES "
                "(?, 'RECOVERY_VERIFY_INBOX', ?, ?, 'PENDING', ?, ?)",
                (
                    uuid.uuid4().hex,
                    also_deliver_to,
                    json.dumps(
                        {"marker_id": token_id, "email": identity["email"],
                         "address": also_deliver_to}
                    ),
                    ts,
                    token_id,
                ),
            )
    return token


def latest_marker_id(
    conn: sqlite3.Connection, identity_id: str
) -> str | None:
    """该身份当前有效的最新标记句柄（未消费令牌行 id）。

    GPT 全审 M6-5：横幅重发后需要**权威后继句柄**——服务端在
    重签后直接把新句柄回给横幅，客户端据此接续跟踪，不再靠
    「邮箱里出现任意一个不同句柄」猜测后继（旧句柄可能更旧）。
    签发会先删除同身份未消费旧令牌，故重签后未消费行即后继。"""
    row = conn.execute(
        "SELECT id FROM verification_tokens WHERE "
        "recovery_identity_id=? AND purpose=? AND consumed_at IS NULL "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (identity_id, PURPOSE_RECOVERY_VERIFY),
    ).fetchone()
    return row["id"] if row is not None else None


def identity_for_marker(
    conn: sqlite3.Connection, marker_id: str
) -> dict | None:
    """按标记句柄（令牌行 id）定位恢复身份；不存在返回 None。

    句柄随标记信进入新邮箱，只用于横幅的状态查询与重发定位，
    本身不是凭据：确认只认令牌原文（confirm_verification 的摘要
    比对），句柄无法通过确认端点（R5/M-01）。被新令牌删除的旧
    未消费令牌行不在库中——横幅会改用最新标记信里的句柄。
    """
    row = conn.execute(
        "SELECT recovery_identity_id FROM verification_tokens WHERE "
        "id=? AND purpose=?",
        (marker_id, PURPOSE_RECOVERY_VERIFY),
    ).fetchone()
    if row is None:
        return None
    return get_identity(conn, row["recovery_identity_id"])


def marker_status(
    conn: sqlite3.Connection, marker_id: str, now: datetime
) -> dict:
    """横幅状态查询（按标记句柄）：只回状态与恢复邮箱（供文案）。

    state ∈ pending | confirmed | expired | invalid。句柄不是
    凭据，本查询不回任何可用于确认的信息。
    """
    row = conn.execute(
        "SELECT * FROM verification_tokens WHERE id=? AND purpose=?",
        (marker_id, PURPOSE_RECOVERY_VERIFY),
    ).fetchone()
    if row is None:
        return {"state": "invalid"}
    identity = get_identity(conn, row["recovery_identity_id"])
    if identity is None:
        return {"state": "invalid"}
    email = identity["email"]
    if row["consumed_at"] is not None or is_verified(identity):
        return {"state": "confirmed", "email": email}
    if parse_iso(row["expires_at"]) <= now:
        return {"state": "expired", "email": email}
    return {"state": "pending", "email": email}


def marker_delivery_recipient(
    conn: sqlite3.Connection, marker_id: str
) -> str | None:
    """标记句柄的 outbox 登记：该令牌的 RECOVERY_VERIFY_INBOX
    标记信在 outbox 中登记的**预定投递对象**（recipient，服务端
    签发时写入）。

    表述纪律（R3/A03-R2）：outbox 记录只证明服务端把该邮箱登记
    为预定投递对象，**不证明邮件已成功送达，也不证明调用者已
    登录该账户**——它不是送达证明、更不是账户身份认证；它只是
    服务端自有登记（非邮件内容自述），可用于句柄与预定对象的
    归属一致性核验。

    GPT 全审 M6-4（R2 返工 A03）：横幅发现的标记信，其 From 与
    主题都是邮件内容属性、可被任意来信伪造，不能证明标记真
    实性与目标账户归属。归属判断改由服务端以本登记为准：句柄
    确实由系统签发、且登记的预定投递对象与声称账户一致，才承
    认绑定。无 outbox 登记（令牌从未生成标记信）返回 None。
    """
    row = conn.execute(
        "SELECT recipient FROM notification_outbox WHERE "
        "token_id=? AND kind='RECOVERY_VERIFY_INBOX' "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (marker_id,),
    ).fetchone()
    return row["recipient"] if row is not None else None


def marker_belongs_to_account(
    conn: sqlite3.Connection, marker_id: str, account_email: str
) -> bool:
    """句柄与账户邮箱的服务端归属核验（A03）：outbox 登记存在且
    recipient 与声称账户一致（规范化比较）才为真。"""
    recipient = marker_delivery_recipient(conn, marker_id)
    if recipient is None or not account_email:
        return False
    return recipient.strip().lower() == account_email.strip().lower()


def marker_status_for_account(
    conn: sqlite3.Connection,
    marker_id: str,
    account_email: str | None,
    now: datetime,
) -> dict:
    """横幅状态查询（A03 归属核验版）：调用方声称「在该账户邮
    箱里发现此句柄」时，先核验 outbox 登记的预定投递对象；归
    属不符一律回 invalid（不泄露真实状态）。

    兼容分支纪律（R3/A03-R2）：account_email=None 的旧语义仅供
    内部调用保留，**公开 HTTP 路由不得进入此分支**——路由层已
    强制非空 account_email（缺失/空串在路由层即拒绝）。"""
    if account_email:
        if not marker_belongs_to_account(conn, marker_id, account_email):
            return {"state": "invalid"}
    return marker_status(conn, marker_id, now)


def confirm_verification(
    conn: sqlite3.Connection, token: str, now: datetime
) -> str | None:
    """确认令牌：有效且未消费 → 消费并置身份已验证，返回 identity_id。

    过期/已消费/不存在一律返回 None（对外统一口径，不区分原因）。
    """
    digest = _token_hash(token)
    with immediate(conn):
        row = conn.execute(
            "SELECT * FROM verification_tokens WHERE token_hash=? AND purpose=?",
            (digest, PURPOSE_RECOVERY_VERIFY),
        ).fetchone()
        if row is None or row["consumed_at"] is not None:
            return None
        if parse_iso(row["expires_at"]) <= now:
            return None
        ts = utc_iso(now)
        conn.execute(
            "UPDATE verification_tokens SET consumed_at=? WHERE id=?",
            (ts, row["id"]),
        )
        conn.execute(
            "UPDATE recovery_identities SET verified_at=?, updated_at=? WHERE id=?",
            (ts, ts, row["recovery_identity_id"]),
        )
        # 验证已完成：该身份全部待发验证邮件取消并抹除令牌原文（M-07）
        pending = conn.execute(
            "SELECT id FROM verification_tokens WHERE recovery_identity_id=?",
            (row["recovery_identity_id"],),
        ).fetchall()
        _cancel_outbox_for_tokens(conn, [r["id"] for r in pending])
        return str(row["recovery_identity_id"])


def _token_still_valid(conn: sqlite3.Connection, token_id: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT consumed_at, expires_at FROM verification_tokens WHERE id=?",
        (token_id,),
    ).fetchone()
    if row is None or row["consumed_at"] is not None:
        return False
    return parse_iso(row["expires_at"]) > now


CLAIM_STALE_SECONDS = 600  # SENDING 领取超过此时长视为崩溃遗留，可回收

# 邮件调度器的 kind 白名单（SALES-07 连带冻结）：notification_outbox
# 自 SALES-07 起同时承载 OPS_TELEGRAM 运营通知行，其分发由
# telegram_notify.dispatch_telegram_outbox 独立负责。邮件调度器只许
# 领取下列邮件 kind，绝不误领 OPS_TELEGRAM（领取即会按邮件语义回写
# 状态并抹除 payload，毁掉通知行）。新增邮件 kind 必须同步登记于此。
MAIL_KINDS = (
    "RECOVERY_VERIFY",
    "RECOVERY_VERIFY_INBOX",
    "PROVISIONED_WELCOME",
    "RENEWAL_APPLIED",
    "LIFECYCLE_NOTICE",
    "PASSWORD_CHANGED",
    "PASSWORD_RESET",
    "RENEWAL_ACCESS",
)


def _kind_filter(kinds: tuple[str, ...]) -> tuple[str, tuple]:
    marks = ", ".join("?" for _ in kinds)
    return f"kind IN ({marks})", tuple(kinds)


def _recover_stale_claims(
    conn: sqlite3.Connection, now: datetime, kinds: tuple[str, ...] = MAIL_KINDS
) -> None:
    """Outbox 崩溃恢复与历史行清理（M-07-R1），在每次调度开头执行。

    - SENDING 超过领取期限（或旧库无 claimed_at 的 SENDING）：令牌
      已失效/历史验证邮件无 token_id 不可核验 → CANCELLED＋抹除；
      仍有效 → 退回 PENDING 等待重新领取（至少一次语义）。
    - PENDING 的历史验证邮件（kind=RECOVERY_VERIFY 且 token_id 为
      NULL，0006 之前的行）：无法核验令牌 → CANCELLED＋抹除，绝不
      把不可核验的旧令牌寄出；用户可重新申请验证。
    回收范围同样受 kinds 白名单约束：不触碰其他分发器的在途行。
    """
    kind_sql, kind_params = _kind_filter(kinds)
    stale_before = utc_iso(now - timedelta(seconds=CLAIM_STALE_SECONDS))
    with immediate(conn):
        rows = conn.execute(
            "SELECT * FROM notification_outbox WHERE "
            f"((status='SENDING' AND (claimed_at IS NULL OR claimed_at<=?)) "
            "OR (status='PENDING' AND kind='RECOVERY_VERIFY' AND token_id IS NULL)) "
            f"AND {kind_sql}",
            (stale_before, *kind_params),
        ).fetchall()
        for row in rows:
            unverifiable = row["kind"] == "RECOVERY_VERIFY" and not row["token_id"]
            invalid = row["token_id"] and not _token_still_valid(
                conn, row["token_id"], now
            )
            if unverifiable or invalid:
                conn.execute(
                    "UPDATE notification_outbox SET status='CANCELLED', "
                    "payload_json=?, claimed_at=NULL, claim_id=NULL WHERE id=?",
                    (_scrub_payload(row["payload_json"]), row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE notification_outbox SET status='PENDING', "
                    "claimed_at=NULL, claim_id=NULL WHERE id=?",
                    (row["id"],),
                )


def _real_now() -> datetime:
    return datetime.now(timezone.utc)


def dispatch_outbox(
    conn: sqlite3.Connection,
    sender,
    now: datetime | None = None,
    clock=None,
    kinds: tuple[str, ...] = MAIL_KINDS,
) -> int:
    """发送 PENDING 的 Outbox 邮件（M-07/M-07-R1/R1-R1）。

    领取所有权与崩溃恢复同 M-07-R1：领取写入 (claimed_at, claim_id)，
    结果回写以 claim_id 条件匹配，被取消/回收的行写不回、不复活、
    不重写令牌原文；调度开头回收崩溃遗留的 SENDING。

    逐封实时时钟（M-07-R1-R1）：整批不共用一个起始时刻——每封邮件
    领取时以 tick() 取 claimed_at，调用 sender 前以 tick() 复核令牌
    实际有效性，sent_at 以发送完成时的 tick() 落盘。时钟解析：显式
    clock 优先；显式 now 视为固定时钟注入（仅测试）；皆省略默认
    真实 UTC 时钟。

    kinds（SALES-07）：只领取白名单内的 kind（默认 MAIL_KINDS 全集），
    OPS_TELEGRAM 等其他分发器的行不在领取与回收范围内。
    返回本次成功发送数。
    """
    if clock is not None:
        tick = clock
    elif now is not None:
        tick = lambda: now
    else:
        tick = _real_now
    _recover_stale_claims(conn, tick(), kinds)
    kind_sql, kind_params = _kind_filter(kinds)
    sent = 0
    rows = conn.execute(
        "SELECT id FROM notification_outbox WHERE status='PENDING' "
        f"AND {kind_sql} ORDER BY created_at",
        kind_params,
    ).fetchall()
    for ref in rows:
        claim_id = uuid.uuid4().hex
        with immediate(conn):
            cur = conn.execute(
                "UPDATE notification_outbox SET status='SENDING', claimed_at=?, "
                "claim_id=? WHERE id=? AND status='PENDING'",
                (utc_iso(tick()), claim_id, ref["id"]),
            )
            if cur.rowcount != 1:
                continue  # 已被其他调度器领取
            row = conn.execute(
                "SELECT * FROM notification_outbox WHERE id=?", (ref["id"],)
            ).fetchone()
        row = dict(row)
        if row.get("token_id") and not _token_still_valid(conn, row["token_id"], tick()):
            with immediate(conn):
                conn.execute(
                    "UPDATE notification_outbox SET status='CANCELLED', "
                    "payload_json=?, claimed_at=NULL, claim_id=NULL WHERE id=? "
                    "AND status='SENDING' AND claim_id=?",
                    (_scrub_payload(row["payload_json"]), row["id"], claim_id),
                )
            continue
        # sender 前最后一道领取归属复核（M-07-R1-R1-R1）：领取后本
        # 调度器可能长时间停顿，期间领取被回收并被他人重新领取——
        # 此时即使令牌仍有效，也不得再发起 SMTP 发送（与已发出请求
        # 不可撤销是两回事）。归属失效则直接跳过，不回写任何状态。
        current = conn.execute(
            "SELECT status, claim_id, claimed_at FROM notification_outbox "
            "WHERE id=?",
            (row["id"],),
        ).fetchone()
        if (
            current is None
            or current["status"] != "SENDING"
            or current["claim_id"] != claim_id
            or (
                current["claimed_at"]
                and parse_iso(current["claimed_at"])
                <= tick() - timedelta(seconds=CLAIM_STALE_SECONDS)
            )
        ):
            continue
        payload = json.loads(row["payload_json"])
        try:
            sender(row["recipient"], payload)
        except Exception:
            attempts = int(row["attempts"]) + 1
            terminal = attempts >= 5
            with immediate(conn):
                # 条件回写：领取归属已变（被取消/回收）则落空，不复活
                conn.execute(
                    "UPDATE notification_outbox SET attempts=?, status=?, "
                    "payload_json=?, claimed_at=NULL, claim_id=NULL WHERE id=? "
                    "AND status='SENDING' AND claim_id=?",
                    (
                        attempts,
                        "FAILED" if terminal else "PENDING",
                        _scrub_payload(row["payload_json"])
                        if terminal
                        else row["payload_json"],
                        row["id"],
                        claim_id,
                    ),
                )
            continue
        with immediate(conn):
            cur = conn.execute(
                "UPDATE notification_outbox SET status='SENT', sent_at=?, "
                "payload_json=?, claimed_at=NULL, claim_id=NULL WHERE id=? "
                "AND status='SENDING' AND claim_id=?",
                (
                    utc_iso(tick()),  # 发送完成时的实际时刻（M-07-R1-R1）
                    _scrub_payload(row["payload_json"]),
                    row["id"],
                    claim_id,
                ),
            )
            if cur.rowcount == 1:
                sent += 1
    return sent
