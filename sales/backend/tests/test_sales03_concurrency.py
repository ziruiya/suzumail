"""SALES-03 并发收敛（契约 §J-03：同一合法付款事件连续＋并发重放
≥20 次——合法通知正确应答、只开一个户、只记一次权益）。

每个线程用独立连接（与生产端点每请求一连接同形）。并发撞唯一键
（恢复尝试行 / dedupe 键）必须收敛为 DUPLICATE＋success，绝不抛
未捕获异常、绝不重复应用资金事实。
"""

from __future__ import annotations

import threading
from datetime import datetime

from sales_api import capacity, db as db_mod, payments, pricing, reserved
from sales_api.payments import CilipayClient, PaymentConfig, handle_notify

from conftest import NOW
from payment_fixtures import KEY, PID, FakeGateway, make_unpaid_order, signed_notify

CONFIG = PaymentConfig(pid=PID, key=KEY)
THREADS = 20


def _file_db(tmp_path, name: str):
    db_path = tmp_path / name
    conn = db_mod.connect(db_path)
    db_mod.migrate(conn)
    pricing.seed_pricing(conn)
    reserved.seed_reserved(conn, NOW)
    capacity.seed_plan(conn)
    capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")
    return db_path, conn


def _run_threads(workers) -> tuple[list, list]:
    results: list = []
    errors: list[str] = []

    def wrap(fn):
        def run():
            try:
                results.append(fn())
            except Exception as exc:  # noqa: BLE001 - 测试要收集全部异常
                errors.append(f"{type(exc).__name__}: {exc}")

        return run

    threads = [threading.Thread(target=wrap(w)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def _job_and_applied_counts(db_path, order_no: str) -> tuple[int, int]:
    conn = db_mod.connect(db_path)
    try:
        jobs = conn.execute(
            "SELECT COUNT(*) AS n FROM provisioning_jobs WHERE order_id=?",
            (order_no,),
        ).fetchone()["n"]
        applied = conn.execute(
            "SELECT COUNT(*) AS n FROM payment_events WHERE order_no=? "
            "AND disposition='APPLIED'",
            (order_no,),
        ).fetchone()["n"]
        return jobs, applied
    finally:
        conn.close()


def test_concurrent_notify_without_attempt_row(tmp_path):
    """通知先于尝试行到达（下单后异常丢行）时 20 并发：恢复尝试行
    唯一键撞键必须收敛，全 success、只应用一次。"""
    db_path, conn = _file_db(tmp_path, "conc-a.db")
    order_no = make_unpaid_order(conn)
    conn.close()
    params = signed_notify(order_no)

    def make_worker():
        def work():
            c = db_mod.connect(db_path)
            try:
                return handle_notify(c, CONFIG, dict(params), NOW)
            finally:
                c.close()

        return work

    results, errors = _run_threads([make_worker() for _ in range(THREADS)])
    assert errors == []
    assert all(body == "success" for body, _ in results)
    dispositions = [o.disposition for _, o in results]
    assert dispositions.count("APPLIED") == 1
    assert dispositions.count("DUPLICATE") == THREADS - 1
    jobs, applied = _job_and_applied_counts(db_path, order_no)
    assert jobs == 1 and applied == 1


def test_concurrent_notify_with_submitted_attempt(tmp_path):
    """尝试行已存在时 20 并发同一通知：dedupe 唯一键撞键收敛。"""
    db_path, conn = _file_db(tmp_path, "conc-b.db")
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    payments.submit_attempt(conn, CilipayClient(CONFIG, transport=fake),
                            attempt["id"], NOW)
    conn.close()
    trade_no = fake.orders[attempt["out_trade_no"]]["trade_no"]
    params = signed_notify(order_no, trade_no=trade_no)

    def make_worker():
        def work():
            c = db_mod.connect(db_path)
            try:
                return handle_notify(c, CONFIG, dict(params), NOW)
            finally:
                c.close()

        return work

    results, errors = _run_threads([make_worker() for _ in range(THREADS)])
    assert errors == []
    assert all(body == "success" for body, _ in results)
    dispositions = [o.disposition for _, o in results]
    assert dispositions.count("APPLIED") == 1
    assert dispositions.count("DUPLICATE") == THREADS - 1
    jobs, applied = _job_and_applied_counts(db_path, order_no)
    assert jobs == 1 and applied == 1


def test_concurrent_notify_and_reconcile_mixed(tmp_path):
    """通知与主动查单并发命中同一笔付款：只应用一次、只建一个户。"""
    db_path, conn = _file_db(tmp_path, "conc-c.db")
    fake = FakeGateway()
    order_no = make_unpaid_order(conn)
    attempt = payments.create_attempt(conn, order_no, "alipay", "203.0.113.7", NOW)
    attempt_id = attempt["id"]
    payments.submit_attempt(conn, CilipayClient(CONFIG, transport=fake),
                            attempt_id, NOW)
    fake.pay(attempt["out_trade_no"])
    conn.close()
    trade_no = fake.orders[attempt["out_trade_no"]]["trade_no"]
    params = signed_notify(order_no, trade_no=trade_no)

    def notify_worker():
        c = db_mod.connect(db_path)
        try:
            body, _ = handle_notify(c, CONFIG, dict(params), NOW)
            return body
        finally:
            c.close()

    def reconcile_worker():
        c = db_mod.connect(db_path)
        try:
            return payments.reconcile_attempt(
                c, CilipayClient(CONFIG, transport=fake), attempt_id, NOW
            )
        finally:
            c.close()

    workers = [
        (notify_worker if i % 2 == 0 else reconcile_worker)
        for i in range(THREADS)
    ]
    results, errors = _run_threads(workers)
    assert errors == []
    assert all(r in ("success", "PAID_APPLIED", "PAID_DUPLICATE", "SKIPPED")
               for r in results)
    jobs, applied = _job_and_applied_counts(db_path, order_no)
    assert jobs == 1 and applied == 1
