"""SALES-05 R5 返工测试（GPT R4 裁决残余 M-01-R1-R1-R1 /
M-04-R1-R1-R1 关闭断言）。

M-01：UNKNOWN 人工解除的证据硬门——REQUEUE 须绑定已登记的
终止/隔离记录且核对失联执行者，DONE 须关联撤销范围读回证据；
无证明/错证明/重复消费均被拒且状态不变；合法解除保留原始
secondary_keys 快照（重跑只删快照内的键）。
M-04：覆盖关案的真实责任与范围依据——覆盖责任须存在、同
账户、DONE、代次关系成立且实际撤销范围证明覆盖旧责任未完
范围；证不了保留 AWAITING_REVOCATION 不关案。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from sales_api import account_access as access_mod
from sales_api import recovery as recovery_mod
from sales_api import storefront as sf
from sales_api.db import immediate, utc_iso

from test_sales04_storefront import _pay_and_provision, _purchase
from test_sales05_rework_r3 import (
    _conn,
    _make_stack,
    _now,
    _obligation,
    _provisioned,
    _register_obligation,
)
from test_sales05_rework_r4 import (
    _case,
    _confirm_latest,
    _open_approved_case,
)


class _SnapRevoker:
    """带键枚举/过滤的 revoker：state 可控制键表与失败。"""

    supports_key_filter = True

    def __init__(self, keys=("1", "2"), fail=True):
        self.state = {"keys": list(keys), "deleted": [], "fail": fail}

    def list_secondary_keys(self, account):
        return list(self.state["keys"])

    def __call__(self, account, new_password, only_keys=None):
        if self.state["fail"]:
            raise RuntimeError("boom")
        self.state["deleted"] = list(only_keys or [])
        return {"secondary_credentials_revoked": len(only_keys or []),
                "secondary_deletion_verified": True,
                "login_check": "NOT_RUN"}


def _unknown_with_snapshot(stack, account, revoker):
    """构造带键快照的 UNKNOWN 责任：首次尝试失败落快照 → 再领
    取后失联 → 租约过期转 UNKNOWN。返回 (oid, later)。"""
    oid = _register_obligation(stack, account)
    results = sf.run_pending_revocations(_conn(stack), revoker, _now())
    assert [r["status"] for r in results] == ["FAILED"]
    ob = _obligation(stack, oid)
    assert json.loads(ob["detail_json"])["secondary_keys"] == ["1", "2"]
    conn = _conn(stack)
    try:
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-lost", now=_now())
    finally:
        conn.close()
    later = _now() + timedelta(minutes=20)
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    assert _obligation(stack, oid)["status"] == "UNKNOWN"
    return oid, later


def _register_record(conn, oid, executor="exec-lost", now=None):
    return access_mod.record_revocation_termination(
        conn, oid, kind="TERMINATED", detail="受控终止处置已核实",
        recorded_by="ops-1", expected_executor=executor,
        now=now or _now())


# ---------------- M-01-R1-R1-R1：REQUEUE 证据硬门 ----------------

def test_requeue_without_evidence_rejected(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        # 无证明（仅执行者身份）→ 拒绝
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later, expected_executor="exec-lost")
        # 无执行者绑定 → 拒绝
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later,
                executor_termination_evidence_ref="anything")
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "UNKNOWN"


def test_requeue_with_unregistered_or_foreign_proof_rejected(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    oid2, _ = _unknown_with_snapshot(stack, account, _SnapRevoker())
    conn = _conn(stack)
    try:
        # 未登记的任意字符串不构成证明
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later, expected_executor="exec-lost",
                executor_termination_evidence_ref="ops-term-999")
        # 登记在另一条责任上的记录不得用于本责任（错绑）
        foreign = _register_record(conn, oid2, now=later)
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later, expected_executor="exec-lost",
                executor_termination_evidence_ref=foreign)
        # 登记环节本身核对执行者：错执行者登记被拒
        with pytest.raises(ValueError):
            access_mod.record_revocation_termination(
                conn, oid, kind="TERMINATED", detail="x",
                recorded_by="ops-1", expected_executor="exec-other",
                now=later)
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "UNKNOWN"


def test_requeue_wrong_executor_rejected(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        record_id = _register_record(conn, oid, now=later)
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later, expected_executor="exec-other",
                executor_termination_evidence_ref=record_id)
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "UNKNOWN"


def test_requeue_with_record_releases_and_preserves_snapshot(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        record_id = _register_record(conn, oid, now=later)
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="REQUEUE",
            now=later, expected_executor="exec-lost",
            executor_termination_evidence_ref=record_id)
        # 终止记录同事务消费
        rec = dict(conn.execute(
            "SELECT consumed_at FROM revocation_termination_records "
            "WHERE id=?", (record_id,)).fetchone())
        assert rec["consumed_at"] is not None
    finally:
        conn.close()
    ob = _obligation(stack, oid)
    assert ob["status"] == "PENDING"
    detail = json.loads(ob["detail_json"])
    # 原始快照保留＋释放信息合并写入，未被覆盖
    assert detail["secondary_keys"] == ["1", "2"]
    assert detail["release"]["resolution"] == "REQUEUE"
    assert detail["release"]["executor"] == "exec-lost"
    assert detail["release"][
        "executor_termination_evidence_ref"] == record_id
    # 重跑：重置后新增键 "3" 不得被纳入撤销范围
    revoker.state["keys"] = ["1", "2", "3"]
    revoker.state["fail"] = False
    results = sf.run_pending_revocations(_conn(stack), revoker, later)
    assert [r["status"] for r in results] == ["DONE"]
    assert revoker.state["deleted"] == ["1", "2"]


def test_termination_record_cannot_be_consumed_twice(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        record_id = _register_record(conn, oid, now=later)
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="REQUEUE",
            now=later, expected_executor="exec-lost",
            executor_termination_evidence_ref=record_id)
        # 再次领取后再次失联 → 回到 UNKNOWN
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-lost-2", now=later)
    finally:
        conn.close()
    later2 = later + timedelta(minutes=20)
    results = sf.run_pending_revocations(_conn(stack), revoker, later2)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    conn = _conn(stack)
    try:
        # 已消费的同一记录不得再次解除
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="REQUEUE",
                now=later2, expected_executor="exec-lost-2",
                executor_termination_evidence_ref=record_id)
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "UNKNOWN"


# ---------------- M-01-R1-R1-R1：DONE 读回证据硬门 ----------------

def test_done_without_readback_evidence_rejected(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="DONE",
                now=later, expected_executor="exec-lost")
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid, operator_id="ops-1", resolution="DONE",
                now=later, expected_executor="exec-other",
                revocation_evidence_ref="readback-1")
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "UNKNOWN"


def test_done_release_preserves_snapshot(tmp_path):
    revoker = _SnapRevoker()
    stack = _make_stack(tmp_path, revoker)
    account = _provisioned(stack)
    oid, later = _unknown_with_snapshot(stack, account, revoker)
    conn = _conn(stack)
    try:
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="DONE",
            now=later, expected_executor="exec-lost",
            revocation_evidence_ref="readback-snap-1")
    finally:
        conn.close()
    ob = _obligation(stack, oid)
    assert ob["status"] == "DONE"
    detail = json.loads(ob["detail_json"])
    assert detail["secondary_keys"] == ["1", "2"]
    assert detail["release"]["resolution"] == "DONE"
    assert detail["release"]["revocation_evidence_ref"] == (
        "readback-snap-1")


def test_done_with_evidence_completes_case_and_consumes(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    case_id = _open_approved_case(stack, account)
    _confirm_latest(stack)
    conn = _conn(stack)
    try:
        obs = access_mod.pending_revocations(conn)
        assert len(obs) == 1
        oid = obs[0]["id"]
        assert access_mod.claim_revocation_obligation(
            conn, oid, executor="exec-lost", now=_now())
    finally:
        conn.close()
    later = _now() + timedelta(minutes=20)
    results = sf.run_pending_revocations(
        _conn(stack), _SnapRevoker(fail=False), later)
    assert [r["status"] for r in results] == ["UNKNOWN"]
    assert _case(stack, case_id)["status"] == "AWAITING_REVOCATION"
    conn = _conn(stack)
    try:
        assert sf.release_revocation_unknown(
            conn, oid, operator_id="ops-1", resolution="DONE",
            now=later, expected_executor="exec-lost",
            revocation_evidence_ref="readback-case-1")
        consumed = conn.execute(
            "SELECT obligation_id FROM revocation_release_evidence "
            "WHERE evidence_ref='readback-case-1'").fetchone()
        assert consumed is not None
        assert consumed["obligation_id"] == oid
    finally:
        conn.close()
    assert _obligation(stack, oid)["status"] == "DONE"
    assert _case(stack, case_id)["status"] == "COMPLETED"
    # 同一读回证据不得再用于另一条责任的 DONE 释放
    oid2, later2 = _unknown_with_snapshot(
        stack, account, _SnapRevoker())
    conn = _conn(stack)
    try:
        with pytest.raises(ValueError):
            sf.release_revocation_unknown(
                conn, oid2, operator_id="ops-1", resolution="DONE",
                now=later2, expected_executor="exec-lost",
                revocation_evidence_ref="readback-case-1")
    finally:
        conn.close()
    assert _obligation(stack, oid2)["status"] == "UNKNOWN"


# ---------------- M-04-R1-R1-R1：覆盖关案范围核验 ----------------

def _insert_obligation(conn, oid, account_id, token_id, epoch, gen,
                         status, detail=None, attempts=0,
                         created_at=None):
    ts = created_at or utc_iso(_now())
    conn.execute(
        "INSERT INTO password_reset_revocations (id, account_id, "
        "token_id, ownership_epoch, credential_generation, status, "
        "detail_json, attempts, created_at, updated_at) VALUES "
        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (oid, account_id, token_id, epoch, gen, status,
         json.dumps(detail) if detail is not None else None,
         attempts, ts, ts),
    )


def _insert_case(conn, case_id, account_id, token_id, epoch):
    ts = utc_iso(_now())
    conn.execute(
        "INSERT INTO recovery_cases (case_id, account_id, "
        "ownership_epoch, contact_email, evidence_types, token_id, "
        "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, "
        "?, 'AWAITING_REVOCATION', ?, ?)",
        (case_id, account_id, epoch, "kin@example.net",
         '["passport"]', token_id, ts, ts),
    )


def _covered_setup(stack, account, *, old_detail, covering_detail,
                   covering_status="DONE", covering_attempts=1,
                   covering_gen=2, old_gen=1,
                   covering_account=None, covering_created=None):
    conn = _conn(stack)
    try:
        _insert_obligation(
            conn, "ob-old", account["id"], "tok-old", 1, old_gen,
            "SUPERSEDED", detail=old_detail)
        _insert_case(conn, "case-1", account["id"], "tok-old", 1)
        _insert_obligation(
            conn, "ob-new",
            covering_account or account["id"], "tok-new", 1,
            covering_gen, covering_status, detail=covering_detail,
            attempts=covering_attempts,
            created_at=covering_created
            or utc_iso(_now() + timedelta(minutes=1)))
        conn.commit()
    finally:
        conn.close()


def _covered_call(stack, account_id, covering_id="ob-new"):
    conn = _conn(stack)
    try:
        with immediate(conn):
            return recovery_mod.complete_covered_cases_in_txn(
                conn, account_id=account_id,
                covered_by_obligation_id=covering_id, now=_now())
    finally:
        conn.close()


def _case_status(stack, case_id="case-1"):
    conn = _conn(stack)
    try:
        return recovery_mod.get_case(conn, case_id)
    finally:
        conn.close()


def test_covered_rejected_when_covering_not_done(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account, old_detail={"secondary_keys": ["1", "2"]},
        covering_detail=None, covering_status="FAILED")
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_covered_rejected_when_covering_other_account(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    other_order = _purchase(stack, name="ume2")
    _pay_and_provision(stack, other_order["order_no"])
    conn = _conn(stack)
    try:
        other = dict(conn.execute(
            "SELECT * FROM mail_accounts WHERE "
            "normalized_address='ume2'").fetchone())
    finally:
        conn.close()
    _covered_setup(
        stack, account, old_detail={"secondary_keys": ["1", "2"]},
        covering_detail=None,
        covering_account=other["id"])
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_covered_rejected_gpt_counterexample(tmp_path):
    """GPT 反例：旧责任范围 {1,2}、新责任受限只删 {3}——不得关案。"""
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account,
        old_detail={"secondary_keys": ["1", "2"]},
        covering_detail={"secondary_keys": ["3"],
                         "secondary_deletion_verified": True},
        covering_attempts=2)
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_covered_closes_when_scope_is_superset(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account,
        old_detail={"secondary_keys": ["1", "2"]},
        covering_detail={"secondary_keys": ["1", "2", "3"],
                         "secondary_deletion_verified": True},
        covering_attempts=2)
    assert _covered_call(stack, account["id"]) == 1
    case = _case_status(stack)
    assert case["status"] == "COMPLETED"
    result = json.loads(case["session_revocation_result"])
    assert result["status"] == "DONE"
    assert result["covered_by_obligation"] == "ob-new"


def test_covered_rejected_on_generation_regression(tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account, old_detail=None, covering_detail=None,
        covering_gen=1, old_gen=2)
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_covered_rejected_when_old_scope_unrecorded_and_restricted(
        tmp_path):
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account,
        old_detail={"superseded_reason": "credential_generation_changed"},
        covering_detail={"secondary_keys": ["1", "2", "3"],
                         "secondary_deletion_verified": True},
        covering_attempts=2)
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"


def test_covered_closes_with_unfiltered_full_done(tmp_path):
    """无键枚举的全量撤销 DONE（detail 无快照）覆盖旧范围。"""
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account,
        old_detail={"superseded_reason": "credential_generation_changed"},
        covering_detail={"secondary_credentials_revoked": 2,
                         "secondary_deletion_verified": True,
                         "login_check": "NOT_RUN"},
        covering_attempts=1)
    assert _covered_call(stack, account["id"]) == 1
    assert _case_status(stack)["status"] == "COMPLETED"


def test_covered_rejected_for_manual_done_without_snapshot(tmp_path):
    """人工核实 DONE 的覆盖范围只能以其落盘快照为据：无快照
    时不得据此关闭他人案件。"""
    stack = _make_stack(tmp_path, None)
    account = _provisioned(stack)
    _covered_setup(
        stack, account,
        old_detail={"secondary_keys": ["1"]},
        covering_detail={"release": {"resolution": "DONE"}},
        covering_attempts=1)
    assert _covered_call(stack, account["id"]) == 0
    assert _case_status(stack)["status"] == "AWAITING_REVOCATION"
