"""SALES-04 R3 残余项回归测试（M-01-R1/M-02-R1/M-03-R1/M-05-R1/
M-06-R1/M-07-R1 关闭条件）。夹具复用 test_sales04_storefront。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import account_access as access_mod
from sales_api import orders as orders_mod
from sales_api import storefront as sf
from sales_api.db import connect, utc_iso

from test_sales04_storefront import (  # noqa: F401  (stack 为 fixture)
    _conn,
    _outbox_token,
    _pay_and_provision,
    _purchase,
    stack,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- M-01-R1


def test_m01r1_unverified_customer_id_is_not_authorization(stack):
    order = _purchase(stack)
    conn = _conn(stack)
    try:
        row = orders_mod.get_order(conn, order["order_no"])
        session = {
            "_id": "someone-else",
            "customer_id": row["customer_id"],  # 只有登记、未验证
        }
        with pytest.raises(sf.StorefrontError) as exc:
            sf.order_view(conn, order["order_no"], _now(), session=session)
        assert exc.value.code == sf.ERR_NOT_FOUND
        session["customer_verified"] = True
        view = sf.order_view(conn, order["order_no"], _now(), session=session)
        assert view["order_no"] == order["order_no"]
    finally:
        conn.close()


def test_m01r1_renewal_grant_expiry_enforced(stack):
    order = _purchase(stack, name="momo")
    _pay_and_provision(stack, order["order_no"])
    conn = _conn(stack)
    try:
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address='momo'"
        ).fetchone()
        renewal = orders_mod.create_order(
            conn, customer_id=account["customer_id"],
            normalized_address="momo", plan_code="P", plan_version=1,
            duration_months=1, amount_minor=100, currency="CNY",
            quota_bytes=1000, idempotency_key="r1-renewal", now=_now(),
            order_type="RENEWAL", checkout_session_id="other-session",
        )
        conn.execute(
            "UPDATE orders SET account_id=? WHERE order_no=?",
            (account["id"], renewal),
        )
        conn.commit()
        session = {
            "_id": "third-session",
            "renewal_account_id": account["id"],
            "renewal_grant_expires_at": utc_iso(_now() - timedelta(minutes=1)),
        }
        with pytest.raises(sf.StorefrontError):
            sf.order_view(conn, renewal, _now(), session=session)
        session["renewal_grant_expires_at"] = utc_iso(
            _now() + timedelta(minutes=10)
        )
        view = sf.order_view(conn, renewal, _now(), session=session)
        assert view["order_no"] == renewal
    finally:
        conn.close()


def test_m01r1_renewal_idempotency_cross_account_rejected(stack):
    first = _purchase(stack, name="momo")
    _pay_and_provision(stack, first["order_no"])
    second = _purchase(stack, name="ume")
    _pay_and_provision(stack, second["order_no"])
    client = stack["client"]
    # 账户 momo 建续租单（key=shared-r1）
    client.post("/api/v1/sales/renewal-access", json={"address": "momo@nopei.com"})
    token = _outbox_token(stack, "RENEWAL_ACCESS")
    assert client.post(
        "/api/v1/sales/renewal-access/bind", json={"token": token}
    ).status_code == 200
    resp = client.post(
        "/api/v1/sales/renewal-orders",
        json={"term_code": "month", "idempotency_key": "shared-r1"},
    )
    assert resp.status_code == 200, resp.text
    momo_order = resp.json()["order_no"]
    # 账户 ume 用同一 key 建单：拒绝且不得改动 momo 订单的 account_id
    other = TestClient(stack["app"])
    other.post("/api/v1/sales/renewal-access", json={"address": "ume@nopei.com"})
    token2 = _outbox_token(stack, "RENEWAL_ACCESS")
    assert other.post(
        "/api/v1/sales/renewal-access/bind", json={"token": token2}
    ).status_code == 200
    resp = other.post(
        "/api/v1/sales/renewal-orders",
        json={"term_code": "month", "idempotency_key": "shared-r1"},
    )
    assert resp.status_code == 409
    conn = _conn(stack)
    try:
        row = orders_mod.get_order(conn, momo_order)
        account = conn.execute(
            "SELECT id FROM mail_accounts WHERE normalized_address='momo'"
        ).fetchone()
        assert row["account_id"] == account["id"]
    finally:
        conn.close()


# ---------------------------------------------------------------- M-02-R1


def test_m02r1_credential_generation_invalidates_tokens(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/renewal-access", json={"address": "ume@nopei.com"})
    renewal_token = _outbox_token(stack, "RENEWAL_ACCESS")
    # 先完成一次改密（凭据代次递增）
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    reset_token = _outbox_token(stack, "PASSWORD_RESET")
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": reset_token, "password": "brand-new-pass-77",
              "password_confirm": "brand-new-pass-77"},
    )
    assert resp.status_code == 200, resp.text
    # 改密前签发的续租令牌因代次变化失效
    resp = client.post(
        "/api/v1/sales/renewal-access/bind", json={"token": renewal_token}
    )
    assert resp.status_code == 409


def test_m02r1_changer_failure_audited_as_unknown(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        def boom(pid, phc):
            raise RuntimeError("remote unreachable")

        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token, "brand-new-pass-77", "brand-new-pass-77",
                boom, _now(),
            )
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PASSWORD_RESET_EXECUTION_UNKNOWN'"
        ).fetchone()
        assert row["n"] == 1
        # 令牌已消费：不得以同令牌重试（结果未知不重演）
        state = sf.reset_token_view(conn, token, _now())
        assert state["state"] == "used"
    finally:
        conn.close()


# ---------------------------------------------------------------- M-03-R1


def test_m03r1_payment_gate_checks_real_rows(stack):
    order = _purchase(stack, name="sakura")
    conn = _conn(stack)
    try:
        session_row = conn.execute(
            "SELECT id FROM web_sessions ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        session = sf.get_session(conn, session_row["id"], _now())
        # 预留被释放 → 付款门拒绝
        conn.execute(
            "UPDATE capacity_reservations SET status='RELEASED' "
            "WHERE order_id=?", (order["order_no"],),
        )
        conn.commit()
        with pytest.raises(sf.StorefrontError) as exc:
            sf.start_payment_attempt(
                conn, session, order["order_no"], "alipay",
                "127.0.0.1", None, _now(),
            )
        assert exc.value.code == sf.ERR_STATE
        # 恢复预留、销毁凭据预置 → 同样拒绝
        conn.execute(
            "UPDATE capacity_reservations SET status='RESERVED' "
            "WHERE order_id=?", (order["order_no"],),
        )
        conn.execute(
            "UPDATE credential_presets SET state='DESTROYED' "
            "WHERE order_id=?", (order["order_no"],),
        )
        conn.commit()
        with pytest.raises(sf.StorefrontError):
            sf.start_payment_attempt(
                conn, session, order["order_no"], "alipay",
                "127.0.0.1", None, _now(),
            )
    finally:
        conn.close()


# ---------------------------------------------------------------- M-05-R1


def test_m05r1_stale_projection_blocks_own_preclaim_override(stack):
    client = stack["client"]
    resp = client.post("/api/v1/sales/preclaims", json={"name": "520"})
    assert resp.status_code == 200, resp.text
    r = client.get("/api/v1/sales/availability", params={"name": "520"})
    assert r.json()["status"] == "available"  # 新鲜时本人放行
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE inventory_sync_state SET last_attempt_ok=0 WHERE id=1"
        )
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/v1/sales/availability", params={"name": "520"})
    assert r.json()["status"] != "available"  # 投影过期：预锁不覆盖硬门


# ---------------------------------------------------------------- M-06-R1


def test_m06r1_email_limit_never_changes_public_outcome(stack):
    # 五个账户共用同一恢复邮箱（同一 identity），逐个开通
    names = ["aaa1", "bbb2", "ccc3", "ddd4", "eee5"]
    client = stack["client"]
    for name in names:
        order = _purchase(stack, name=name)
        _pay_and_provision(stack, order["order_no"])
    # 每个地址各请求一次找回：恢复邮箱桶 5/时 达到上限
    for name in names:
        resp = client.post(
            "/api/v1/sales/password-resets",
            json={"address": f"{name}@nopei.com"},
        )
        assert resp.status_code == 200, resp.text
    conn = _conn(stack)
    try:
        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_outbox "
            "WHERE kind='PASSWORD_RESET'"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert sent == 5
    # 第六个共用同一恢复邮箱的账户：对外仍统一受理（200），但内部不再发
    sixth = _purchase(stack, name="fff6")
    _pay_and_provision(stack, sixth["order_no"])
    resp = client.post(
        "/api/v1/sales/password-resets", json={"address": "fff6@nopei.com"}
    )
    assert resp.status_code == 200 and resp.json()["accepted"] is True
    conn = _conn(stack)
    try:
        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_outbox "
            "WHERE kind='PASSWORD_RESET'"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert sent == 5  # 邮箱额度只影响内部发送，不改变公开受理


# ---------------------------------------------------------------- M-07-R1


def test_m07r1_any_unresolved_attempt_means_confirming(stack):
    order = _purchase(stack, name="sakura")
    conn = _conn(stack)
    try:
        conn.execute(
            "INSERT INTO payment_attempts (id, order_no, out_trade_no, "
            "payment_type, amount_minor, currency, attempt_status, "
            "created_at, updated_at) VALUES (?, ?, ?, 'alipay', 990, "
            "'CNY', 'SUBMITTING', ?, ?)",
            (
                uuid.uuid4().hex, order["order_no"],
                "SMTEST" + uuid.uuid4().hex[:16],
                utc_iso(_now()), utc_iso(_now()),
            ),
        )
        conn.commit()
        session_row = conn.execute(
            "SELECT id FROM web_sessions ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        session = sf.get_session(conn, session_row["id"], _now())
        view = sf.order_view(conn, order["order_no"], _now(), session=session)
        assert view["state"] == "confirming"
    finally:
        conn.close()


# ------------------------------------------------------- R4 封顶残余


def test_m02r1r1_claim_advances_generation_atomically(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/renewal-access", json={"address": "ume@nopei.com"})
    renewal_token = _outbox_token(stack, "RENEWAL_ACCESS")
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    reset_token = _outbox_token(stack, "PASSWORD_RESET")
    # 领取改密执行权的瞬间，旧续租令牌即失效（不等待远端改密完成）
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": reset_token, "password": "brand-new-pass-88",
              "password_confirm": "brand-new-pass-88"},
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        "/api/v1/sales/renewal-access/bind", json={"token": renewal_token}
    )
    assert resp.status_code == 409
    conn = _conn(stack)
    try:
        gen = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE normalized_address='ume'"
        ).fetchone()["credential_generation"]
        assert gen >= 2  # 领取推进 + 完成再推进
    finally:
        conn.close()


def test_m03r1r1_reservation_binding_verified(stack):
    order = _purchase(stack, name="sakura")
    other = _purchase(stack, name="momo")
    conn = _conn(stack)
    try:
        session_row = conn.execute(
            "SELECT id FROM web_sessions ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        session = sf.get_session(conn, session_row["id"], _now())
        # 把本单的预留引用换成另一订单的有效预留：不得满足付款硬门
        other_res = conn.execute(
            "SELECT id FROM capacity_reservations WHERE order_id=?",
            (other["order_no"],),
        ).fetchone()
        conn.execute(
            "UPDATE orders SET capacity_reservation_id=? WHERE order_no=?",
            (other_res["id"], order["order_no"]),
        )
        conn.commit()
        with pytest.raises(sf.StorefrontError) as exc:
            sf.start_payment_attempt(
                conn, session, order["order_no"], "alipay",
                "127.0.0.1", None, _now(),
            )
        assert exc.value.code == sf.ERR_STATE
    finally:
        conn.close()


def test_m05r1r1_preclaim_does_not_override_reserved_or_projection(stack):
    client = stack["client"]
    resp = client.post("/api/v1/sales/preclaims", json={"name": "sakura"})
    assert resp.status_code == 200, resp.text
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "available"
    conn = _conn(stack)
    try:
        # 预锁后该地址被登记为保留名：本人预锁不得覆盖
        conn.execute(
            "INSERT OR REPLACE INTO premium_inventory (normalized_address, "
            "inventory_policy, minimum_term_months, display_enabled, "
            "updated_at) VALUES ('sakura', 'RESERVED', 1, 0, ?)",
            (utc_iso(_now()),),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.get("/api/v1/sales/availability", params={"name": "sakura"})
    assert r.json()["status"] == "occupied"


# ------------------------------------------------------- R5 封顶残余


def _issue_reset_token_direct(stack, conn):
    """函数级签发一枚新的找回令牌（携带账户当前代次），返回明文。"""
    account = conn.execute(
        "SELECT * FROM mail_accounts WHERE normalized_address='ume'"
    ).fetchone()
    plaintext = access_mod.issue_token(
        conn,
        account_id=account["id"],
        recovery_identity_id=account["recovery_identity_id"],
        ownership_epoch=int(account["ownership_epoch"]),
        purpose=access_mod.PURPOSE_PASSWORD_RESET,
        recipient_email="buyer@example.com",
        address="ume@nopei.com",
        now=_now(),
    )
    conn.commit()
    return plaintext


def test_m02r5_executing_blocks_second_executor(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token_a = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        row_a = access_mod.find_token(
            conn, token_a, access_mod.PURPOSE_PASSWORD_RESET
        )
        # A 领取执行权（模拟 A 的 changer 正在阻塞）：进入 EXECUTING
        assert access_mod.claim_for_execution(
            conn, row_a["id"], _now(), advance_generation=True
        )
        state = conn.execute(
            "SELECT password_reset_state FROM mail_accounts "
            "WHERE normalized_address='ume'"
        ).fetchone()["password_reset_state"]
        assert state == "EXECUTING"
        # B 取得新签发、代次匹配的令牌：仍不得取得执行权
        token_b = _issue_reset_token_direct(stack, conn)
        calls = []

        def recording_changer(pid, phc):
            calls.append(pid)

        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token_b, "another-pass-123", "another-pass-123",
                recording_changer, _now(),
            )
        assert calls == []  # B 的 changer 从未被调用
        # 受控人工解除（M1-41 裁决口径）：解除在同一事务内递增
        # 凭据代次——B 是执行窗内签发的令牌，解除后必须失效；
        # 重新签发的令牌 C 携带新代次，可以正常执行
        account = conn.execute(
            "SELECT id FROM mail_accounts WHERE normalized_address='ume'"
        ).fetchone()
        executor = conn.execute(
            "SELECT password_reset_executor FROM mail_accounts "
            "WHERE normalized_address='ume'"
        ).fetchone()["password_reset_executor"]
        gen_before_release = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        record_id = access_mod.record_executor_termination(
            conn, account["id"], kind="TERMINATED",
            detail="A aborted before remote call, verified by log",
            recorded_by="ops-admin", expected_executor=executor,
            now=_now(),
        )
        assert access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops-admin",
            evidence=record_id,
            expected_executor=executor,
            now=_now(),
        )
        gen_after_release = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        assert gen_after_release == gen_before_release + 1
        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token_b, "another-pass-123", "another-pass-123",
                recording_changer, _now(),
            )
        assert calls == []  # B 的 changer 仍从未被调用
        token_c = _issue_reset_token_direct(stack, conn)
        result = sf.confirm_password_reset(
            conn, token_c, "another-pass-123", "another-pass-123",
            recording_changer, _now(),
        )
        assert result["address"] == "ume@nopei.com"
        assert len(calls) == 1
    finally:
        conn.close()


def test_m02r5_unknown_state_persists_until_manual_release(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token_a = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        def boom(pid, phc):
            raise RuntimeError("connection lost after request sent")

        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token_a, "brand-new-pass-99", "brand-new-pass-99",
                boom, _now(),
            )
        state = conn.execute(
            "SELECT password_reset_state FROM mail_accounts "
            "WHERE normalized_address='ume'"
        ).fetchone()["password_reset_state"]
        assert state == "UNKNOWN"
        # UNKNOWN 期间新令牌不得绕过保护
        token_b = _issue_reset_token_direct(stack, conn)
        calls = []
        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token_b, "another-pass-123", "another-pass-123",
                lambda pid, phc: calls.append(pid), _now(),
            )
        assert calls == []
        # 人工解除留审计证据
        account = conn.execute(
            "SELECT id FROM mail_accounts WHERE normalized_address='ume'"
        ).fetchone()
        executor = conn.execute(
            "SELECT password_reset_executor FROM mail_accounts "
            "WHERE normalized_address='ume'"
        ).fetchone()["password_reset_executor"]
        gen_before_release = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        record_id = access_mod.record_executor_termination(
            conn, account["id"], kind="ISOLATED",
            detail="remote state verified manually via admin API",
            recorded_by="ops-admin", expected_executor=executor,
            now=_now(),
        )
        assert access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops-admin",
            evidence=record_id,
            expected_executor=executor,
            now=_now(),
        )
        audit = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PASSWORD_RESET_LOCK_RELEASED'"
        ).fetchone()
        assert audit["n"] == 1
        # M1-41（UNKNOWN 路径同口径）：解除同步递增代次，窗内
        # 签发的 B 令牌解除后失效；重新签发的 C 令牌可正常执行
        gen_after_release = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        assert gen_after_release == gen_before_release + 1
        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, token_b, "another-pass-123", "another-pass-123",
                lambda pid, phc: calls.append(pid), _now(),
            )
        assert calls == []
        token_c = _issue_reset_token_direct(stack, conn)
        result = sf.confirm_password_reset(
            conn, token_c, "another-pass-123", "another-pass-123",
            lambda pid, phc: calls.append(pid), _now(),
        )
        assert result["address"] == "ume@nopei.com"
        assert len(calls) == 1
    finally:
        conn.close()


# ------------------------------------------------------- R6 关闭断言


def test_m02r6_release_evidence_and_executor_gates(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token_a = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        row_a = access_mod.find_token(
            conn, token_a, access_mod.PURPOSE_PASSWORD_RESET
        )
        assert access_mod.claim_for_execution(
            conn, row_a["id"], _now(), advance_generation=True
        )
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address='ume'"
        ).fetchone()
        gen_before = int(account["credential_generation"])
        # 空白操作者 / 空白证明：拒绝且保护保持
        for actor, evidence in (("", "proof"), ("  ", "proof"),
                                ("ops", ""), ("ops", "   ")):
            assert not access_mod.release_password_reset_lock(
                conn, account["id"], actor=actor, evidence=evidence,
                expected_executor=row_a["id"], now=_now(),
            )
        # 预期执行者不一致：拒绝且保护保持
        assert not access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops", evidence="proof",
            expected_executor="some-other-token", now=_now(),
        )
        state = conn.execute(
            "SELECT password_reset_state FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["password_reset_state"]
        assert state == "EXECUTING"
        # M1-41：无效解除不得改变凭据代次（代次只在成功解除的
        # 同一事务内递增）
        gen_after_failures = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        assert gen_after_failures == gen_before
        released = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PASSWORD_RESET_LOCK_RELEASED'"
        ).fetchone()["n"]
        assert released == 0
    finally:
        conn.close()


def test_m02r6_window_token_invalidated_atomically_with_unlock(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token_a = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    issued = {}

    def changer_issuing_window_token(pid, phc):
        # A 的远端改密执行期间，B 取得新签发令牌（携带当时当前代次）
        other = _conn(stack)
        try:
            issued["token"] = _issue_reset_token_direct(stack, other)
        finally:
            other.close()

    try:
        result = sf.confirm_password_reset(
            conn, token_a, "brand-new-pass-11", "brand-new-pass-11",
            changer_issuing_window_token, _now(),
        )
        assert result["address"] == "ume@nopei.com"
        # A 已解除保护（IDLE），但执行期间签发的 B 令牌已同步失效
        calls = []
        with pytest.raises(sf.StorefrontError):
            sf.confirm_password_reset(
                conn, issued["token"], "another-pass-123",
                "another-pass-123",
                lambda pid, phc: calls.append(pid), _now(),
            )
        assert calls == []
    finally:
        conn.close()


def test_m02r6_late_finalize_does_not_touch_new_executor(stack):
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    client = stack["client"]
    client.post("/api/v1/sales/password-resets", json={"address": "ume@nopei.com"})
    token_a = _outbox_token(stack, "PASSWORD_RESET")
    conn = _conn(stack)
    try:
        row_a = access_mod.find_token(
            conn, token_a, access_mod.PURPOSE_PASSWORD_RESET
        )
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address='ume'"
        ).fetchone()
        assert access_mod.claim_for_execution(
            conn, row_a["id"], _now(), advance_generation=True
        )
        # 人工解除 A 的锁，B 领取成为新执行者
        record_id = access_mod.record_executor_termination(
            conn, account["id"], kind="TERMINATED",
            detail="A wedged, killed",
            recorded_by="ops", expected_executor=row_a["id"], now=_now(),
        )
        assert access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops", evidence=record_id,
            expected_executor=row_a["id"], now=_now(),
        )
        token_b = _issue_reset_token_direct(stack, conn)
        row_b = access_mod.find_token(
            conn, token_b, access_mod.PURPOSE_PASSWORD_RESET
        )
        assert access_mod.claim_for_execution(
            conn, row_b["id"], _now(), advance_generation=True
        )
        gen_before = conn.execute(
            "SELECT credential_generation FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["credential_generation"]
        # A 的迟到收敛：不得修改 B 的状态与代次
        assert not access_mod.finalize_password_reset_success(
            conn, account["id"], row_a["id"], _now()
        )
        after = conn.execute(
            "SELECT credential_generation, password_reset_state, "
            "password_reset_executor FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()
        assert after["credential_generation"] == gen_before
        assert after["password_reset_state"] == "EXECUTING"
        assert after["password_reset_executor"] == row_b["id"]
    finally:
        conn.close()
