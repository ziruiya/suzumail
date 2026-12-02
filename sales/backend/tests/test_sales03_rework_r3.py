"""SALES-03 返工 R3（GPT 裁决残余 M-04-R1-R1～M-09-R1-R1 关闭断言）。

M-04-R1-R1 退款远端执行权最终栅栏；M-06-R1-R1 查单身份全状态
核验与关单代次证据；M-07-R1-R1 下单前资格复核与 SUBMITTING
遗留恢复；M-08-R1-R1 人工责任原子去重；M-09-R1-R1 异常链与
子日志器密钥保护。
"""

from __future__ import annotations

import io
import logging
import sqlite3
import threading
import traceback
from datetime import timedelta

import pytest

from sales_api import db as db_mod, orders, payments
from sales_api.payments import (
    CilipayClient,
    GatewayError,
    PaymentConfig,
    handle_notify,
)

from conftest import NOW
from payment_fixtures import (
    KEY,
    PID,
    FakeGateway,
    make_unpaid_order,
    signed_notify,
)
from test_sales03_concurrency import _file_db

CONFIG = PaymentConfig(pid=PID, key=KEY)


def client(fake) -> CilipayClient:
    return CilipayClient(CONFIG, transport=fake)


def paid_order(conn) -> str:
    order_no = make_unpaid_order(conn)
    body, outcome = handle_notify(conn, CONFIG, signed_notify(order_no), NOW)
    assert body == "success" and outcome.disposition == "APPLIED"
    return order_no


def approved_refund(conn, order_no: str) -> dict:
    refund = payments.request_refund(
        conn, order_no=order_no, amount_minor=990,
        reason_category="SERVICE_FAULT", requested_by="buyer", now=NOW)
    payments.approve_refund(conn, refund["id"], "operator:ops", NOW)
    return payments.get_refund(conn, refund["id"])


# ---------------------------------------------------------------- M-04-R1-R1


def test_m04r2_fence_blocks_recovered_executor(conn):
    """旧执行者领取后被超时回收→裁决重批→他人领取：旧代次栅栏
    必须失败，旧执行者不得发起远端退款；新执行者正常完成。"""
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    claimed_a = payments._claim_refund_execution(conn, refund, NOW)
    assert payments._refund_execution_fence(conn, refund["id"], claimed_a)
    # A 停顿超时 → 回收 → 裁决确认未退款 → 重新批准
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE refunds SET updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=30)).isoformat(), refund["id"]))
    assert payments.recover_stale_executing(conn, NOW) == 1
    payments.adjudicate_refund(
        conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
        evidence_ref="gateway-console-no-refund",
        operator_id="operator:ops", now=NOW,
        executor_termination_evidence_ref="ops-kill-record-003")
    # A 恢复运行：栅栏失败（代次已推进），不得发起远端退款
    assert not payments._refund_execution_fence(
        conn, refund["id"], claimed_a)
    # B 正常执行：恰一次远端退款
    fake = FakeGateway()
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert len(fake.refund_calls) == 1


class StringCodeRefundGateway(FakeGateway):
    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            return {"code": "0", "msg": "字符串 code"}  # 类型非法
        return super().__call__(method, url, params)


def test_m04r2_refund_string_code_is_unknown(conn):
    fake = StringCodeRefundGateway()
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "MANUAL_REVIEW"  # 不归 FAILED


# ---------------------------------------------------------------- M-06-R1-R1


class WrongIdQueryGateway(FakeGateway):
    """查单返回未付，但 out_trade_no 属于别的订单。"""

    def __call__(self, method, url, params):
        if "api.php" in url and params.get("act") == "order":
            return {"code": 1, "status": 0,
                    "out_trade_no": "SMOTHERORDER00000000000001",
                    "trade_no": "TWRONG", "money": "9.90"}
        return super().__call__(method, url, params)


class NoIdPaidQueryGateway(FakeGateway):
    """查单返回已付，但缺失 out_trade_no。"""

    def __call__(self, method, url, params):
        if "api.php" in url and params.get("act") == "order":
            return {"code": 1, "status": 1, "trade_no": "TPAID1",
                    "money": "9.90"}
        return super().__call__(method, url, params)


def test_m06r2_unpaid_wrong_identity_not_evidence(conn):
    fake0 = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake0), a1["id"], NOW)
    outcome = payments.reconcile_attempt(
        conn, client(WrongIdQueryGateway()), a1["id"],
        NOW + timedelta(minutes=16))
    assert outcome == "UNKNOWN"  # 异单号未付不得作关单证据
    order = orders.get_order(conn, order_no)
    assert order["order_status"] == "PENDING_PAYMENT"


def test_m06r2_paid_missing_identity_not_applied(conn):
    fake0 = FakeGateway()
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, client(fake0), a1["id"], NOW)
    outcome = payments.reconcile_attempt(
        conn, client(NoIdPaidQueryGateway()), a1["id"],
        NOW + timedelta(minutes=16))
    assert outcome == "UNKNOWN"  # 缺身份的已付不得应用资金
    assert payments.list_events(conn, order_no) == []
    order = orders.get_order(conn, order_no)
    assert order["payment_status"] == "UNPAID"


class VersionBumpGateway(FakeGateway):
    """关单内部查单期间经另一连接推进尝试代次（状态往返等效）。"""

    def __init__(self, db_path: str, attempt_id: str):
        super().__init__()
        self._db_path = db_path
        self._attempt_id = attempt_id
        self._api_calls = 0

    def __call__(self, method, url, params):
        result = super().__call__(method, url, params)
        if "api.php" in url:
            self._api_calls += 1
            if self._api_calls == 2:
                other = sqlite3.connect(self._db_path)
                try:
                    other.execute(
                        "UPDATE payment_attempts SET version=version+1 "
                        "WHERE id=?", (self._attempt_id,))
                    other.commit()
                finally:
                    other.close()
        return result


def test_m06r2_expire_aborts_on_version_roundtrip(tmp_path):
    db_path, conn = _file_db(tmp_path, "m06r2.db")
    order_no = make_unpaid_order(conn, deadline_minutes=15)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake0 = FakeGateway()
    payments.submit_attempt(conn, client(fake0), a1["id"], NOW)
    bump = VersionBumpGateway(db_path, a1["id"])
    bump.orders[a1["out_trade_no"]] = {
        "status": 0, "trade_no": "TUNPAID", "money": "9.90"}
    conn.close()
    conn = db_mod.connect(db_path)
    try:
        outcome = payments.reconcile_attempt(
            conn, client(bump), a1["id"], NOW + timedelta(minutes=16))
        assert outcome == "UNPAID"
        order = orders.get_order(conn, order_no)
        assert order["order_status"] == "PENDING_PAYMENT"  # 未据旧证据关单
    finally:
        conn.close()


# ---------------------------------------------------------------- M-07-R1-R1


class ExpireOnQueryGateway(FakeGateway):
    """查单（返回未创建）同时经另一连接把订单置过期，模拟查单
    期间订单状态变化。"""

    def __init__(self, db_path: str, order_no: str):
        super().__init__()
        self._db_path = db_path
        self._order_no = order_no

    def __call__(self, method, url, params):
        result = super().__call__(method, url, params)
        if "api.php" in url and params.get("act") == "order":
            other = sqlite3.connect(self._db_path)
            try:
                other.execute(
                    "UPDATE orders SET order_status='PAYMENT_EXPIRED' "
                    "WHERE order_no=?", (self._order_no,))
                other.commit()
            finally:
                other.close()
        return result


def test_m07r2_submit_fence_blocks_when_order_changed(tmp_path):
    db_path, conn = _file_db(tmp_path, "m07r2.db")
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    fake0 = FakeGateway()
    fake0.fail_transport = True
    unknown = payments.submit_attempt(conn, client(fake0), a1["id"], NOW)
    assert unknown["attempt_status"] == "UNKNOWN"
    conn.close()
    conn = db_mod.connect(db_path)
    try:
        gate = ExpireOnQueryGateway(db_path, order_no)
        result = payments.submit_attempt(conn, client(gate), a1["id"], NOW)
        # 查单期间订单已过期：下单前复核拦截，不发起 mapi，
        # 在途态收敛回 UNKNOWN 交对账。
        assert result["attempt_status"] == "UNKNOWN"
        assert gate.mapi_calls == []
    finally:
        conn.close()


def test_m07r2_stale_submitting_recovers(conn):
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET attempt_status='SUBMITTING', "
            "updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=30)).isoformat(), a1["id"]))
    # 对账恢复路径：遗留收敛回 UNKNOWN 并带远端重提保护
    assert payments.recover_stale_submitting(conn, NOW) == 1
    assert payments.get_attempt(conn, a1["id"])["attempt_status"] == (
        "UNKNOWN")
    # 方案 A（M-07-R1-R1-R1-R1，R6 起）：带保护的尝试无证明不得
    # 直接重提——保持 UNKNOWN、无 mapi；凭旧执行者终止证明解除
    # 保护后才恢复原单支付。
    blocked = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert blocked["attempt_status"] == "UNKNOWN"
    assert fake.mapi_calls == []
    payments.release_resubmit_guard(
        conn, a1["id"], operator_id="operator:ops",
        executor_termination_evidence_ref="ops-kill-record-worker-A",
        now=NOW)
    # 解除后可继续原单支付（同 out_trade_no 重提成功）
    done = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert done["attempt_status"] == "SUBMITTED"
    assert done["out_trade_no"] == a1["out_trade_no"]


def test_m07r2_fresh_submitting_not_recovered(conn):
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET attempt_status='SUBMITTING', "
            "updated_at=? WHERE id=?",
            (NOW.isoformat(), a1["id"]))
    assert payments.recover_stale_submitting(conn, NOW) == 0
    # submit 入口对在途新鲜 SUBMITTING 直接返回现状，不重复下单
    fake = FakeGateway()
    result = payments.submit_attempt(conn, client(fake), a1["id"], NOW)
    assert result["attempt_status"] == "SUBMITTING"
    assert fake.mapi_calls == []


# ---------------------------------------------------------------- M-08-R1-R1


def test_m08r2_concurrent_alert_registration_single_row(tmp_path):
    db_path, conn = _file_db(tmp_path, "m08r2.db")
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    conn.close()
    errors: list[str] = []

    def work():
        c = db_mod.connect(db_path)
        try:
            payments._alert_unresolved_once(c, order_no, a1["id"], NOW)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            c.close()

    threads = [threading.Thread(target=work) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    conn = db_mod.connect(db_path)
    try:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_events WHERE "
            "event_type='PAYMENT_MANUAL_REVIEW' AND subject_ref=? AND "
            "detail_json LIKE '%UNRESOLVED_AFTER_WINDOW%'", (order_no,),
        ).fetchone()["n"]
        assert n == 1  # 20 并发登记同一尝试恰一条责任
    finally:
        conn.close()


# ---------------------------------------------------------------- M-09-R1-R1


def test_m09r2_transport_exception_chain_redacted():
    def boom(method, url, params):
        raise RuntimeError(f"请求失败 https://pay.example/api.php?key={KEY}")

    cli = CilipayClient(CONFIG, transport=boom)
    try:
        cli.query_order(out_trade_no="SMX")
        raise AssertionError("应当抛 GatewayError")
    except GatewayError:
        formatted = traceback.format_exc()
    assert KEY not in formatted  # 完整异常链格式化也不得出现密钥


def test_m09r2_httpcore_child_logger_redacted():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(logging.INFO)
    try:
        # handler 配置完成后重装过滤器（安装口径：handler 先于
        # 支付客户端就位），再建客户端触发/确认安装。
        payments._LOG_REDACTION_INSTALLED = False
        payments._install_log_redaction()
        logging.getLogger("httpcore.connection").info(
            "connect https://pay.example/api.php?act=order&key=%s", KEY)
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = stream.getvalue()
    assert KEY not in out
    assert "key=***" in out
