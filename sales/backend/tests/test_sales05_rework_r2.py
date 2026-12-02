"""SALES-05 R2 返工测试（GPT R1 裁决 M-01～M-06 关闭断言）。

M-07（SMTP 存量会话）走服务器补丁＋活体证据，不在本文件范围。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from sales_api import account_access as access_mod
from sales_api import capacity
from sales_api import inventory
from sales_api import recovery as recovery_mod
from sales_api import storefront as sf
from sales_api.app import create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all
from sales_api.stalwart_client import StalwartClient

from jmap_emulator import JmapEmulator, make_client
from test_sales04_storefront import (
    KEY,
    PID,
    _EmptySource,
    _admission_provider,
    _conn,
    _outbox_token,
    _pay_and_provision,
    _purchase,
)


def _now() -> datetime:
    return datetime(2026, 12, 3, 7, 0, tzinfo=timezone.utc)


def _argon2_verify(phc: str, password: str) -> bool:
    from argon2 import PasswordHasher

    try:
        return PasswordHasher().verify(phc, password) is True
    except Exception:
        return False


def _make_stack(tmp_path, revoker):
    db_path = tmp_path / "sales.db"
    seed_all(db_path, _now())
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        inventory.sync_inventory(conn, _EmptySource(), _now())
    finally:
        conn.close()
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    stalwart = make_client(emulator)
    config = PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/")
    app = create_app(
        db_path, config, mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        session_revoker=revoker,
        cookie_secure=False,
    )
    return {"client": TestClient(app), "db_path": db_path,
            "emulator": emulator, "stalwart": stalwart}


def _good_revoker(emulator, stalwart):
    def revoker(account, new_password):
        revoked = stalwart.revoke_secondary_credentials(
            account["stalwart_principal_id"]
        )
        creds = emulator.accounts[account["stalwart_principal_id"]]["credentials"]
        login_check = "NOT_RUN"
        if new_password is not None:
            secret = next(
                c["secret"] for c in creds.values()
                if c.get("@type") == "Password"
            )
            login_check = (
                "SUCCESS" if _argon2_verify(secret, new_password)
                else "AUTH_FAILED"
            )
        return {
            "secondary_credentials_revoked": revoked,
            "secondary_deletion_verified": all(
                c.get("@type") not in ("AppPassword", "ApiKey")
                for c in creds.values()
            ),
            "login_check": login_check,
        }

    return revoker


def _provisioned(stack, name="ume"):
    order = _purchase(stack, name=name)
    _pay_and_provision(stack, order["order_no"])
    conn = _conn(stack)
    try:
        return dict(conn.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address=?",
            (name,),
        ).fetchone())
    finally:
        conn.close()


def _request_and_confirm(stack, password="fresh-pass-987"):
    client = stack["client"]
    client.post("/api/v1/sales/password-resets",
                json={"address": "ume@nopei.com"})
    token = _outbox_token(stack, "PASSWORD_RESET")
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": password,
              "password_confirm": password},
    )
    assert resp.status_code == 200, resp.text
    return token


# ------------------------------------------------------------- M-05


def test_classify_user_login_four_states():
    import base64

    def handler(request: httpx.Request) -> httpx.Response:
        raw = base64.b64decode(
            request.headers["Authorization"].split(" ", 1)[1]
        ).decode()
        pw = raw.split(":", 1)[1]
        return {
            "good": httpx.Response(200, json={}),
            "totp": httpx.Response(402, json={}),
            "boom": httpx.Response(503, json={}),
        }.get(pw, httpx.Response(401, json={}))

    client = StalwartClient(
        base_url="http://unit.test", username="a", password="b",
        transport=httpx.MockTransport(handler),
    )
    assert client.classify_user_login("u@x", "good") == "SUCCESS"
    assert client.classify_user_login("u@x", "totp") == "MFA_REQUIRED"
    assert client.classify_user_login("u@x", "nope") == "AUTH_FAILED"
    assert client.classify_user_login("u@x", "boom") == "SERVICE_ERROR"


# ------------------------------------------------------------- M-01


def test_obligation_pending_without_revoker_then_rerun(tmp_path):
    """无 revoker 的确认：责任落 PENDING（不冒报完成）；重跑补齐
    后 DONE——进程崩溃恢复路径成立且不需要明文密码。"""
    stack = _make_stack(tmp_path, None)
    # session_revoker=None 且 password_changer 已注入 → 撤销步默认关
    account = _provisioned(stack)
    _request_and_confirm(stack)
    conn = _conn(stack)
    try:
        rows = access_mod.pending_revocations(conn)
        assert len(rows) == 1
        assert rows[0]["account_id"] == account["id"]
        assert rows[0]["status"] == "PENDING"
        good = _good_revoker(stack["emulator"], stack["stalwart"])
        results = sf.run_pending_revocations(conn, good, _now())
        assert [r["status"] for r in results] == ["DONE"]
        assert access_mod.pending_revocations(conn) == []
        done = conn.execute(
            "SELECT status FROM password_reset_revocations"
        ).fetchone()["status"]
        assert done == "DONE"
    finally:
        conn.close()


def test_revoker_failure_leaves_failed_obligation(tmp_path):
    def bad(account, new_password):
        raise RuntimeError("down")

    stack = _make_stack(tmp_path, bad)
    _provisioned(stack)
    _request_and_confirm(stack)
    conn = _conn(stack)
    try:
        rows = access_mod.pending_revocations(conn)
        assert len(rows) == 1 and rows[0]["status"] == "FAILED"
        detail = json.loads(rows[0]["detail_json"])
        assert detail["error"] == "RuntimeError"
        # 通知已在收敛事务内落盘，不因撤销失败而漏发
        note = conn.execute(
            "SELECT COUNT(*) AS n FROM notification_outbox "
            "WHERE kind='PASSWORD_CHANGED'"
        ).fetchone()["n"]
        assert note == 1
    finally:
        conn.close()


# ---------------------------------------------------- M-02/M-03/M-04


def _open_approved_case(stack, account):
    conn = _conn(stack)
    try:
        case_id = recovery_mod.open_case(
            conn, account_id=account["id"],
            contact_email="kin@example.net",
            evidence_types=["passport"], operator_id="ops-1",
            now=_now(),
        )
        assert recovery_mod.approve_case(
            conn, case_id, verification_result="VERIFIED",
            evidence_ref="ops-file-9", operator_id="ops-1", now=_now(),
        )
        return case_id
    finally:
        conn.close()


def test_execute_case_atomic_and_single_use(tmp_path):
    stack = _make_stack(tmp_path, _good_revoker_placeholder())
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    conn = _conn(stack)
    try:
        token_id = recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now(),
        )
        assert token_id
        # 二次执行：状态已 EXECUTED，原子核验拒绝，无第二次签发
        with pytest.raises(ValueError):
            recovery_mod.execute_case(
                conn, case_id, operator_id="ops-1",
                address="ume@nopei.com", now=_now(),
            )
        tokens = conn.execute(
            "SELECT COUNT(*) AS n FROM account_access_tokens "
            "WHERE account_id=? AND purpose='PASSWORD_RESET'",
            (account["id"],),
        ).fetchone()["n"]
        assert tokens == 1
        case = recovery_mod.get_case(conn, case_id)
        assert case["token_id"] == token_id
        assert case["verification_evidence_ref"] == "ops-file-9"
    finally:
        conn.close()


def _good_revoker_placeholder():
    def revoker(account, new_password):
        return {
            "secondary_credentials_revoked": 0,
            "secondary_deletion_verified": True,
            "login_check": "NOT_RUN" if new_password is None else "SUCCESS",
        }

    return revoker


def test_execute_case_epoch_change_blocks(tmp_path):
    stack = _make_stack(tmp_path, _good_revoker_placeholder())
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE mail_accounts SET ownership_epoch = ownership_epoch + 1 "
            "WHERE id=?", (account["id"],),
        )
        conn.commit()
        with pytest.raises(ValueError):
            recovery_mod.execute_case(
                conn, case_id, operator_id="ops-1",
                address="ume@nopei.com", now=_now(),
            )
        # 身份未被改动：恢复身份仍是原已验证身份
        bound = conn.execute(
            "SELECT recovery_identity_id FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["recovery_identity_id"]
        assert bound == account["recovery_identity_id"]
    finally:
        conn.close()


def test_open_case_rejects_local_domain(tmp_path):
    stack = _make_stack(tmp_path, _good_revoker_placeholder())
    account = _provisioned(stack)
    conn = _conn(stack)
    try:
        with pytest.raises(ValueError):
            recovery_mod.open_case(
                conn, account_id=account["id"],
                contact_email="shadow@nopei.com",
                evidence_types=["passport"], operator_id="ops-1",
                now=_now(),
            )
    finally:
        conn.close()


def test_normal_reset_does_not_close_case(tmp_path):
    """普通找回令牌确认不得误关人工案件（M-04 精确绑定）。"""
    stack = _make_stack(tmp_path, _good_revoker_placeholder())
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    conn = _conn(stack)
    try:
        recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now(),
        )
    finally:
        conn.close()
    # 函数级直接签发一枚普通找回令牌并确认（绕开 HTTP 统一受理
    # 的重发冷却——那会让普通申请复用案件令牌，污染本断言）
    conn = _conn(stack)
    try:
        account_now = dict(conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?", (account["id"],)
        ).fetchone())
        normal_plain = access_mod.issue_token(
            conn,
            account_id=account_now["id"],
            recovery_identity_id=account_now["recovery_identity_id"],
            ownership_epoch=int(account_now["ownership_epoch"]),
            purpose=access_mod.PURPOSE_PASSWORD_RESET,
            recipient_email="kin@example.net",
            address="ume@nopei.com",
            now=_now(),
        )
        sf.confirm_password_reset(
            conn, normal_plain, "normal-pass-123", "normal-pass-123",
            stack["stalwart"].set_password_hash, _now(),
            revoker=_good_revoker_placeholder(),
        )
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "EXECUTED"
    finally:
        conn.close()


def test_case_awaiting_revocation_then_settled(tmp_path):
    """案件令牌确认时撤销失败 → AWAITING_REVOCATION；重跑补齐
    撤销后 → COMPLETED（M-04）。"""
    state = {"fail": True}

    def flaky(account, new_password):
        if state["fail"]:
            raise RuntimeError("stalwart down")
        return {
            "secondary_credentials_revoked": 0,
            "secondary_deletion_verified": True,
            "login_check": "NOT_RUN" if new_password is None else "SUCCESS",
        }

    stack = _make_stack(tmp_path, flaky)
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    conn = _conn(stack)
    try:
        recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now(),
        )
    finally:
        conn.close()
    token = _outbox_token(stack, "PASSWORD_RESET")
    resp = stack["client"].post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "case-pass-123",
              "password_confirm": "case-pass-123"},
    )
    assert resp.status_code == 200, resp.text
    conn = _conn(stack)
    try:
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "AWAITING_REVOCATION"
        state["fail"] = False
        results = sf.run_pending_revocations(conn, flaky, _now())
        assert [r["status"] for r in results] == ["DONE"]
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "COMPLETED"
    finally:
        conn.close()


# ------------------------------------------------------------- M-06


def test_termination_registration_binds_expected_executor(tmp_path):
    stack = _make_stack(tmp_path, _good_revoker_placeholder())
    account = _provisioned(stack)
    conn = _conn(stack)
    try:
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
        row = access_mod.find_token(
            conn, plaintext, access_mod.PURPOSE_PASSWORD_RESET
        )
        assert access_mod.claim_for_execution(
            conn, row["id"], _now(), advance_generation=True
        )
        # 预期执行者不符：拒绝登记且不产生任何记录
        with pytest.raises(ValueError):
            access_mod.record_executor_termination(
                conn, account["id"], kind="TERMINATED",
                detail="killed A", recorded_by="ops",
                expected_executor="someone-else", now=_now(),
            )
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM executor_termination_records"
        ).fetchone()["n"]
        assert count == 0
    finally:
        conn.close()
