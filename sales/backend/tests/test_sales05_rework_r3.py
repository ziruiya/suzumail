"""SALES-05 R3 返工测试（GPT R2 裁决残余 M-01-R1/M-03-R1/M-04-R1
关闭断言）。M-07-R1（SMTP 事务中途撤销）走服务器补丁＋活体
证据，不在本文件范围。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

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


def _provisioned(stack) -> dict:
    order = _purchase(stack, name="ume")
    _pay_and_provision(stack, order["order_no"])
    conn = _conn(stack)
    try:
        return dict(conn.execute(
            "SELECT * FROM mail_accounts WHERE "
            "normalized_address='ume'").fetchone())
    finally:
        conn.close()


def _request_and_confirm(stack, password="fresh-pass-123"):
    resp = stack["client"].post(
        "/api/v1/sales/password-resets",
        json={"address": "ume@nopei.com"},
    )
    assert resp.status_code == 202, resp.text
    conn = _conn(stack)
    try:
        token = _outbox_token(stack, "PASSWORD_RESET")
    finally:
        conn.close()
    resp = stack["client"].post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": password,
              "password_confirm": password},
    )
    assert resp.status_code == 200, resp.text


def _register_obligation(stack, account) -> str:
    conn = _conn(stack)
    try:
        current = dict(conn.execute(
            "SELECT * FROM mail_accounts WHERE id=?",
            (account["id"],)).fetchone())
        with __import__("sales_api.db", fromlist=["immediate"]).immediate(conn):
            oid = access_mod.register_revocation_obligation(
                conn,
                account_id=account["id"],
                token_id="tok-r3",
                ownership_epoch=int(current["ownership_epoch"]),
                credential_generation=int(
                    current["credential_generation"]),
                now=_now(),
            )
        return oid
    finally:
        conn.close()


def _obligation(stack, oid) -> dict:
    conn = _conn(stack)
    try:
        return dict(conn.execute(
            "SELECT * FROM password_reset_revocations WHERE id=?",
            (oid,)).fetchone())
    finally:
        conn.close()


class _CountingRevoker:
    def __init__(self):
        self.calls = 0

    def __call__(self, account, new_password):
        self.calls += 1
        return {"secondary_credentials_revoked": 0,
                "secondary_deletion_verified": True,
                "login_check": "NOT_RUN"}


# ---------------- M-01-R1：领取排他 / 代次核验 / 租约 / 栅栏 ------------

def test_claim_exclusive_other_executor_skips(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        # 执行者 A 领取（租约内）
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-A", now=_now())
        # 执行者 B 经 _attempt_revocation 不得重复执行
        result = sf._attempt_revocation(
            conn, oid, account, revoker, None, _now(),
            executor="exec-B")
        assert result["status"] == "IN_PROGRESS"
        assert revoker.calls == 0
        assert _obligation(stack, oid)["status"] == "RUNNING"
    finally:
        conn.close()


def test_stale_generation_superseded_without_deletion(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        # 模拟其后又发生一次改密：凭据代次前进
        conn.execute(
            "UPDATE mail_accounts SET credential_generation="
            "credential_generation+2 WHERE id=?", (account["id"],))
        conn.commit()
    finally:
        conn.close()
    results = sf.run_pending_revocations(
        _conn(stack), revoker, _now())
    try:
        assert [r["status"] for r in results] == ["SUPERSEDED"]
        assert revoker.calls == 0  # 旧任务不得执行破坏性删除
        ob = _obligation(stack, oid)
        assert ob["status"] == "SUPERSEDED"  # 不冒报 DONE
        detail = json.loads(ob["detail_json"])
        assert detail["superseded_reason"] == \
            "credential_generation_changed"
        conn = _conn(stack)
        try:
            assert access_mod.pending_revocations(conn) == []
        finally:
            conn.close()
    finally:
        pass


def test_stale_epoch_superseded(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        conn.execute(
            "UPDATE mail_accounts SET ownership_epoch="
            "ownership_epoch+1 WHERE id=?", (account["id"],))
        conn.commit()
    finally:
        conn.close()
    results = sf.run_pending_revocations(
        _conn(stack), revoker, _now())
    assert [r["status"] for r in results] == ["SUPERSEDED"]
    assert revoker.calls == 0


def test_expired_running_becomes_unknown_then_release(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-A", now=_now())
    finally:
        conn.close()
    # 租约过期（+20 分钟）：重跑不得接管执行——转 UNKNOWN 保护
    later = _now() + timedelta(minutes=20)
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    assert revoker.calls == 0  # 未执行任何远端删除
    assert _obligation(stack, oid)["status"] == "UNKNOWN"
    # UNKNOWN 不在自动重跑清单内
    conn = _conn(stack)
    try:
        assert access_mod.pending_revocations(conn) == []
        assert len(access_mod.unknown_revocations(conn)) == 1
        # 运营核实后释放 REQUEUE → 回到 PENDING（R5 起须绑定失联
        # 执行者身份与已登记的终止/隔离记录，M-01-R1-R1-R1）
        record_id = access_mod.record_revocation_termination(
            conn, oid, kind="TERMINATED", detail="受控终止已核实",
            recorded_by="ops-1", expected_executor="exec-A",
            now=later)
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="REQUEUE",
            now=later, expected_executor="exec-A",
            executor_termination_evidence_ref=record_id)
    finally:
        conn.close()
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["DONE"]
    assert revoker.calls == 1
    assert _obligation(stack, oid)["status"] == "DONE"


def test_fenced_settle_rejects_late_result(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-A", now=_now())
        # 非领取者的结算被栅栏拒绝，状态不动
        assert not access_mod.settle_revocation_obligation(
            conn, oid, done=True, detail={}, now=_now(),
            executor="exec-B", status="DONE")
        row = dict(conn.execute(
            "SELECT status FROM password_reset_revocations "
            "WHERE id=?", (oid,)).fetchone())
        assert row["status"] == "RUNNING"
        # 领取者本人可结算
        assert access_mod.settle_revocation_obligation(
            conn, oid, done=True, detail={}, now=_now(),
            executor="exec-A", status="DONE")
    finally:
        conn.close()


def test_snapshot_limits_deletion_to_reset_time_keys(tmp_path):
    state = {"keys": ["1", "2"], "deleted": [], "fail": True}

    class SnapRevoker:
        supports_key_filter = True

        def list_secondary_keys(self, account):
            return list(state["keys"])

        def __call__(self, account, new_password, only_keys=None):
            if state["fail"]:
                raise RuntimeError("boom")
            state["deleted"] = list(only_keys or [])
            return {"secondary_credentials_revoked": len(only_keys or []),
                    "secondary_deletion_verified": True,
                    "login_check": "NOT_RUN"}

    revoker = SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid = _register_obligation(stack, account)
    # 首次尝试：快照落盘后执行失败 → FAILED，快照保留
    results = sf.run_pending_revocations(
        _conn(stack), revoker, _now())
    assert [r["status"] for r in results] == ["FAILED"]
    ob = _obligation(stack, oid)
    assert json.loads(ob["detail_json"])["secondary_keys"] == ["1", "2"]
    # 重置后新增了键 "3"：重跑只许删快照内的键
    state["keys"] = ["1", "2", "3"]
    state["fail"] = False
    results = sf.run_pending_revocations(
        _conn(stack), revoker, _now())
    assert [r["status"] for r in results] == ["DONE"]
    assert state["deleted"] == ["1", "2"]


# ---------------- M-03-R1：历史批准证据硬门 ----------------

def test_execute_case_requires_evidence_ref(tmp_path):
    stack = _make_stack(tmp_path, _CountingRevoker())
    account = _provisioned(stack)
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
            evidence_ref="ops-file-9", operator_id="ops-1", now=_now())
        # 模拟历史案件：证据引用缺失（早期批准口径）
        conn.execute(
            "UPDATE recovery_cases SET verification_evidence_ref=NULL "
            "WHERE case_id=?", (case_id,))
        conn.commit()
        with pytest.raises(ValueError, match="evidence"):
            recovery_mod.execute_case(
                conn, case_id, operator_id="ops-1",
                address="ume@nopei.com", now=_now())
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "APPROVED"  # 未被执行
    finally:
        conn.close()


def test_unconfirmed_case_keeps_original_identity(tmp_path):
    stack = _make_stack(tmp_path, _CountingRevoker())
    account = _provisioned(stack)
    conn = _conn(stack)
    try:
        before = dict(conn.execute(
            "SELECT recovery_identity_id FROM mail_accounts WHERE id=?",
            (account["id"],)).fetchone())["recovery_identity_id"]
        case_id = recovery_mod.open_case(
            conn, account_id=account["id"],
            contact_email="kin@example.net",
            evidence_types=["passport"], operator_id="ops-1",
            now=_now(),
        )
        assert recovery_mod.approve_case(
            conn, case_id, verification_result="VERIFIED",
            evidence_ref="ops-file-9", operator_id="ops-1", now=_now())
        recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now())
        # 未确认：正式身份不变、候选只挂案件
        after = dict(conn.execute(
            "SELECT recovery_identity_id FROM mail_accounts WHERE id=?",
            (account["id"],)).fetchone())["recovery_identity_id"]
        assert after == before
        case = recovery_mod.get_case(conn, case_id)
        assert case["candidate_identity_id"]
        assert case["candidate_identity_id"] != before
    finally:
        conn.close()


# ---------------- M-04-R1：收敛即 AWAITING、结算同事务关案 -----------

def test_confirm_marks_case_awaiting_then_atomic_completion(tmp_path):
    # 无 revoker 的栈：确认后责任 PENDING、案件立即 AWAITING
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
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
            evidence_ref="ops-file-9", operator_id="ops-1", now=_now())
        recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now())
    finally:
        conn.close()
    token = None
    conn = _conn(stack)
    try:
        token = _outbox_token(stack, "PASSWORD_RESET")
    finally:
        conn.close()
    resp = stack["client"].post(
        "/api/v1/sales/password-resets/confirm",
        json={"token": token, "password": "case-pass-123",
              "password_confirm": "case-pass-123"},
    )
    assert resp.status_code == 200, resp.text
    conn = _conn(stack)
    try:
        case = recovery_mod.get_case(conn, case_id)
        # 崩溃断层关闭：收敛事务内已是 AWAITING（不是 EXECUTED）
        assert case["status"] == "AWAITING_REVOCATION"
        rows = access_mod.pending_revocations(conn)
        assert len(rows) == 1
    finally:
        conn.close()
    # 重跑补齐：责任 DONE 与案件 COMPLETED 同事务落地
    revoker = _CountingRevoker()
    results = sf.run_pending_revocations(
        _conn(stack), revoker, _now())
    assert [r["status"] for r in results] == ["DONE"]
    conn = _conn(stack)
    try:
        case = recovery_mod.get_case(conn, case_id)
        assert case["status"] == "COMPLETED"
        result = json.loads(case["session_revocation_result"])
        assert result["status"] == "DONE"
    finally:
        conn.close()
