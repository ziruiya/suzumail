"""SALES-03 返工 R5（GPT R4 裁决三项封顶残余关闭断言）。

M-04-R1-R1-R1：退款重新批准须同时具备旧执行者终止/隔离证明，
仅有网关未退款证据不得重新批准；退款应答区分协议明确失败码
（负整数）与未定义码（正整数不得归 FAILED）。
M-07-R1-R1-R1：SUBMITTING 执行代次全链保护——领取返回代次、
mapi 前栅栏、四种回写绑定代次；A 被回收、B 重新领取后，A 不得
新发起 mapi，其迟到响应（成功/失败/传输异常）不得覆盖 B。
M-09-R1-R1-R1：GatewayError 与其他 transport 异常统一经安全
转换，直接抛 GatewayError 及携带原始异常链均不得泄漏密钥。
"""

from __future__ import annotations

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


# ------------------------------------------------------------ M-04-R1-R1-R1


def test_m04r3_reapproval_requires_executor_termination_proof(conn):
    """关闭断言：仅有网关当前未退款证据、但旧执行者仍可能恢复
    （已通过栅栏、停顿在远端调用之前）时，不能重新批准；补齐
    旧执行者终止证明后才可重新批准，且证明引用落账可查。"""
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    claimed_a = payments._claim_refund_execution(conn, refund, NOW)
    # A 已通过最终栅栏、停顿在真正调用 client.refund 之前
    assert payments._refund_execution_fence(conn, refund["id"], claimed_a)
    # 超时回收器把退款转 MANUAL_REVIEW（不证明 A 已终止）
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE refunds SET updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=30)).isoformat(), refund["id"]))
    assert payments.recover_stale_executing(conn, NOW) == 1
    # 只有网关未退款证据：重新批准必须被拒绝，状态保持保护
    with pytest.raises(ValueError):
        payments.adjudicate_refund(
            conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
            evidence_ref="gateway-console-no-refund",
            operator_id="operator:ops", now=NOW)
    # 空白证明同样无效
    with pytest.raises(ValueError):
        payments.adjudicate_refund(
            conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
            evidence_ref="gateway-console-no-refund",
            operator_id="operator:ops", now=NOW,
            executor_termination_evidence_ref="  ")
    assert payments.get_refund(
        conn, refund["id"])["refund_status"] == "MANUAL_REVIEW"
    assert payments.list_adjudications(conn, refund["id"]) == []  # 拒绝不落账
    # 附旧执行者终止证明（受控人工终止记录）后重新批准生效
    back = payments.adjudicate_refund(
        conn, refund["id"], outcome="CONFIRMED_NOT_REFUNDED",
        evidence_ref="gateway-console-no-refund",
        operator_id="operator:ops", now=NOW,
        executor_termination_evidence_ref="ops-kill-record-worker-7")
    assert back["refund_status"] == "APPROVED"
    rows = payments.list_adjudications(conn, refund["id"])
    assert len(rows) == 1
    assert rows[0]["executor_termination_evidence_ref"] == (
        "ops-kill-record-worker-7")
    # B 正常执行：远端退款恰一次
    fake = FakeGateway()
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "SUCCEEDED"
    assert len(fake.refund_calls) == 1


class RefundCodeGateway(FakeGateway):
    def __init__(self, code):
        super().__init__()
        self._code = code

    def __call__(self, method, url, params):
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            return {"code": self._code, "msg": "网关应答"}
        return super().__call__(method, url, params)


def test_m04r3_refund_negative_code_is_explicit_failure(conn):
    # 协议结构化错误码（负整数）：网关明确失败 → FAILED 可重批
    fake = RefundCodeGateway(-1)
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "FAILED"


def test_m04r3_refund_undefined_positive_code_is_unknown(conn):
    # 退款端点未定义码（正整数，如 1）：不得直接归 FAILED，
    # 结果未知进人工复核。
    fake = RefundCodeGateway(1)
    order_no = paid_order(conn)
    refund = approved_refund(conn, order_no)
    done = payments.execute_refund(conn, client(fake), refund["id"], NOW)
    assert done["refund_status"] == "MANUAL_REVIEW"


# ------------------------------------------------------------ M-07-R1-R1-R1


def test_m07r3_claim_generation_and_fence(conn):
    """领取返回执行代次；A 被超时回收、B 重新领取后，A 的代次
    栅栏必须失败（不得新发起 mapi），B 的代次有效。"""
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    with db_mod.immediate(conn):
        gen_a = payments._claim_submit_execution(
            conn, a1["id"], "CREATED", NOW)
    assert gen_a is not None and gen_a >= 1
    assert payments._submit_execution_fence(conn, a1["id"], gen_a)
    # A 停顿超时 → 回收回 UNKNOWN（不推定 A 已终止）
    with db_mod.immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET updated_at=? WHERE id=?",
            ((NOW - timedelta(minutes=30)).isoformat(), a1["id"]))
    assert payments.recover_stale_submitting(conn, NOW) == 1
    assert not payments._submit_execution_fence(conn, a1["id"], gen_a)
    # 方案 A（R6 起）：回收带远端重提保护，B 重新领取前须凭旧
    # 执行者终止证明解除——解除后代次口径不变。
    payments.release_resubmit_guard(
        conn, a1["id"], operator_id="operator:ops",
        executor_termination_evidence_ref="ops-kill-record-worker-A",
        now=NOW)
    # B 重新领取：代次推进，A 的代次永久失效
    with db_mod.immediate(conn):
        gen_b = payments._claim_submit_execution(
            conn, a1["id"], "UNKNOWN", NOW)
    assert gen_b == gen_a + 1
    assert not payments._submit_execution_fence(conn, a1["id"], gen_a)
    assert payments._submit_execution_fence(conn, a1["id"], gen_b)


class BlockingMapiGateway(FakeGateway):
    """A 的 mapi 调用阻塞至主线程放行后，按 mode 返回迟到结果：
    success＝成功应答 / fail＝网关明确拒单 / error＝传输异常。"""

    def __init__(self, mode: str):
        super().__init__()
        self.mode = mode
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, method, url, params):
        if url.endswith("mapi.php"):
            self.mapi_calls.append(dict(params))
            self.entered.set()
            assert self.release.wait(timeout=60)
            if self.mode == "error":
                raise GatewayError("A 的迟到传输异常")
            if self.mode == "fail":
                return {"code": -1, "msg": "网关拒单"}
            return {"code": 1, "trade_no": "T-A-LATE",
                    "payurl": "https://pay.example.test/pay/A-LATE"}
        return super().__call__(method, url, params)


def _late_response_scenario(tmp_path, mode: str) -> dict:
    db_path, conn = _file_db(tmp_path, f"m07r3-{mode}.db")
    order_no = make_unpaid_order(conn)
    a1 = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    attempt_id = a1["id"]
    conn.close()
    gate = BlockingMapiGateway(mode)
    outcome: dict = {}

    def run_a():
        conn_a = db_mod.connect(db_path)
        try:
            outcome["attempt"] = payments.submit_attempt(
                conn_a, client(gate), attempt_id, NOW)
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            conn_a.close()

    thread = threading.Thread(target=run_a)
    thread.start()
    try:
        assert gate.entered.wait(timeout=30)  # A 已领取并进入 mapi
        conn_b = db_mod.connect(db_path)
        try:
            # A 停顿超时 → 回收 → B 以同一尝试重新领取并完成下单
            with db_mod.immediate(conn_b):
                conn_b.execute(
                    "UPDATE payment_attempts SET updated_at=? WHERE id=?",
                    ((NOW - timedelta(minutes=30)).isoformat(), attempt_id))
            assert payments.recover_stale_submitting(conn_b, NOW) == 1
            # 方案 A（R6 起）：回收带远端重提保护，B 凭旧执行者
            # 终止证明解除后才许同号重提；A 的迟到响应仍不得
            # 覆盖 B 的状态（代次保护不回归）。
            payments.release_resubmit_guard(
                conn_b, attempt_id, operator_id="operator:ops",
                executor_termination_evidence_ref=(
                    "ops-kill-record-worker-A"),
                now=NOW)
            fake_b = FakeGateway()
            done_b = payments.submit_attempt(
                conn_b, client(fake_b), attempt_id, NOW)
            assert done_b["attempt_status"] == "SUBMITTED"
            b_trade_no = done_b["gateway_trade_no"]
        finally:
            conn_b.close()
        gate.release.set()  # 放行 A 的迟到响应
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        conn_c = db_mod.connect(db_path)
        try:
            final = payments.get_attempt(conn_c, attempt_id)
        finally:
            conn_c.close()
        assert final is not None
        # B 的状态完好：仍为 B 下单成功的结果，A 的迟到响应未覆盖
        assert final["attempt_status"] == "SUBMITTED"
        assert final["gateway_trade_no"] == b_trade_no
        assert "A-LATE" not in (final["pay_target"] or "")
        return final
    finally:
        gate.release.set()
        thread.join(timeout=30)
        conn.close()


def test_m07r3_late_success_does_not_overwrite_b(tmp_path):
    _late_response_scenario(tmp_path, "success")


def test_m07r3_late_failure_does_not_overwrite_b(tmp_path):
    _late_response_scenario(tmp_path, "fail")


def test_m07r3_late_transport_error_does_not_overwrite_b(tmp_path):
    _late_response_scenario(tmp_path, "error")


# ------------------------------------------------------------ M-09-R1-R1-R1


def test_m09r3_direct_gateway_error_redacted():
    def boom(method, url, params):
        raise GatewayError(
            f"网关请求失败 https://pay.example/api.php?key={KEY}")

    cli = CilipayClient(CONFIG, transport=boom)
    with pytest.raises(GatewayError) as excinfo:
        cli.query_order(out_trade_no="SMX")
    assert KEY not in str(excinfo.value)  # 不得原样透传


def test_m09r3_gateway_error_with_cause_chain_redacted():
    def boom(method, url, params):
        try:
            raise RuntimeError(f"底层连接失败 key={KEY}")
        except RuntimeError as exc:
            raise GatewayError(f"上层网关失败 key={KEY}") from exc

    cli = CilipayClient(CONFIG, transport=boom)
    try:
        cli.query_order(out_trade_no="SMX")
        raise AssertionError("应当抛 GatewayError")
    except GatewayError:
        formatted = traceback.format_exc()
    assert KEY not in formatted  # 完整 traceback 格式化不含密钥


def test_m09r3_refund_gateway_error_redacted():
    def boom(method, url, params):
        raise GatewayError(f"退款通道失败 key={KEY}")

    cli = CilipayClient(CONFIG, transport=boom)
    with pytest.raises(GatewayError) as excinfo:
        cli.refund(out_trade_no="SMX", trade_no=None, amount_minor=990)
    assert KEY not in str(excinfo.value)
