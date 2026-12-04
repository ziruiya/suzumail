"""SALES-07-D/E：运营接口（阈值/提额/人工退款台账）＋备份恢复防复活。"""

from __future__ import annotations

import pytest

from sales_api import backup, ops_admin, orders as orders_mod, telegram_notify
from sales_api.db import immediate, utc_iso

from conftest import NOW
from payment_fixtures import KEY, PID, make_unpaid_order, signed_notify
from sales_api.payments import PaymentConfig, handle_notify

CONFIG = PaymentConfig(pid=PID, key=KEY)


def make_paid_order(conn, name="opsorder"):
    """真实回调链造已付款订单（与 test_sales07_telegram_chain 同口径）。"""
    order_no = make_unpaid_order(conn, address=name)
    body, outcome = handle_notify(
        conn, CONFIG,
        signed_notify(order_no, trade_no=f"20261202{name}",
                      money="9.90"),
        NOW,
    )
    assert body == "success" and outcome.disposition == "APPLIED"
    return None, order_no


# ------------------------------------------------------------ 阈值

def test_threshold_change_with_audit(conn):
    assert ops_admin.get_thresholds(conn)["risk_availability_per_minute"] == 60
    out = ops_admin.set_threshold(
        conn, "risk_availability_per_minute", 120, actor="operator:root",
        now=NOW)
    assert out == {"key": "risk_availability_per_minute", "old": 60, "new": 120}
    assert ops_admin.get_thresholds(conn)["risk_availability_per_minute"] == 120
    row = conn.execute(
        "SELECT * FROM audit_events WHERE event_type="
        "'RISK_THRESHOLD_CHANGED'").fetchone()
    assert row["actor"] == "operator:root"
    assert '"old": 60' in row["detail_json"]
    assert '"new": 120' in row["detail_json"]
    with pytest.raises(ValueError):
        ops_admin.set_threshold(conn, "risk_nope", 5, actor="o", now=NOW)
    with pytest.raises(ValueError):
        ops_admin.set_threshold(conn, "risk_availability_per_minute", 0,
                                actor="o", now=NOW)


def test_quota_grant(conn):
    # 直接内联造账户（不依赖 emulator：本组用例不打远端）
    from sales_api import verification

    customer = verification.create_customer(conn, NOW)
    order_no = orders_mod.create_order(
        conn, customer_id=customer, normalized_address="quota1",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="quota-1", now=NOW)
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, quota_bytes, "
            "ownership_epoch, sending_tier, status, created_at, "
            "updated_at) VALUES ('acct-quota1', 'quota1', 'p-quota1', "
            "?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
            (customer, order_no, utc_iso(NOW), utc_iso(NOW)))
    from test_provisioning import FakeDisk, make_inputs

    out = ops_admin.register_quota_grant(
        conn, "acct-quota1", 5000, actor="operator:root", reason="客诉补偿",
        now=NOW, disk=FakeDisk(), inputs=make_inputs())
    assert out["quota_bytes"] == 6000
    row = conn.execute(
        "SELECT * FROM audit_events WHERE event_type='QUOTA_GRANTED'"
    ).fetchone()
    assert row is not None and '"new": 6000' in row["detail_json"]
    with pytest.raises(ValueError):
        ops_admin.register_quota_grant(
            conn, "acct-missing", 1, actor="o", reason="x", now=NOW)


# ------------------------------------------------------------ 人工退款台账

def test_manual_refund_ledger_converges_and_notifies(conn):
    _order, order_no = make_paid_order(conn)
    out = ops_admin.register_manual_refund(
        conn, order_no, actor="operator:root",
        external_ref="xunhu-backoffice-20261204-001", amount_minor=990,
        reason_category="SERVICE_FAULT", now=NOW)
    assert out["refund_status"] == "SUCCEEDED"
    order = orders_mod.get_order(conn, order_no)
    assert order["payment_status"] == "REFUNDED"
    # 台账三件：退款行＋裁决记录＋运营登记审计
    adjudications = conn.execute(
        "SELECT * FROM refund_adjudications WHERE refund_id=?",
        (out["id"],)).fetchall()
    assert len(adjudications) == 1
    audit = conn.execute(
        "SELECT * FROM audit_events WHERE event_type="
        "'MANUAL_REFUND_REGISTERED' AND subject_ref=?", (order_no,)
    ).fetchone()
    assert audit is not None
    assert "xunhu-backoffice-20261204-001" in audit["detail_json"]
    # E4 随收敛入队（人工退款与网关退款同口径）
    rows = conn.execute(
        "SELECT payload_json FROM notification_outbox WHERE "
        "kind='OPS_TELEGRAM'").fetchall()
    events = [telegram_notify.json.loads(r["payload_json"])["event"]
              for r in rows]
    assert "REFUNDED" in events


def test_manual_refund_requires_evidence_and_valid_category(conn):
    _order, order_no = make_paid_order(conn)
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order_no, actor="o", external_ref="  ",
            amount_minor=990, reason_category="SERVICE_FAULT", now=NOW)
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, order_no, actor="o", external_ref="ref-1",
            amount_minor=990, reason_category="NO_REASON", now=NOW)
    with pytest.raises(ValueError):
        ops_admin.register_manual_refund(
            conn, "SMMISSING", actor="o", external_ref="ref-1",
            amount_minor=990, reason_category="SERVICE_FAULT", now=NOW)


# ------------------------------------------------------------ 备份恢复

def test_snapshot_and_restore_verification(conn, tmp_path):
    _order, order_no = make_paid_order(conn)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    dest = tmp_path / "snap.db"
    manifest = backup.create_snapshot(db_path, dest)
    assert manifest["ledger"]["orders"]["rows"] >= 1
    assert backup.verify_snapshot_file(dest)
    restored = backup.connect(str(dest))
    try:
        # R3 / M-05-R1：权威记录无条件必查——先按部署口径初始化
        # 合法空账本（恢复库同目录默认路径），未初始化则 fail-closed。
        result = backup.verify_restore(restored, manifest["ledger"])
        assert not result["ok"] and result["authority_error"]
        backup.initialize_authority(tmp_path / "deletion-authority.db")
        result = backup.verify_restore(restored, manifest["ledger"])
        assert result["ok"], result
        assert result["resurrections"] == []
    finally:
        restored.close()


def test_resurrection_detection(conn):
    from sales_api import verification

    customer = verification.create_customer(conn, NOW)
    order_no = orders_mod.create_order(
        conn, customer_id=customer, normalized_address="ghost",
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=1000,
        idempotency_key="ghost-1", now=NOW)
    with immediate(conn):
        conn.execute(
            "INSERT INTO mail_accounts (id, normalized_address, "
            "stalwart_principal_id, customer_id, order_id, quota_bytes, "
            "ownership_epoch, sending_tier, status, created_at, "
            "updated_at) VALUES ('acct-ghost', 'ghost', 'p-ghost', ?, "
            "?, 1000, 1, 'L1', 'ACTIVE', ?, ?)",
            (customer, order_no, utc_iso(NOW), utc_iso(NOW)))
        conn.execute(
            "INSERT INTO tombstones (id, normalized_address, "
            "former_account_id, former_principal_id, ownership_epoch, "
            "deleted_at, reason_code, reuse_allowed, purged_at, "
            "purge_verified_at, release_approved_at, deletion_case_id, "
            "operator) VALUES ('tb-1', 'ghost', 'acct-ghost', "
            "'p-ghost', 1, ?, 'EXPIRED_UNRENEWED', 1, ?, ?, NULL, "
            "NULL, 'test')", (utc_iso(NOW), utc_iso(NOW), utc_iso(NOW)))
    violations = backup.find_resurrections(conn)
    assert len(violations) == 1
    assert violations[0]["kind"] == "TOMBSTONED_ACCOUNT_ACTIVE"
    result = backup.verify_restore(conn)
    assert not result["ok"]
