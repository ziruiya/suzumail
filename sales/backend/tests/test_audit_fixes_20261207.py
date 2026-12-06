"""GPT 全审 A 组修复批（2026-12-07）定向回归。

覆盖：M2-5（生产 worker 补调 run_due_renewals）、M2-6（worker
撤销器透传凭据快照保护）、M1-28（R2_SUSPENDED 修复 op 可裁决）、
M1-12（库存同步迟到失败不毒化新快照）、M1-14（限制同步 NOOP 前
远端抽验）、M1-34（恢复邮箱限购按规范化邮箱聚合）、M1-38（恢复
验证冷却按邮箱全局）、M6-5（横幅重发应答回传权威后继句柄）。
"""

from __future__ import annotations

import importlib.util
import os
from datetime import timedelta
from pathlib import Path

import pytest

from sales_api import (
    enforcement,
    inventory,
    lifecycle,
    orders,
    remote_ops,
    risk,
    storefront as sf,
    verification,
)
from sales_api.db import immediate, parse_iso, utc_iso

from conftest import NOW
from jmap_emulator import JmapEmulator, make_client
from test_inventory import FailingSource, FakeSource
from test_sales06_lifecycle import ADDRESS, active  # noqa: F401  (fixture)
from test_sales06_rework_r6 import _suspended, _termination_record
from test_sales07_r3 import _account, _acct_dict, _disabled

DOMAIN = "nopei.com"


# ---------------------------------------------------------------- M2-5/6

def _load_worker_main(monkeypatch):
    backend_dir = Path(__file__).resolve().parent.parent
    monkeypatch.setenv("SALES_BACKEND_DIR", str(backend_dir))
    monkeypatch.delenv("SUZUMAIL_TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SUZUMAIL_TG_OWNER_CHAT_ID", raising=False)
    spec = importlib.util.spec_from_file_location(
        "worker_main_under_test", backend_dir.parent / "deploy" / "worker_main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_m2_5_m2_6_worker_assembly(conn, tmp_path, monkeypatch):
    worker = _load_worker_main(monkeypatch)
    calls: list[str] = []
    captured: dict = {}

    monkeypatch.setattr(
        worker.verification, "dispatch_outbox",
        lambda c, sender, kinds=None: calls.append("mail") or 0)
    monkeypatch.setattr(
        worker.inventory, "sync_inventory",
        lambda c, source, now: calls.append("inventory"))
    monkeypatch.setattr(
        worker.provisioning, "run_due_jobs",
        lambda c, client, wid, now, domain=None: calls.append("provisioning"))
    monkeypatch.setattr(
        worker.lifecycle, "run_due_renewals",
        lambda c, client, wid, now, domain=None: calls.append("renewals") or 0)
    monkeypatch.setattr(
        worker.lifecycle, "run_lifecycle",
        lambda c, client, now, domain=None: calls.append("lifecycle") or {})
    def _capture_revocations(c, revoker, now):
        calls.append("revocations")
        captured["revoker"] = revoker
        return []
    monkeypatch.setattr(
        worker.storefront, "run_pending_revocations", _capture_revocations)
    import sales_api.app as app_mod
    monkeypatch.setattr(app_mod, "payment_config_from_env", lambda: None)

    db_path = tmp_path / "worker.db"
    from sales_api.db import connect, migrate
    c = connect(db_path)
    migrate(c)
    c.close()

    worker._tick(db_path, object())

    # M2-5：续费履约必须在 tick 内、且序位与已签收装配一致
    # （开通 → 续费 → 生命周期）。邮件按 kind 多次分发，折叠后比序。
    stages = list(dict.fromkeys(calls))
    assert stages == [
        "mail", "inventory", "provisioning", "renewals", "lifecycle",
        "revocations",
    ]
    # M2-6：交给撤销义务执行的必须是带快照保护属性的默认 revoker
    # 本体，不是丢属性的包装函数。
    revoker = captured["revoker"]
    assert callable(getattr(revoker, "list_secondary_keys", None))
    assert getattr(revoker, "supports_key_filter", None) is True


# ---------------------------------------------------------------- M1-28

def test_m1_28_suspended_repair_op_resolvable_applied(conn, active):
    emulator, client, account = active
    now = _suspended(conn, active)
    sub = lifecycle._latest_subscription(conn, account["id"])
    assert sub["lifecycle_status"] == "SUSPENDED"
    # 与 run_lifecycle 修复分支逐字相同的申领：ref 后缀
    # R2_SUSPENDED、target SUSPENDED。远端写已落地，执行者消失
    # → op 落 UNKNOWN。
    op, outcome = lifecycle._claim_restriction_op(
        conn, client, account, sub, "LIFECYCLE_ADVANCE",
        f"{sub['id']}:R2_SUSPENDED", "lifecycle", now, ADDRESS, "SUSPENDED",
    )
    assert outcome == "READY"
    remote_ops.update(conn, op, "UNKNOWN", now)
    op = remote_ops.get_op(conn, op["id"])
    record_id = _termination_record(conn, op, now)
    result = lifecycle.resolve_remote_op(
        conn, client, op["id"], operator="ops-lead",
        executor=op["executor"], execution_epoch=op["execution_epoch"],
        evidence={"terminal_state": "APPLIED",
                  "termination_record_id": record_id},
        now=now, domain=DOMAIN,
    )
    # 修复前：ref_target(R2_SUSPENDED) != target(SUSPENDED) 恒成立
    # → STATE_CHANGED 永久拒绝。修复后：证据＋读回双验通过并收敛。
    assert result["ok"], result
    assert remote_ops.pending(conn, account["id"]) is None


# ---------------------------------------------------------------- M1-12

def test_m1_12_late_failure_does_not_poison_newer_success(conn):
    t0 = NOW
    t1 = NOW + timedelta(minutes=5)
    t2 = NOW + timedelta(minutes=6)
    ok = inventory.sync_inventory(
        conn,
        FakeSource([inventory.OccupiedEntry("boss", "account", "stalwart:account")]),
        t1,
    )
    assert ok.ok
    # 同步 A 在 t0 开始、t2 才失败；其间 B 已在 t1 成功落库。
    late = inventory.sync_inventory(conn, FailingSource(), t2, started_at=t0)
    assert late.error == "superseded"
    state = conn.execute(
        "SELECT * FROM inventory_sync_state WHERE id=1").fetchone()
    assert state["last_attempt_ok"] == 1
    assert parse_iso(state["last_successful_sync_at"]) == t1
    # 对照：非迟到的真实失败照旧毒化新鲜度（M-04-R1 口径不变）。
    real = inventory.sync_inventory(
        conn, FailingSource(), t2, started_at=t2)
    assert real.error != "superseded"
    state = conn.execute(
        "SELECT * FROM inventory_sync_state WHERE id=1").fetchone()
    assert state["last_attempt_ok"] == 0


# ---------------------------------------------------------------- M1-14

@pytest.fixture()
def stack(conn):
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    return {"conn": conn, "emulator": emulator,
            "client": make_client(emulator)}


def test_m1_14_noop_requires_remote_enforcement(stack):
    conn = stack["conn"]
    aid, pid = _account(stack, "noopchk")
    account = _acct_dict(conn, aid)
    client = stack["client"]
    out = enforcement.apply_source_restrictions(
        conn, client, account, enforcement.SOURCE_TIER,
        {"emailSend"}, False, NOW, executor="fix-batch")
    assert out == "APPLIED"
    assert _disabled(stack, pid) == {"emailSend"}
    # 远端未漂移：marks 与期望一致且抽验通过 → NOOP。
    out = enforcement.apply_source_restrictions(
        conn, client, account, enforcement.SOURCE_TIER,
        {"emailSend"}, False, NOW, executor="fix-batch")
    assert out == "NOOP"
    # 管理员直改服务器撤掉限制：本地 marks 仍显示已施加。修复前
    # 恒 NOOP 永不纠偏；修复后抽验发现漂移 → 走完整路径重施加。
    remote = client.get_account(pid)
    perms = dict(remote.get("permissions") or {})
    perms["disabledPermissions"] = {}
    client.set_account_permissions(pid, perms)
    assert _disabled(stack, pid) == set()
    out = enforcement.apply_source_restrictions(
        conn, client, account, enforcement.SOURCE_TIER,
        {"emailSend"}, False, NOW, executor="fix-batch")
    assert out != "NOOP"
    assert _disabled(stack, pid) == {"emailSend"}


# ---------------------------------------------------------------- M1-34

def _insert_account(conn, account_id, name, customer, order_no, identity_id):
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, "
            "recovery_identity_id, quota_bytes, ownership_epoch, "
            "sending_tier, status, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
            (account_id, name, f"principal-{name}", customer, order_no,
             identity_id, utc_iso(NOW), utc_iso(NOW)))


def test_m1_34_cap_aggregates_by_normalized_email(conn):
    # 同一邮箱在两个 customer（＝两个会话）下是两个 identity 行。
    cust_a = verification.create_customer(conn, NOW)
    ident_a = verification.get_or_create_identity(
        conn, cust_a, "shared@example.com", NOW)
    cust_b = verification.create_customer(conn, NOW)
    ident_b = verification.get_or_create_identity(
        conn, cust_b, "shared@example.com", NOW)
    assert ident_a["id"] != ident_b["id"]
    # A 名下 2 个、B 名下 2 个已开通账户：按 id 口径任一边都只有
    # 2（<5 放行）；按邮箱口径合计 4。
    for i, (cust, ident) in enumerate(
            [(cust_a, ident_a)] * 2 + [(cust_b, ident_b)] * 2):
        order_no = orders.create_order(
            conn, customer_id=cust, normalized_address=f"m34-{i}",
            plan_code="mail20", plan_version=1, duration_months=1,
            amount_minor=990, currency="CNY", quota_bytes=1000,
            idempotency_key=f"m34-{i}", recovery_identity_id=ident["id"],
            now=NOW)
        # 已结清口径（同既有上限用例）：订单标 PAID+COMPLETED，
        # 只数「账户」维度本身，避免未付款预留维度叠加计数。
        with immediate(conn):
            conn.execute(
                "UPDATE orders SET payment_status='PAID', "
                "fulfillment_status='COMPLETED' WHERE order_no=?",
                (order_no,))
        _insert_account(conn, f"acct-m34-{i}", f"m34-{i}", cust,
                        order_no, ident["id"])
    assert risk.count_recovery_accounts(conn, ident_a["id"], NOW) == 4
    assert risk.count_recovery_accounts(conn, ident_b["id"], NOW) == 4
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=ident_a["id"], now=NOW)
    assert out.allowed  # 4 < 5
    # 第 5 个（挂在 B 名下的已付款待开通订单）使邮箱口径触顶，
    # 从 A 侧判定也必须拒绝——修复前 A 侧只数到 3、放行。
    order_no = orders.create_order(
        conn, customer_id=cust_b, normalized_address="m34-pending",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="m34-pending", recovery_identity_id=ident_b["id"],
        now=NOW)
    with immediate(conn):
        conn.execute(
            "UPDATE orders SET payment_status='PAID', "
            "fulfillment_status='PROVISIONING' WHERE order_no=?",
            (order_no,))
    assert risk.count_recovery_accounts(conn, ident_a["id"], NOW) == 5
    out = risk.admit(conn, "create_order",
                     recovery_identity_id=ident_a["id"], now=NOW)
    assert not out.allowed and out.reason == "RECOVERY_ACCOUNT_LIMIT"


# ---------------------------------------------------------------- M1-38

def test_m1_38_cooldown_is_global_per_email(conn):
    cust_a = verification.create_customer(conn, NOW)
    ident_a = verification.get_or_create_identity(
        conn, cust_a, "cool@example.com", NOW)
    cust_b = verification.create_customer(conn, NOW)
    ident_b = verification.get_or_create_identity(
        conn, cust_b, "cool@example.com", NOW)
    verification.start_verification(conn, ident_a["id"], NOW)
    # 30 秒后换会话（identity B、同邮箱）重发：修复前按 identity
    # 冷却直接放行；修复后按邮箱全局冷却拒绝。
    with pytest.raises(verification.CooldownError):
        verification.start_verification(
            conn, ident_b["id"], NOW + timedelta(seconds=30))
    # 61 秒后两边都恢复可发（冷却口径本身不变）。
    verification.start_verification(
        conn, ident_b["id"], NOW + timedelta(seconds=61))


# ---------------------------------------------------------------- M6-5

def test_m6_5_resend_returns_authoritative_successor_marker(conn):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "banner@example.com", NOW)
    verification.start_verification(conn, identity["id"], NOW)
    first_marker = verification.latest_marker_id(conn, identity["id"])
    assert first_marker
    later = NOW + timedelta(seconds=61)
    out = sf.resend_recovery_confirmation(conn, first_marker, later)
    assert out["state"] == "pending"
    successor = verification.latest_marker_id(conn, identity["id"])
    assert successor and successor != first_marker
    # 应答必须回传权威后继句柄，横幅不再靠邮箱轮询猜测。
    assert out["marker_id"] == successor
