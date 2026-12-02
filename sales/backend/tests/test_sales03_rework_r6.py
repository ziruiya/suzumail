"""SALES-03 返工 R6（GPT R5 裁决唯一残余 M-07-R1-R1-R1-R1，方案 A）。

关闭断言：A 已通过最终栅栏但仍可能发出请求、被超时回收后，即使
查单返回 not_found，B 也不得再次发起 mapi（只许查单）；取得旧
执行者终止/隔离证明、经 release_resubmit_guard 解除保护后，才
允许同号重提，且执行代次全链保护不回归。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from sales_api import db as db_mod, payments
from sales_api.payments import CilipayClient, PaymentConfig

from conftest import NOW
from payment_fixtures import KEY, PID, FakeGateway, make_unpaid_order

CONFIG = PaymentConfig(pid=PID, key=KEY)


def client(fake) -> CilipayClient:
    return CilipayClient(CONFIG, transport=fake)


def _age_submitting(conn, attempt_id: str, minutes: int = 30) -> None:
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=minutes)).isoformat(), attempt_id))


def _guarded_attempt(conn) -> tuple[str, dict, int]:
    """制造带保护的尝试：A 领取执行权并通过栅栏，但停顿在真正
    发出 mapi 之前；超时后被回收，尝试回 UNKNOWN 且带保护。
    返回 (order_no, attempt, gen_a)。"""
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with db_mod.immediate(conn):
        gen_a = payments._claim_submit_execution(conn, a1["id"], "CREATED", NOW)
    assert gen_a is not None and gen_a >= 1
    # A 已通过最终栅栏——此后任何时刻都可能真正发出 mapi
    assert payments._submit_execution_fence(conn, a1["id"], gen_a)
    _age_submitting(conn, a1["id"])
    assert payments.recover_stale_submitting(conn, NOW) == 1
    guarded = payments.get_attempt(conn, a1["id"])
    assert guarded is not None
    assert guarded["attempt_status"] == "UNKNOWN"
    assert guarded["resubmit_guard"] == 1
    return order_no, guarded, gen_a


def test_m07r4_guard_blocks_resubmit_until_proof_release(conn):
    """核心关闭断言：无证明时 B 只能查单、不得同号重提；附证明
    解除后 B 可重提且恰一次 mapi、同号不变。"""
    _order_no, guarded, _gen_a = _guarded_attempt(conn)
    attempt_id = guarded["id"]
    fake = FakeGateway()
    # B 尝试重提：查单 not_found 也不得发起 mapi，保持 UNKNOWN
    blocked = payments.submit_attempt(conn, client(fake), attempt_id, NOW)
    assert blocked["attempt_status"] == "UNKNOWN"
    assert blocked["resubmit_guard"] == 1
    assert fake.mapi_calls == []
    assert len(fake.query_calls) == 1  # 只许查单——查单确实发生了
    # 领取原语兜底：带保护的 UNKNOWN 尝试不得被任何路径领取
    with db_mod.immediate(conn):
        assert payments._claim_submit_execution(
            conn, attempt_id, "UNKNOWN", NOW) is None
    # 空白证明解除无效，保护仍在
    with pytest.raises(ValueError):
        payments.release_resubmit_guard(
            conn, attempt_id, operator_id="operator:ops",
            executor_termination_evidence_ref="  ", now=NOW)
    assert payments.get_attempt(conn, attempt_id)["resubmit_guard"] == 1
    # 附旧执行者终止证明解除：证明落账可查
    released = payments.release_resubmit_guard(
        conn, attempt_id, operator_id="operator:ops",
        executor_termination_evidence_ref="ops-kill-record-worker-A",
        now=NOW)
    assert released["resubmit_guard"] == 0
    assert released["resubmit_guard_evidence_ref"] == (
        "ops-kill-record-worker-A")
    assert released["resubmit_guard_released_by"] == "operator:ops"
    assert released["resubmit_guard_released_at"] is not None
    # B 重提成功：恰一次 mapi、复用同一 out_trade_no
    done = payments.submit_attempt(conn, client(fake), attempt_id, NOW)
    assert done["attempt_status"] == "SUBMITTED"
    assert len(fake.mapi_calls) == 1
    assert done["out_trade_no"] == guarded["out_trade_no"]


def test_m07r4_inline_stale_reclaim_also_guarded(conn):
    """submit_attempt 入口的内联超时回收同样置保护：同一调用内
    收敛回 UNKNOWN 后走查单路径，not_found 也不得当场重提。"""
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET attempt_status='SUBMITTING', "
            "updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=30)).isoformat(), a1["id"]))
    fake = FakeGateway()
    result = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert result["attempt_status"] == "UNKNOWN"
    assert result["resubmit_guard"] == 1
    assert fake.mapi_calls == []


def test_m07r4_guarded_attempt_still_processes_paid_query(conn):
    """保护只挡重提、不挡对账：带保护的尝试查单见已付时，资金
    事件照常处理落账（保护不吞真实收款）。"""
    _order_no, guarded, _gen_a = _guarded_attempt(conn)
    fake = FakeGateway()
    fake.orders[guarded["out_trade_no"]] = {
        "status": 1, "trade_no": "T-G-1", "money": "9.90",
    }
    result = payments.submit_attempt(
        conn, client(fake), guarded["id"], NOW)
    assert result["attempt_status"] == "PAID"
    assert fake.mapi_calls == []


def test_m07r4_release_requires_guard_and_proof(conn):
    """解除原语前置条件：未带保护的尝试、不存在的尝试、无证明
    均拒绝，且拒绝不改变任何状态。"""
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with pytest.raises(ValueError):
        payments.release_resubmit_guard(
            conn, a1["id"], operator_id="operator:ops",
            executor_termination_evidence_ref="ops-kill-record-x", now=NOW)
    with pytest.raises(ValueError):
        payments.release_resubmit_guard(
            conn, "nonexistent-attempt-id", operator_id="operator:ops",
            executor_termination_evidence_ref="ops-kill-record-x", now=NOW)
    with pytest.raises(ValueError):
        payments.release_resubmit_guard(
            conn, a1["id"], operator_id="operator:ops",
            executor_termination_evidence_ref=None, now=NOW)
    fresh = payments.get_attempt(conn, a1["id"])
    assert fresh["attempt_status"] == "CREATED"
    assert fresh["resubmit_guard"] == 0


def test_m07r4_generation_protection_not_regressed(conn):
    """解除保护并由 B 重提成功后，A 的旧代次栅栏仍失效，最终
    状态保持 B 的下单结果——代次全链保护不因方案 A 回归。"""
    _order_no, guarded, gen_a = _guarded_attempt(conn)
    attempt_id = guarded["id"]
    payments.release_resubmit_guard(
        conn, attempt_id, operator_id="operator:ops",
        executor_termination_evidence_ref="ops-kill-record-worker-A",
        now=NOW)
    fake = FakeGateway()
    done = payments.submit_attempt(conn, client(fake), attempt_id, NOW)
    assert done["attempt_status"] == "SUBMITTED"
    assert not payments._submit_execution_fence(conn, attempt_id, gen_a)
    final = payments.get_attempt(conn, attempt_id)
    assert final["attempt_status"] == "SUBMITTED"
    assert final["gateway_trade_no"] == done["gateway_trade_no"]
    assert int(final["submit_generation"]) > gen_a
