"""SALES-05 R6 回归测试（GPT R5 裁决 M-04-R1-R1-R1-R1）。

反例：覆盖责任的键快照在首次执行未结算时即已落盘，其后
RUNNING 过期转 UNKNOWN、人工 REQUEUE 后按快照受限重跑成功
（结算 attempts=1）——不得由 attempts 推断为全量覆盖；旧范围
{1,2} 不在受限集 {3} 内，案件必须保持 AWAITING_REVOCATION。
正向对照：旧范围 {3} 为受限集子集时同事务关案。
"""

from __future__ import annotations

import json
from datetime import timedelta

from sales_api import account_access as access_mod
from sales_api import storefront as sf

from test_sales05_rework_r3 import (
    _conn,
    _make_stack,
    _now,
    _obligation,
    _provisioned,
    _register_obligation,
)
from test_sales05_rework_r5 import (
    _SnapRevoker,
    _case_status,
    _covered_call,
    _insert_case,
    _insert_obligation,
)


def _restricted_done_via_unknown_requeue(stack, account):
    """按 GPT 反例构造受限 DONE 覆盖责任：领取→快照 {3} 落盘
    →未结算失联→UNKNOWN→登记终止记录→REQUEUE→按快照受限
    重跑 DONE（attempts=1）。返回覆盖责任 id。"""
    revoker = _SnapRevoker(keys=("3",), fail=False)
    oid = _register_obligation(stack, account)
    conn = _conn(stack)
    try:
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-A", now=_now())
        # 模拟 _attempt_revocation 的快照落盘步：执行前 detail
        # 已写入冻结快照，但远端执行中断、从未结算
        conn.execute(
            "UPDATE password_reset_revocations SET detail_json=? "
            "WHERE id=?",
            (json.dumps({"secondary_keys": ["3"]}), oid),
        )
        conn.commit()
    finally:
        conn.close()
    later = _now() + timedelta(minutes=20)
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    ob = _obligation(stack, oid)
    assert ob["attempts"] == 0  # 从未结算
    conn = _conn(stack)
    try:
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
    # 按既有快照受限重跑 → DONE，结算 attempts=1
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["DONE"]
    assert revoker.state["deleted"] == ["3"]
    ob = _obligation(stack, oid)
    assert ob["attempts"] == 1
    assert json.loads(ob["detail_json"])["secondary_keys"] == ["3"]
    return oid


def test_attempts_one_restricted_done_does_not_cover_wider_scope(
        tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    covering_id = _restricted_done_via_unknown_requeue(stack, account)
    conn = _conn(stack)
    try:
        _insert_obligation(
            conn, "ob-old", account["id"], "tok-old", 1, 0,
            "SUPERSEDED", detail={"secondary_keys": ["1", "2"]},
            created_at="2026-12-03T06:00:00+00:00")
        _insert_case(conn, "case-1", account["id"], "tok-old", 1)
        conn.commit()
    finally:
        conn.close()
    # attempts=1 不构成全量证明：{1,2} 不在受限集 {3} 内
    assert _covered_call(stack, account["id"], covering_id) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_restricted_done_covers_subset_scope(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    covering_id = _restricted_done_via_unknown_requeue(stack, account)
    conn = _conn(stack)
    try:
        _insert_obligation(
            conn, "ob-old", account["id"], "tok-old", 1, 0,
            "SUPERSEDED", detail={"secondary_keys": ["3"]},
            created_at="2026-12-03T06:00:00+00:00")
        _insert_case(conn, "case-1", account["id"], "tok-old", 1)
        conn.commit()
    finally:
        conn.close()
    assert _covered_call(stack, account["id"], covering_id) == 1
    case = _case_status(stack)
    assert case["status"] == "COMPLETED"
    result = json.loads(case["session_revocation_result"])
    assert result["covered_by_obligation"] == covering_id


def test_done_without_snapshot_and_without_verification_not_full(
        tmp_path):
    """DONE 记录既无快照又缺删除核验字段：缺失证据不得解释
    为全量覆盖。"""
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    conn = _conn(stack)
    try:
        _insert_obligation(
            conn, "ob-old", account["id"], "tok-old", 1, 0,
            "SUPERSEDED", detail={"secondary_keys": ["1"]})
        _insert_case(conn, "case-1", account["id"], "tok-old", 1)
        _insert_obligation(
            conn, "ob-new", account["id"], "tok-new", 1, 2, "DONE",
            detail={"secondary_credentials_revoked": 1,
                    "login_check": "NOT_RUN"},
            attempts=1)
        conn.commit()
    finally:
        conn.close()
    assert _covered_call(stack, account["id"], "ob-new") == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"
