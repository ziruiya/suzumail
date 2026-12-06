"""SALES-02 GPT R1 返工定向反例（M-01～M-08 关闭断言）。

每条对应 R1 裁决的必修项：执行权互斥与 epoch 栅栏、归属链全绑定、
完成原子性与恢复收敛、同步完整性失败关闭、凭据生命周期、接管核验
强化、Outbox 秘密闭环、JST 自然月。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sales_api import (
    capacity,
    claims,
    credentials,
    orders,
    provisioning,
    verification,
)
from sales_api.db import connect as db_connect
from sales_api.provisioning import _LostExecution
from sales_api.stalwart_client import (
    StalwartClient,
    StalwartMethodError,
)

from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import DOMAIN, QUOTA, make_paid_order

LATER = NOW + timedelta(seconds=31)


def _run(conn, emu, fx, worker="w1", when=NOW):
    return provisioning.run_job(
        conn, make_client(emu), fx["job_id"], worker, when, DOMAIN
    )


def _job(conn, fx):
    return provisioning.get_job(conn, fx["job_id"])


# ---- M-01 执行权互斥与 epoch 栅栏 ----


def test_m01_only_one_worker_claims(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    epoch_a = provisioning._claim_job(conn, fx["job_id"], "wa", NOW)
    assert epoch_a is not None
    # 他人有效租约内不得领取；同一 worker 也不得重复进入
    assert provisioning._claim_job(conn, fx["job_id"], "wb", NOW) is None
    assert provisioning._claim_job(conn, fx["job_id"], "wa", NOW) is None


def test_m01_stale_epoch_writes_rejected(conn):
    fx = make_paid_order(conn)
    epoch_a = provisioning._claim_job(conn, fx["job_id"], "wa", NOW)
    # 租约过期后 wb 接管
    conn.execute(
        "UPDATE provisioning_jobs SET lease_expires_at=? WHERE job_id=?",
        ("2020-01-01T00:00:00+00:00", fx["job_id"]),
    )
    epoch_b = provisioning._claim_job(conn, fx["job_id"], "wb", LATER)
    assert epoch_b is not None and epoch_b != epoch_a
    job = _job(conn, fx)
    with pytest.raises(_LostExecution):
        provisioning._record_step(
            conn, fx["job_id"], "wa", epoch_a, 1, "X", "OK", {}, LATER
        )
    with pytest.raises(_LostExecution):
        provisioning._transition(conn, job, "wa", epoch_a, "FAILED", LATER)
    after = _job(conn, fx)
    assert after["job_status"] == "RUNNING"
    assert after["lease_owner"] == "wb"


def test_m01_step_record_rolls_back_for_stale_epoch(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    epoch = provisioning._claim_job(conn, fx["job_id"], "wb", NOW)
    job = _job(conn, fx)
    order = orders.get_order(conn, fx["order_no"])
    with pytest.raises(_LostExecution):
        provisioning._step_record(
            conn, job, order, DOMAIN, "wa", epoch - 1, "somepid", NOW
        )
    # 整体回滚：无账户行、订单未完成、任务仍在 wb 手里
    assert conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"] == 0
    assert orders.get_order(conn, fx["order_no"])["fulfillment_status"] != "COMPLETED"
    assert _job(conn, fx)["job_status"] == "RUNNING"


# ---- M-02 归属链全绑定 ----


def _expect_manual(conn, emu, fx, code):
    status = _run(conn, emu, fx)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == code
    assert len(emu.accounts) == 0  # 绝不建户


def test_m02_cross_customer_identity_rejected(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    other_customer = verification.create_customer(conn, NOW)
    other_identity = verification.get_or_create_identity(
        conn, other_customer, "other@example.com", NOW
    )
    token = verification.start_verification(conn, other_identity["id"], NOW)
    verification.confirm_verification(conn, token, NOW)
    conn.execute(
        "UPDATE orders SET recovery_identity_id=? WHERE order_no=?",
        (other_identity["id"], fx["order_no"]),
    )
    _expect_manual(conn, emu, fx, "IDENTITY_CUSTOMER_MISMATCH")


def test_m02_reservation_order_mismatch(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    conn.execute(
        "UPDATE capacity_reservations SET order_id='SMffffffffffffffffffffffffffffffff' "
        "WHERE id=?",
        (fx["reservation_id"],),
    )
    _expect_manual(conn, emu, fx, "RESERVATION_ORDER_MISMATCH")


def test_m02_reservation_address_mismatch(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    conn.execute(
        "UPDATE capacity_reservations SET normalized_address='someoneelse' WHERE id=?",
        (fx["reservation_id"],),
    )
    _expect_manual(conn, emu, fx, "RESERVATION_ADDRESS_MISMATCH")


def test_m02_handed_over_to_other_rejected(conn):
    emu = JmapEmulator()
    # 先把另一订单正常开通，得到归属他人的 mail_accounts 行
    fx2 = make_paid_order(conn, address="buyer02")
    assert _run(conn, emu, fx2) == "SUCCEEDED"
    other_account = conn.execute(
        "SELECT id FROM mail_accounts WHERE order_id=?", (fx2["order_no"],)
    ).fetchone()["id"]
    fx = make_paid_order(conn, address="buyer01")
    conn.execute(
        "UPDATE capacity_reservations SET status='HANDED_OVER', "
        "handover_account_id=? WHERE id=?",
        (other_account, fx["reservation_id"]),
    )
    status = _run(conn, emu, fx)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "RESERVATION_HANDED_TO_OTHER"
    assert len(emu.accounts) == 1  # 只有 buyer02 的账户，未给 buyer01 建户


def test_m02_recovery_email_is_target_rejected(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    customer = orders.get_order(conn, fx["order_no"])["customer_id"]
    identity = verification.get_or_create_identity(
        conn, customer, "buyer01@p0.local", NOW
    )
    token = verification.start_verification(conn, identity["id"], NOW)
    verification.confirm_verification(conn, token, NOW)
    conn.execute(
        "UPDATE orders SET recovery_identity_id=? WHERE order_no=?",
        (identity["id"], fx["order_no"]),
    )
    _expect_manual(conn, emu, fx, "RECOVERY_EMAIL_IS_TARGET")


def test_m02_order_type_and_payment_rechecked(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    conn.execute(
        "UPDATE orders SET order_type='RENEWAL' WHERE order_no=?", (fx["order_no"],)
    )
    _expect_manual(conn, emu, fx, "ORDER_TYPE_UNSUPPORTED")

    emu2 = JmapEmulator()
    fx2 = make_paid_order(conn, address="buyer02")
    conn.execute(
        "UPDATE orders SET payment_status='UNPAID' WHERE order_no=?",
        (fx2["order_no"],),
    )
    status = _run(conn, emu2, fx2)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx2)["last_error_code"] == "ORDER_NOT_PAID"
    assert len(emu2.accounts) == 0


# ---- M-03 完成原子性与恢复收敛 ----


def test_m03_concurrent_enqueue_single_job(conn, tmp_path):
    fx = make_paid_order(conn)
    # 退回未入队状态，模拟付款事件并发重复投递
    conn.execute("DELETE FROM provisioning_jobs WHERE order_id=?", (fx["order_no"],))
    results: dict[str, str] = {}
    errors: dict[str, Exception] = {}

    def enqueue(tag):
        c2 = db_connect(tmp_path / "sales-test.db")
        try:
            results[tag] = provisioning.enqueue_provisioning(c2, fx["order_no"], NOW)
        except Exception as exc:  # noqa: BLE001
            errors[tag] = exc
        finally:
            c2.close()

    threads = [threading.Thread(target=enqueue, args=(t,)) for t in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert results["a"] == results["b"]
    rows = conn.execute(
        "SELECT COUNT(*) c FROM provisioning_jobs WHERE order_id=?",
        (fx["order_no"],),
    ).fetchone()
    assert rows["c"] == 1


def test_m03_recovery_converges_already_delivered(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    assert _run(conn, emu, fx) == "SUCCEEDED"
    # 模拟旧实现崩溃形态：权益已提交但任务行未标成功（回退为 PENDING）
    conn.execute(
        "UPDATE provisioning_jobs SET job_status='PENDING', lease_owner=NULL, "
        "lease_expires_at=NULL WHERE job_id=?",
        (fx["job_id"],),
    )
    status = _run(conn, emu, fx, worker="w2", when=LATER)
    assert status == "SUCCEEDED"
    assert len(emu.accounts) == 1  # 不重复建户
    assert conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"] == 1


# ---- M-04 同步完整性失败关闭 ----


def _scripted_client(query_script, get_lists):
    state = {"i": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        responses = []
        for method, _args, call_id in body["methodCalls"]:
            if method.endswith("/query"):
                idx = state["i"].get(method, 0)
                state["i"][method] = idx + 1
                pages = query_script[method]
                responses.append([method, pages[min(idx, len(pages) - 1)], call_id])
            elif method.endswith("/get"):
                responses.append(
                    [method, {"list": get_lists.get(method, []), "notFound": []}, call_id]
                )
            else:
                responses.append([method, {}, call_id])
        return httpx.Response(
            200, json={"methodResponses": responses, "sessionState": "1"}
        )

    return StalwartClient(
        "http://emu", "admin", "x", transport=httpx.MockTransport(handler)
    )


_DOMAIN_GET = [{"id": "b", "name": "p0.local"}]
_EMPTY_QUERY = {"ids": [], "total": 0, "queryState": "s"}


def test_m04_query_state_change_fails_closed():
    client = _scripted_client(
        {
            "x:Account/query": [
                {"ids": ["a"], "total": 2, "queryState": "s1"},
                {"ids": ["b"], "total": 2, "queryState": "s2"},
            ],
            "x:MailingList/query": [_EMPTY_QUERY],
            "x:Domain/query": [{"ids": ["b"], "total": 1, "queryState": "s"}],
        },
        {"x:Domain/get": _DOMAIN_GET},
    )
    with pytest.raises(StalwartMethodError):
        client.list_accounts(page_size=1)


def test_m04_duplicate_page_fails_closed():
    client = _scripted_client(
        {
            "x:Account/query": [
                {"ids": ["a"], "total": 2, "queryState": "s"},
                {"ids": ["a"], "total": 2, "queryState": "s"},
            ],
            "x:MailingList/query": [_EMPTY_QUERY],
            "x:Domain/query": [{"ids": ["b"], "total": 1, "queryState": "s"}],
        },
        {"x:Domain/get": _DOMAIN_GET},
    )
    with pytest.raises(StalwartMethodError):
        client.list_accounts(page_size=1)


def test_m04_total_mismatch_fails_closed():
    client = _scripted_client(
        {
            "x:Account/query": [{"ids": ["a"], "total": 5, "queryState": "s"}],
            "x:MailingList/query": [_EMPTY_QUERY],
            "x:Domain/query": [{"ids": ["b"], "total": 1, "queryState": "s"}],
        },
        {"x:Domain/get": _DOMAIN_GET},
    )
    with pytest.raises(StalwartMethodError):
        client.list_accounts()


def test_m04_missing_email_fails_closed():
    client = _scripted_client(
        {
            "x:Account/query": [{"ids": ["a"], "total": 1, "queryState": "s"}],
            "x:MailingList/query": [_EMPTY_QUERY],
            "x:Domain/query": [{"ids": ["b"], "total": 1, "queryState": "s"}],
        },
        {
            "x:Domain/get": _DOMAIN_GET,
            "x:Account/get": [{"id": "a", "aliases": {}}],  # 缺 emailAddress
        },
    )
    with pytest.raises(StalwartMethodError):
        client.occupied_addresses("p0.local")


def test_m04_unresolvable_alias_domain_fails_closed():
    client = _scripted_client(
        {
            "x:Account/query": [{"ids": ["a"], "total": 1, "queryState": "s"}],
            "x:MailingList/query": [_EMPTY_QUERY],
            "x:Domain/query": [{"ids": ["b"], "total": 1, "queryState": "s"}],
        },
        {
            "x:Domain/get": _DOMAIN_GET,
            "x:Account/get": [
                {
                    "id": "a",
                    "emailAddress": "x@other.example",
                    "aliases": {
                        "0": {"enable": True, "name": "y", "domainId": "zzz"}
                    },
                }
            ],
        },
    )
    with pytest.raises(StalwartMethodError):
        client.occupied_addresses("p0.local")


# ---- M-05 凭据生命周期 ----


def test_m05_cancel_unpaid_order_destroys_preset(conn):
    fresh_empty_sync(conn, NOW)
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "buyer@example.com", NOW
    )
    order_no = orders.create_order(
        conn,
        customer_id=customer,
        normalized_address="cancel01",
        plan_code="mail20",
        plan_version=1,
        duration_months=1,
        amount_minor=990,
        currency="CNY",
        quota_bytes=QUOTA,
        idempotency_key="cancel-1",
        recovery_identity_id=identity["id"],
        capacity_reservation_id=None,
        now=NOW,
    )
    phc = credentials.hash_password("Buyer-Chosen-42!", "argon2id")
    credentials.store_preset(conn, order_no, phc, NOW)
    assert orders.cancel_order(conn, order_no, NOW) is True
    preset = credentials.get_preset(conn, order_no)
    assert preset["state"] == "DESTROYED" and preset["phc_hash"] is None
    assert orders.get_order(conn, order_no)["order_status"] == "CANCELLED"
    # 已付款订单不得走取消入口
    fx = make_paid_order(conn, address="paid01")
    assert orders.cancel_order(conn, fx["order_no"], NOW) is False
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "STORED"


def _make_unpaid_order_with_preset(conn, address="expire01"):
    fresh_empty_sync(conn, NOW)
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "buyer@example.com", NOW
    )
    order_no = orders.create_order(
        conn,
        customer_id=customer,
        normalized_address=address,
        plan_code="mail20",
        plan_version=1,
        duration_months=1,
        amount_minor=990,
        currency="CNY",
        quota_bytes=QUOTA,
        idempotency_key=f"expire-{address}",
        recovery_identity_id=identity["id"],
        capacity_reservation_id=None,
        now=NOW,
    )
    phc = credentials.hash_password("Buyer-Chosen-42!", "argon2id")
    credentials.store_preset(conn, order_no, phc, NOW)
    conn.execute(
        "UPDATE credential_presets SET expires_at=? WHERE order_id=?",
        ((NOW + timedelta(hours=1)).isoformat(), order_no),
    )
    return order_no


def test_m05_expire_presets_lifecycle(conn):
    fx = make_paid_order(conn)  # 已付款＋任务未终结
    unpaid_no = _make_unpaid_order_with_preset(conn)
    after_ttl = NOW + timedelta(hours=49)
    credentials.expire_presets(conn, after_ttl)
    # 未付款预置到期销毁；已付款＋任务未终结受限保留（不销毁）
    assert credentials.get_preset(conn, unpaid_no)["state"] == "DESTROYED"
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "STORED"
    # 超过 7 天硬顶：强制销毁＋告警审计
    credentials.expire_presets(conn, NOW + timedelta(days=8))
    assert credentials.get_preset(conn, fx["order_no"])["state"] == "DESTROYED"
    audits = conn.execute(
        "SELECT COUNT(*) c FROM audit_events WHERE event_type="
        "'PRESET_HARD_CAP_DESTROYED'"
    ).fetchone()
    assert audits["c"] == 1


def test_m05_late_payment_preset_destroyed_goes_manual(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    # 付款事件到达前预置已销毁（迟到付款形态）
    assert credentials.destroy_preset_any(conn, fx["order_no"], NOW)
    status = _run(conn, emu, fx)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "CREDENTIAL_PRESET_UNAVAILABLE"
    assert len(emu.accounts) == 0


def test_m05_preset_destroyed_on_success(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    assert _run(conn, emu, fx) == "SUCCEEDED"
    preset = credentials.get_preset(conn, fx["order_no"])
    assert preset["state"] == "DESTROYED" and preset["phc_hash"] is None


# ---- M-06 接管与核验强化 ----


def test_m06_alias_occupancy_never_adopted(conn):
    emu = JmapEmulator()
    emu.add_account("squatter", aliases=["buyer01"])  # 别名占用目标地址
    fx = make_paid_order(conn)
    status = _run(conn, emu, fx)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "ADDRESS_HELD_BY_NON_ACCOUNT"
    assert len(emu.accounts) == 1  # 只剩占位账户，未建户未接管


def test_m06_wrong_role_principal_not_touched(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    marker = provisioning.order_marker(fx["order_no"])
    pid = emu.add_account(
        "buyer01", quota=12345, description=marker, roles="Group"
    )
    status = _run(conn, emu, fx)
    assert status == "MANUAL_REVIEW"
    assert _job(conn, fx)["last_error_code"] == "ACCOUNT_ROLE_UNEXPECTED"
    # 核验不过 → 绝不动其配额
    account = emu.raw_account(pid)
    assert account["quotas"] == {"maxDiskQuota": 12345}


# ---- M-07 Outbox 秘密闭环 ----


def _fresh_identity(conn, email="verify@example.com"):
    customer = verification.create_customer(conn, NOW)
    return verification.get_or_create_identity(conn, customer, email, NOW)


def _outbox_rows(conn):
    return conn.execute("SELECT * FROM notification_outbox").fetchall()


def test_m07_confirm_cancels_pending_mail_and_scrubs(conn):
    identity = _fresh_identity(conn)
    token = verification.start_verification(conn, identity["id"], NOW)
    assert verification.confirm_verification(conn, token, NOW) == identity["id"]
    rows = _outbox_rows(conn)
    assert len(rows) == 1
    assert rows[0]["status"] == "CANCELLED"
    assert token not in rows[0]["payload_json"]


def test_m07_reissue_cancels_old_mail(conn):
    identity = _fresh_identity(conn)
    token1 = verification.start_verification(conn, identity["id"], NOW)
    later = NOW + timedelta(seconds=61)
    token2 = verification.start_verification(conn, identity["id"], later)
    rows = _outbox_rows(conn)
    by_status = {r["status"] for r in rows}
    assert by_status == {"CANCELLED", "PENDING"}
    cancelled = [r for r in rows if r["status"] == "CANCELLED"][0]
    assert token1 not in cancelled["payload_json"]
    pending = [r for r in rows if r["status"] == "PENDING"][0]
    assert token2 in pending["payload_json"]


def test_m07_dispatch_skips_consumed_token(conn):
    identity = _fresh_identity(conn)
    token = verification.start_verification(conn, identity["id"], NOW)
    verification.confirm_verification(conn, token, NOW)
    sent: list = []
    n = verification.dispatch_outbox(conn, lambda r, p: sent.append(r), NOW)
    assert n == 0 and sent == []


def test_m07_dispatch_expired_token_cancelled_not_sent(conn):
    identity = _fresh_identity(conn)
    verification.start_verification(conn, identity["id"], NOW)
    sent: list = []
    # 令牌 TTL 已按 2026-12-06 改令改为 72 小时：越过 72 小时后
    # 分发必须取消并抹除令牌（语义与旧 30 分钟口径一致）。
    n = verification.dispatch_outbox(
        conn, lambda r, p: sent.append(r), NOW + timedelta(hours=72, minutes=1)
    )
    assert n == 0 and sent == []
    row = _outbox_rows(conn)[0]
    assert row["status"] == "CANCELLED"
    assert "token" not in json.loads(row["payload_json"])


def test_m07_failed_terminal_scrubs_token(conn):
    identity = _fresh_identity(conn)
    verification.start_verification(conn, identity["id"], NOW)

    def boom(_r, _p):
        raise RuntimeError("smtp down")

    for _ in range(5):
        verification.dispatch_outbox(conn, boom, NOW)
    row = _outbox_rows(conn)[0]
    assert row["status"] == "FAILED"
    assert "token" not in json.loads(row["payload_json"])


def test_m07_concurrent_dispatch_sends_once(conn, tmp_path):
    identity = _fresh_identity(conn)
    verification.start_verification(conn, identity["id"], NOW)
    sent: list = []
    gate = threading.Event()

    def slow_sender(_r, _p):
        gate.wait(timeout=5)
        sent.append(1)

    def dispatch(tag):
        c2 = db_connect(tmp_path / "sales-test.db")
        try:
            verification.dispatch_outbox(c2, slow_sender, NOW)
        finally:
            c2.close()

    t1 = threading.Thread(target=dispatch, args=("a",))
    t1.start()
    t2 = threading.Thread(target=dispatch, args=("b",))
    t2.start()
    gate.set()
    t1.join()
    t2.join()
    assert len(sent) == 1  # 原子领取：只有一个调度器发出这封信


# ---- M-08 JST 自然月 ----


def test_m08_gpt_counterexample_jan31():
    start = datetime(2027, 1, 30, 16, 0, tzinfo=timezone.utc)  # 01-31 01:00 JST
    end = provisioning._add_months(start, 1)
    assert end == datetime(2027, 2, 27, 16, 0, tzinfo=timezone.utc)  # 02-28 01:00 JST


def test_m08_leap_year_and_long_terms():
    start = datetime(2028, 1, 30, 16, 0, tzinfo=timezone.utc)  # 2028-01-31 01:00 JST
    assert provisioning._add_months(start, 1) == datetime(
        2028, 2, 28, 16, 0, tzinfo=timezone.utc
    )  # 2028-02-29 01:00 JST（闰年）
    assert provisioning._add_months(start, 3) == datetime(
        2028, 4, 29, 16, 0, tzinfo=timezone.utc
    )  # 2028-04-30 01:00 JST
    base = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)  # 12-02 12:00 JST
    assert provisioning._add_months(base, 36) == datetime(
        2029, 12, 2, 3, 0, tzinfo=timezone.utc
    )


def test_m08_subscription_anchor_recorded(conn):
    emu = JmapEmulator()
    fx = make_paid_order(conn)
    assert _run(conn, emu, fx) == "SUCCEEDED"
    sub = conn.execute("SELECT * FROM subscriptions").fetchone()
    assert sub["anchor_jst"] is not None and sub["anchor_jst"].endswith("+09:00")
    assert sub["starts_at"] == "2026-12-02T12:00:00+00:00"
    assert sub["expires_at"] == "2027-01-02T12:00:00+00:00"
