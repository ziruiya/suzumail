"""SALES-08 R4 (M-03 收尾) 专项验证：TIER_SYNC 读回后的租约收尾校验。

R3 裁决指出唯一尾巴：sync_account_tier 的最后一次租约检查在远端
读回**之前**——读回本身也是一次远端调用，租约在读回期间过期时，
旧行为仍会写 DONE。本文件取证：读回期间租约过期 → 执行权丢失
（WAIT、op 不落 DONE）；其后对账＋人工裁定仍可正常收敛 DONE。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from sales_api import lifecycle, remote_ops, sending_tier

from test_sales08_r2 import _account, _tier_ops
from test_sales08_r3 import _resolve


@pytest.fixture()
def stack(conn):
    from jmap_emulator import JmapEmulator, make_client

    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def test_tier_sync_lease_expires_during_readback(stack, monkeypatch):
    """读回期间租约过期：读回前的检查通过（写很快），读回耗时越过
    租约后，收尾校验必须判执行权丢失——sync 返回 WAIT、op 不落
    DONE；写其实已落地，对账停 MANUAL、裁定 APPLIED 收敛 DONE。"""
    conn, client = stack["conn"], stack["client"]
    aid, pid, row = _account(stack, "slowrb1", tier="L2")
    monkeypatch.setattr(remote_ops, "LEASE_SECONDS", 1)
    original_check = lifecycle._check_principal
    calls = {"n": 0}

    def slow_readback(client_, principal_id, address):
        calls["n"] += 1
        if calls["n"] == 2:  # 第二次是写后读回：让它越过租约
            time.sleep(1.3)
        return original_check(client_, principal_id, address)

    monkeypatch.setattr(lifecycle, "_check_principal", slow_readback)
    real_now = datetime.now(timezone.utc)
    out = sending_tier.sync_account_tier(conn, client, row, real_now)
    assert out == "WAIT"  # 读回期间执行权丢失，不得落 DONE
    op = _tier_ops(conn, aid)[-1]
    assert op["state"] == "RUNNING"  # op 未被失去执行权的执行者关闭
    # 写其实落地了：对账观测目标态 → MANUAL → 裁定收敛 DONE
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    assert sending_tier.reconcile_tier_op(
        conn, client, op, datetime.now(timezone.utc)) == "MANUAL"
    op = conn.execute(
        "SELECT * FROM account_remote_ops WHERE id=?",
        (op["id"],)).fetchone()
    result, _ = _resolve(conn, client, op, "APPLIED")
    assert result["ok"] is True and result["state"] == "DONE"
