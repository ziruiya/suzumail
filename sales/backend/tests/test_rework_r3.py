"""R3 返工验收（GPT R3 裁决的封顶清单 M-02/M-03/M-07-R1-R1 定向反例）。"""

from __future__ import annotations

import pytest

from sales_api import capacity, claims
from sales_api.db import immediate

from conftest import NOW, fresh_empty_sync
from test_capacity import DISK, make_inputs


# ---- M-02-R1-R1：直接创建锁的阶段归属不变量 ----

def test_create_claim_phase_ownership_invariants(conn):
    fresh_empty_sync(conn)
    # 正式锁无订单：拒绝（否则形成无人可认领的永久阻塞锁）
    with pytest.raises(ValueError):
        claims.create_claim(conn, "noorder-name", NOW, phase="CHECKOUT")
    # 预锁无会话：拒绝
    with pytest.raises(ValueError):
        claims.create_claim(conn, "nosession", NOW, phase="PRE_CHECKOUT")
    # 预锁携带支付订单：拒绝
    with pytest.raises(ValueError):
        claims.create_claim(
            conn, "prewithorder", NOW, phase="PRE_CHECKOUT",
            checkout_session_id="sess-1", order_id="SM-BAD",
        )
    # 合法路径仍可用
    assert claims.create_claim(conn, "okname", NOW, order_id="SM-OK").ok
    assert claims.create_claim(
        conn, "okpre", NOW, phase="PRE_CHECKOUT", checkout_session_id="sess-2"
    ).ok


# ---- M-03-R1-R1：内部原语事务约束＋嵌套异常 rollback-only ----

def test_insert_reservation_outside_txn_refused(conn):
    with pytest.raises(RuntimeError):
        capacity._insert_reservation(conn, "rawname", 1_000, NOW)
    assert capacity.active_reserved_quota(conn) == 0  # 未落库


def test_nested_exception_marks_rollback_only(conn):
    # 内层写入后抛错、外层吞掉异常：整体仍须回滚并显式报错，不得部分提交
    with pytest.raises(RuntimeError):
        with immediate(conn):
            with immediate(conn):
                capacity._insert_reservation(conn, "nestedname", 1_000, NOW)
            # 内层正常退出不提交（深度归零才提交）——此处制造内层异常：
            try:
                with immediate(conn):
                    capacity._insert_reservation(conn, "nestedname2", 1_000, NOW)
                    raise ValueError("inner failure")
            except ValueError:
                pass  # 外层吞掉内层异常
    assert capacity.active_reserved_quota(conn) == 0
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM capacity_reservations"
    ).fetchone()["n"]
    assert rows == 0


# ---- M-07-R1-R1：交接窗口旧观察不得漏计 ----

def test_handover_window_stale_observation_no_leak(conn):
    res, rid = capacity.admit_and_reserve(
        conn, "winname", 60_000, DISK, make_inputs(), NOW
    )
    assert res.admitted and rid is not None
    assert capacity.mark_paid_capacity(conn, rid, NOW)
    assert capacity.handover_paid_reservation(conn, rid, "acc-1", NOW)
    # 交接后仍使用旧观察（committed=0、无代次信息）：60k 必须仍被计入
    r = capacity.admission_check(conn, 15_000, DISK, make_inputs(), NOW)
    assert not r.admitted and r.reason == capacity.REASON_DISK_THRESHOLD
    # 旧代次（0）的观察同样不得放行
    r = capacity.admission_check(
        conn, 15_000, DISK, make_inputs(committed_generation=0), NOW
    )
    assert not r.admitted
    # 新观察确认代次且 committed 已含 60k：不双计，小额可准入
    r = capacity.admission_check(
        conn, 5_000, DISK,
        make_inputs(committed_quota_bytes=60_000, committed_generation=1), NOW,
    )
    assert r.admitted  # 10k used + 60k committed + 5k = 75k <= 80k
