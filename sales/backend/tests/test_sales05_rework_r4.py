"""SALES-05 R4 返工测试（GPT R3 裁决残余 M-01-R1-R1 / M-04-R1-R1
关闭断言）。M-07-R1-R1 走服务器补丁＋活体证据，不在本文件。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sales_api import account_access as access_mod
from sales_api import recovery as recovery_mod
from sales_api import storefront as sf

from test_sales05_rework_r3 import (
    _CountingRevoker,
    _conn,
    _make_stack,
    _now,
    _obligation,
    _outbox_token,
    _provisioned,
    _register_obligation,
)


def _open_approved_case(stack, account, email="kin@example.net"):
    conn = _conn(stack)
    try:
        case_id = recovery_mod.open_case(
            conn, account_id=account["id"], contact_email=email,
            evidence_types=["passport"], operator_id="ops-1",
            now=_now(),
        )
        assert recovery_mod.approve_case(
            conn, case_id, verification_result="VERIFIED",
            evidence_ref="ops-file-9", operator_id="ops-1", now=_now())
        recovery_mod.execute_case(
            conn, case_id, operator_id="ops-1",
            address="ume@nopei.com", now=_now())
        return case_id
    finally:
        conn.close()


def _confirm_latest(stack, password="case-pass-123"):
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


def _second_reset(stack, password="second-pass-123"):
    resp = stack["client"].post(
        "/api/v1/sales/password-resets",
        json={"address": "ume@nopei.com"},
    )
    assert resp.status_code in (200, 202), resp.text
    _confirm_latest(stack, password=password)


def _case(stack, case_id) -> dict:
    conn = _conn(stack)
    try:
        return recovery_mod.get_case(conn, case_id)
    finally:
        conn.close()


# ---------------- M-04-R1-R1：SUPERSEDED 不直接关案 ----------------

def test_superseded_case_waits_then_covered_by_newer_done(tmp_path):
    stack = _make_stack(tmp_path, None)  # 无 revoker：责任保持待办
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    _confirm_latest(stack)  # 第一次改密：责任1 PENDING＋案件 AWAITING
    assert _case(stack, case_id)["status"] == "AWAITING_REVOCATION"
    # 第二次普通改密（产生更新代次的责任2）
    _second_reset(stack)
    conn = _conn(stack)
    try:
        obs = access_mod.pending_revocations(conn)
        assert len(obs) == 2
        ob_old, ob_new = obs[0], obs[1]
    finally:
        conn.close()
    revoker = _CountingRevoker()
    results = sf.run_pending_revocations(_conn(stack), revoker, _now())
    by_id = {r["obligation_id"]: r["status"] for r in results}
    assert by_id[ob_old["id"]] == "SUPERSEDED"
    assert by_id[ob_new["id"]] == "DONE"
    assert _obligation(stack, ob_old["id"])["status"] == "SUPERSEDED"
    # 旧案件不是被 SUPERSEDED 直接关案，而是被新责任的 DONE 覆盖
    case = _case(stack, case_id)
    assert case["status"] == "COMPLETED"
    result = json.loads(case["session_revocation_result"])
    assert result["status"] == "DONE"
    assert result["covered_by_obligation"] == ob_new["id"]


def test_superseded_case_stays_awaiting_without_cover(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    _confirm_latest(stack)
    _second_reset(stack)
    # 只让旧责任被判定 SUPERSEDED（新责任不执行）：
    # 用会抛错的 revoker 跑一轮——旧责任 SUPERSEDED、新责任 FAILED
    class Boom:
        def __call__(self, account, new_password):
            raise RuntimeError("boom")

    sf.run_pending_revocations(_conn(stack), Boom(), _now())
    case = _case(stack, case_id)
    # 没有任何 DONE 覆盖 → 案件保持 AWAITING（不冒报 COMPLETED）
    assert case["status"] == "AWAITING_REVOCATION"


# ---------------- M-04-R1-R1：同身份案件识别 ----------------

def test_case_with_current_identity_email_still_progresses(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    # 联系邮箱恰好就是账户当前恢复邮箱（buyer@example.com）
    case_id = _open_approved_case(stack, account,
                                  email="buyer@example.com")
    _confirm_latest(stack)
    case = _case(stack, case_id)
    assert case["status"] == "COMPLETED"


# ---------------- M-01-R1-R1：每次尝试独立执行身份 ----------------

def test_each_attempt_uses_unique_executor_identity(tmp_path):
    revoker = _CountingRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid1 = _register_obligation(stack, account)
    oid2 = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        sf._attempt_revocation(conn, oid1, account, revoker, None,
                               _now())
        sf._attempt_revocation(conn, oid2, account, revoker, None,
                               _now())
        rows = conn.execute(
            "SELECT claimed_by FROM password_reset_revocations "
            "ORDER BY created_at").fetchall()
        ids = [r["claimed_by"] for r in rows]
        assert all(i and i.startswith("exec-") for i in ids)
        assert ids[0] != ids[1]
    finally:
        conn.close()


def test_unknown_release_done_completes_case(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    _confirm_latest(stack)
    conn = _conn(stack)
    try:
        obs = access_mod.pending_revocations(conn)
        assert len(obs) == 1
        oid = obs[0]["id"]
        # 模拟同步执行者领取后失联
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-lost", now=_now())
    finally:
        conn.close()
    later = _now() + timedelta(minutes=20)
    results = sf.run_pending_revocations(
        _conn(stack), _CountingRevoker(), later)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    assert _case(stack, case_id)["status"] == "AWAITING_REVOCATION"
    # 运营核实「撤销已实际完成」→ 释放 DONE → 案件同事务关案
    # （R5 起须绑定失联执行者身份与撤销范围读回证据，
    # M-01-R1-R1-R1）
    conn = _conn(stack)
    try:
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="DONE",
            now=later, expected_executor="exec-lost",
            revocation_evidence_ref="ops-readback-1")
        # 非 UNKNOWN 不得重复释放
        assert not sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="DONE",
            now=later)
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "DONE"
    assert _case(stack, case_id)["status"] == "COMPLETED"
