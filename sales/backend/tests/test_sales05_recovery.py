"""SALES-05 测试：改密指针 patch 保全、改密后会话撤销步、人工解除
证据收紧（终止/隔离记录）、无恢复邮箱人工核验案件、访问链接
片段式与访问日志脱敏。

真实 Stalwart 上的会话撤销原生/补强矩阵由 p0 活体证据背书
（research/sales-05-live-evidence-20261203.md）；本文件验证销售
侧代码路径：指针 patch 只换主密码 secret、二级凭据删除、撤销
审计与安全通知、案件全链回填。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from sales_api import account_access as access_mod
from sales_api import capacity
from sales_api import credentials as credentials_mod
from sales_api import inventory
from sales_api import provisioning
from sales_api import recovery as recovery_mod
from sales_api.app import _TokenRedactingLogFilter, create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all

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
    return datetime.now(timezone.utc)


def _argon2_verify(phc: str, password: str) -> bool:
    from argon2 import PasswordHasher

    try:
        return PasswordHasher().verify(phc, password) is True
    except Exception:
        return False


@pytest.fixture()
def stack05(tmp_path):
    """storefront stack + SALES-05 撤销步（走真实 StalwartClient 的
    二级凭据删除；登录验证腿以 argon2 核验仿真器内 PHC 代替真实
    Basic 认证——真实认证面由 p0 活体证据覆盖）。"""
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

    def revoker(account, new_password):
        revoked = stalwart.revoke_secondary_credentials(
            account["stalwart_principal_id"]
        )
        obj = emulator.accounts[account["stalwart_principal_id"]]
        creds = obj["credentials"]
        deletion_verified = all(
            c.get("@type") not in ("AppPassword", "ApiKey")
            for c in creds.values()
        )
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
            "secondary_deletion_verified": deletion_verified,
            "login_check": login_check,
        }

    config = PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/")
    app = create_app(
        db_path,
        config,
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        session_revoker=revoker,
        cookie_secure=False,
    )
    client = TestClient(app)
    return {
        "client": client, "app": app, "db_path": db_path,
        "emulator": emulator, "stalwart": stalwart,
    }


def _provisioned(stack, name="ume"):
    order = _purchase(stack, name=name)
    _pay_and_provision(stack, order["order_no"])
    conn = _conn(stack)
    try:
        account = conn.execute(
            "SELECT * FROM mail_accounts WHERE normalized_address=?", (name,)
        ).fetchone()
        return dict(account)
    finally:
        conn.close()


def _add_app_password(stack, principal_id: str) -> None:
    obj = stack["emulator"].accounts[principal_id]
    obj["credentials"]["1"] = {
        "@type": "AppPassword", "secret": "app-secret-123",
        "credentialId": "b",
    }
    obj["credentials"]["0"]["otpUrl"] = (
        "otpauth://totp/x?secret=<redacted>"
    )


# ---------------------------------------------------------- 指针 patch


def test_pointer_patch_preserves_totp_and_secondary_credentials(stack05):
    account = _provisioned(stack05)
    pid = account["stalwart_principal_id"]
    _add_app_password(stack05, pid)
    stalwart = stack05["stalwart"]
    new_phc = credentials_mod.hash_password("brand-new-pass-42")
    stalwart.set_password_hash(pid, new_phc)
    creds = stack05["emulator"].accounts[pid]["credentials"]
    assert creds["0"]["secret"] == new_phc
    assert creds["0"]["otpUrl"].startswith("otpauth://")  # TOTP 保全
    assert creds["1"]["@type"] == "AppPassword"  # 二级凭据未被整图替换误删


def test_revoke_secondary_credentials_only(stack05):
    account = _provisioned(stack05)
    pid = account["stalwart_principal_id"]
    _add_app_password(stack05, pid)
    removed = stack05["stalwart"].revoke_secondary_credentials(pid)
    assert removed == 1
    creds = stack05["emulator"].accounts[pid]["credentials"]
    assert set(creds) == {"0"}
    assert creds["0"]["@type"] == "Password"
    # 再撤一次：无可撤，返回 0 不报错
    assert stack05["stalwart"].revoke_secondary_credentials(pid) == 0


# ---------------------------------------------------------- 撤销步全链


def test_confirm_reset_revokes_notifies_and_audits(stack05):
    account = _provisioned(stack05)
    pid = account["stalwart_principal_id"]
    _add_app_password(stack05, pid)
    client = stack05["client"]
    client.post("/api/v1/sales/password-resets",
                json={"address": "ume@nopei.com"})
    token = _outbox_token(stack05, "PASSWORD_RESET")
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "fresh-pass-987",
              "password_confirm": "fresh-pass-987"},
    )
    assert resp.status_code == 200, resp.text
    creds = stack05["emulator"].accounts[pid]["credentials"]
    assert "1" not in creds  # 应用密码已被撤销步删除
    assert creds["0"]["otpUrl"].startswith("otpauth://")  # TOTP 保全
    conn = _conn(stack05)
    try:
        audit = conn.execute(
            "SELECT detail_json FROM audit_events WHERE "
            "event_type='PASSWORD_RESET_SESSIONS_REVOKED'"
        ).fetchone()
        assert audit is not None
        detail = json.loads(audit["detail_json"])["revocation"]
        assert detail["secondary_credentials_revoked"] == 1
        assert detail["secondary_deletion_verified"] is True
        assert detail["login_check"] == "SUCCESS"
        note = conn.execute(
            "SELECT recipient, payload_json, token_id FROM "
            "notification_outbox WHERE kind='PASSWORD_CHANGED'"
        ).fetchone()
        assert note is not None
        assert note["recipient"] == "buyer@example.com"
        assert note["token_id"] is None
        payload = json.loads(note["payload_json"])
        assert payload == {"address": "ume@nopei.com"}  # 无令牌无秘密
    finally:
        conn.close()


def test_confirm_reset_revoker_failure_audited_not_silent(tmp_path):
    """撤销步抛错：改密照常成功（密码已变是事实），失败落审计。"""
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

    def bad_revoker(account, new_password):
        raise RuntimeError("stalwart unreachable")

    config = PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/")
    app = create_app(
        db_path, config, mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        session_revoker=bad_revoker,
        cookie_secure=False,
    )
    stack = {"client": TestClient(app), "db_path": db_path,
             "emulator": emulator, "stalwart": stalwart}
    _provisioned(stack)
    client = stack["client"]
    client.post("/api/v1/sales/password-resets",
                json={"address": "ume@nopei.com"})
    token = _outbox_token(stack, "PASSWORD_RESET")
    resp = client.post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "fresh-pass-987",
              "password_confirm": "fresh-pass-987"},
    )
    assert resp.status_code == 200, resp.text
    conn = _conn(stack)
    try:
        failed = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PASSWORD_RESET_REVOCATION_FAILED'"
        ).fetchone()["n"]
        assert failed == 1
    finally:
        conn.close()


# ------------------------------------------------- 终止记录证据硬门


def _locked_account(stack05):
    """把账户推进 EXECUTING 并返回 (conn, account, executor)。"""
    account = _provisioned(stack05)
    conn = _conn(stack05)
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
    return conn, account, row["id"]


def test_release_requires_real_termination_record(stack05):
    conn, account, executor = _locked_account(stack05)
    try:
        # 任意非空字符串不再构成证明
        assert not access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops",
            evidence="A wedged, killed",
            expected_executor=executor, now=_now(),
        )
        state = conn.execute(
            "SELECT password_reset_state FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["password_reset_state"]
        assert state == "EXECUTING"
        # 真实记录：解除成功且记录被消费
        record_id = access_mod.record_executor_termination(
            conn, account["id"], kind="TERMINATED",
            detail="executor process killed, verified in log",
            recorded_by="ops", expected_executor=executor, now=_now(),
        )
        assert access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops", evidence=record_id,
            expected_executor=executor, now=_now(),
        )
        consumed = conn.execute(
            "SELECT consumed_at FROM executor_termination_records "
            "WHERE id=?", (record_id,),
        ).fetchone()["consumed_at"]
        assert consumed is not None
    finally:
        conn.close()


def test_termination_record_binding_and_single_use(stack05):
    conn, account, executor_a = _locked_account(stack05)
    try:
        stale = access_mod.record_executor_termination(
            conn, account["id"], kind="ISOLATED",
            detail="isolated executor A", recorded_by="ops",
            expected_executor=executor_a, now=_now(),
        )
        used = access_mod.record_executor_termination(
            conn, account["id"], kind="TERMINATED",
            detail="killed executor A", recorded_by="ops",
            expected_executor=executor_a, now=_now(),
        )
        assert access_mod.release_password_reset_lock(
            conn, account["id"], actor="ops", evidence=used,
            expected_executor=executor_a, now=_now(),
        )
        # 新执行者 B 领取后：A 的旧记录（执行者不符）与已消费记录
        # 都不得解除 B 的锁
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
        row_b = access_mod.find_token(
            conn, plaintext, access_mod.PURPOSE_PASSWORD_RESET
        )
        assert access_mod.claim_for_execution(
            conn, row_b["id"], _now(), advance_generation=True
        )
        gen_with_b = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        for bad_evidence in (stale, used):
            assert not access_mod.release_password_reset_lock(
                conn, account["id"], actor="ops", evidence=bad_evidence,
                expected_executor=row_b["id"], now=_now(),
            )
        state = conn.execute(
            "SELECT password_reset_state FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["password_reset_state"]
        assert state == "EXECUTING"
        # M1-41：执行者不符/已消费的终止记录不得改变凭据代次
        gen_after_failures = conn.execute(
            "SELECT credential_generation FROM mail_accounts "
            "WHERE id=?", (account["id"],),
        ).fetchone()["credential_generation"]
        assert gen_after_failures == gen_with_b
    finally:
        conn.close()


def test_record_termination_requires_active_executor(stack05):
    account = _provisioned(stack05)
    conn = _conn(stack05)
    try:
        with pytest.raises(ValueError):
            access_mod.record_executor_termination(
                conn, account["id"], kind="TERMINATED",
                detail="nothing running", recorded_by="ops",
                expected_executor="any", now=_now(),
            )
        with pytest.raises(ValueError):
            access_mod.record_executor_termination(
                conn, account["id"], kind="LOST",
                detail="bad kind", recorded_by="ops",
                expected_executor="any", now=_now(),
            )
    finally:
        conn.close()


# ---------------------------------------------------------- 人工案件


def test_recovery_case_full_chain(stack05):
    account = _provisioned(stack05)
    conn = _conn(stack05)
    try:
        with pytest.raises(ValueError):
            recovery_mod.open_case(
                conn, account_id=account["id"],
                contact_email="not-an-email",
                evidence_types=["passport"], operator_id="ops-1",
                now=_now(),
            )
        with pytest.raises(ValueError):
            recovery_mod.open_case(
                conn, account_id=account["id"],
                contact_email="family@example.net",
                evidence_types=[], operator_id="ops-1", now=_now(),
            )
        case_id = recovery_mod.open_case(
            conn, account_id=account["id"],
            contact_email="Family@Example.net",
            evidence_types=["passport", "residence_card"],
            operator_id="ops-1", now=_now(),
        )
        # 未批准不得执行；假结论不得推进
        with pytest.raises(ValueError):
            recovery_mod.execute_case(
                conn, case_id, operator_id="ops-1",
                address="ume@nopei.com", now=_now(),
            )
        assert not recovery_mod.approve_case(
            conn, case_id, verification_result="MAYBE",
            evidence_ref="ops-file-1", operator_id="ops-1", now=_now(),
        )
        assert not recovery_mod.approve_case(
            conn, case_id, verification_result="VERIFIED",
            evidence_ref="  ", operator_id="ops-1", now=_now(),
        )
        assert recovery_mod.approve_case(
            conn, case_id, verification_result="VERIFIED",
            evidence_ref="ops-file-1", operator_id="ops-1", now=_now(),
        )
        token_id = recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now(),
        )
        assert token_id
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "EXECUTED"
        assert case["contact_email"] == "family@example.net"
        # 令牌发往联系邮箱；账户恢复身份已绑定到该身份
        outbox = conn.execute(
            "SELECT recipient FROM notification_outbox WHERE "
            "kind='PASSWORD_RESET' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert outbox["recipient"] == "family@example.net"
        # M-03-R1：执行只登记候选身份（挂案件）——账户正式恢复
        # 身份保持不变（原 buyer 身份），候选未验证；正式切换
        # 发生在令牌确认时
        bound = conn.execute(
            "SELECT recovery_identity_id FROM mail_accounts WHERE id=?",
            (account["id"],),
        ).fetchone()["recovery_identity_id"]
        current = conn.execute(
            "SELECT email FROM recovery_identities WHERE id=?",
            (bound,),
        ).fetchone()
        assert current["email"] == "buyer@example.com"
        candidate = conn.execute(
            "SELECT email, verified_at FROM recovery_identities "
            "WHERE id=?", (case["candidate_identity_id"],),
        ).fetchone()
        assert candidate["email"] == "family@example.net"
        assert candidate["verified_at"] is None
    finally:
        conn.close()
    # 走既有确认链完成改密 → 案件回填 COMPLETED
    token = _outbox_token(stack05, "PASSWORD_RESET")
    resp = stack05["client"].post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "case-pass-123",
              "password_confirm": "case-pass-123"},
    )
    assert resp.status_code == 200, resp.text
    conn = _conn(stack05)
    try:
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "COMPLETED"
        result = json.loads(case["session_revocation_result"])
        assert result["secondary_credentials_revoked"] == 0
        # 确认完成控制权证明：正式身份此时才切换到候选并标记
        # 已验证（M-03-R1）
        row = conn.execute(
            "SELECT ri.email AS email, ri.verified_at AS verified_at "
            "FROM recovery_identities ri "
            "JOIN mail_accounts ma ON ma.recovery_identity_id = ri.id "
            "WHERE ma.id=?", (account["id"],),
        ).fetchone()
        assert row["email"] == "family@example.net"
        assert row["verified_at"] is not None
    finally:
        conn.close()


def test_recovery_case_rejected_is_terminal(stack05):
    account = _provisioned(stack05)
    conn = _conn(stack05)
    try:
        case_id = recovery_mod.open_case(
            conn, account_id=account["id"],
            contact_email="kin@example.net",
            evidence_types=["passport"], operator_id="ops-1", now=_now(),
        )
        assert recovery_mod.approve_case(
            conn, case_id, verification_result="REJECTED",
            evidence_ref="ops-file-2", operator_id="ops-1", now=_now(),
        )
        with pytest.raises(ValueError):
            recovery_mod.execute_case(
                conn, case_id, operator_id="ops-1",
                address="ume@nopei.com", now=_now(),
            )
    finally:
        conn.close()


# ------------------------------------------------------ 链接与日志


def test_access_link_uses_fragment_only():
    link = access_mod.build_access_link(
        "https://mail.nopei.com/", "/reset-password", "tok123"
    )
    assert link == "https://mail.nopei.com/reset-password#token=tok123"
    assert "?token=" not in link


def test_access_log_filter_redacts_tokens():
    filt = _TokenRedactingLogFilter()
    for raw in (
        '127.0.0.1 "GET /reset-password?token=SECRET1 HTTP/1.1" 200',
        '127.0.0.1 "GET /renew#token=SECRET2 HTTP/1.1" 200',
    ):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, raw, (), None
        )
        assert filt.filter(record)
        assert "SECRET" not in record.getMessage()
        assert "[REDACTED]" in record.getMessage()
