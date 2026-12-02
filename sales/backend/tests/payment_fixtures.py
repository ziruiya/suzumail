"""SALES-03 支付链测试共用夹具：假网关（经典协议形状）＋可支付订单组装。"""

from __future__ import annotations

from datetime import datetime, timedelta

from sales_api import capacity, claims, credentials, orders, verification
from sales_api.payments import GatewayError, epay_sign

from conftest import NOW, fresh_empty_sync

PID = "2001"
KEY = "test-merchant-key-0123456789abcdef"
QUOTA = 20_000_000_000
BUYER_PASSWORD = "Buyer-Pass-12345"


class FakeDisk:
    def total_bytes(self) -> int:
        return 2_000_000_000_000

    def used_bytes(self) -> int:
        return 100_000_000_000


def make_inputs(now: datetime = NOW) -> capacity.AdmissionInputs:
    return capacity.AdmissionInputs(
        committed_quota_bytes=0,
        host_ok=True,
        backup_ok=True,
        relay_ok=True,
        observed_at=now,
    )


class FakeGateway:
    """按经典协议应答的假 cilipay：mapi 建单、act=order 查单、act=refund 退款。

    transport(method, url, params) -> dict；可通过开关模拟传输失败、
    网关拒单、退款未开权限等情形。pay(out_trade_no) 模拟用户完成付款。
    """

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.mapi_calls: list[dict] = []
        self.query_calls: list[dict] = []
        self.refund_calls: list[dict] = []
        self.mapi_code = 1
        self.refund_response = {"code": 0, "msg": "退款成功"}
        self.fail_transport = False
        self._seq = 0

    def __call__(self, method: str, url: str, params: dict) -> dict:
        if self.fail_transport:
            raise GatewayError("模拟传输失败")
        if url.endswith("mapi.php"):
            self.mapi_calls.append(dict(params))
            if self.mapi_code != 1:
                return {"code": self.mapi_code, "msg": "模拟网关拒单"}
            self._seq += 1
            trade_no = f"20261202{self._seq:09d}"
            self.orders[params["out_trade_no"]] = {
                "status": 0,
                "trade_no": trade_no,
                "money": params["money"],
            }
            return {
                "code": 1,
                "trade_no": trade_no,
                "payurl": f"https://pay.example.test/pay/{trade_no}",
            }
        if "act=refund" in url:
            self.refund_calls.append(dict(params))
            return dict(self.refund_response)
        if params.get("act") == "order":
            self.query_calls.append(dict(params))
            found = self.orders.get(params["out_trade_no"])
            if found is None:
                return {"code": -3, "msg": "商户订单号不存在"}
            return {
                "code": 1,
                "trade_no": found["trade_no"],
                "out_trade_no": params["out_trade_no"],
                "money": found["money"],
                "status": found["status"],
            }
        raise AssertionError(f"未预期的网关请求：{method} {url}")

    def pay(self, out_trade_no: str) -> None:
        self.orders[out_trade_no]["status"] = 1


def make_unpaid_order(
    conn,
    address: str = "buyer01",
    amount_minor: int = 990,
    now: datetime = NOW,
    deadline_minutes: int = 15,
) -> str:
    """组装真实下单链落点：待支付订单＋正式锁名（CHECKOUT，绑定
    订单）＋已验证恢复身份＋容量预留（RESERVED，绑定订单）＋凭据
    预置。支付确认后可直接驱动 SALES-02 开户 Saga，无需夹具再预
    标任何已付状态（M-02 关闭断言的基座）。"""
    fresh_empty_sync(conn, now)
    customer = verification.create_customer(conn, now)
    identity = verification.get_or_create_identity(
        conn, customer, f"recovery-{address}@example.com", now
    )
    token = verification.start_verification(conn, identity["id"], now)
    assert verification.confirm_verification(conn, token, now) == identity["id"]
    result, rid = capacity.admit_and_reserve(
        conn, address, QUOTA, FakeDisk(), make_inputs(now), now
    )
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn,
        customer_id=customer,
        normalized_address=address,
        plan_code="mail20",
        plan_version=1,
        duration_months=1,
        amount_minor=amount_minor,
        currency="CNY",
        quota_bytes=QUOTA,
        idempotency_key=f"idem-{address}-{amount_minor}",
        recovery_identity_id=identity["id"],
        capacity_reservation_id=rid,
        now=now,
        payment_deadline=now + timedelta(minutes=deadline_minutes),
    )
    result = claims.create_claim(conn, address, now, order_id=order_no)
    assert result.ok, result
    phc = credentials.hash_password(BUYER_PASSWORD, "pbkdf2-sha256")
    credentials.store_preset(conn, order_no, phc, now)
    return order_no


def signed_notify(
    out_trade_no: str,
    *,
    trade_no: str = "20261202000000001",
    money: str = "9.90",
    pid: str = PID,
    key: str = KEY,
    trade_status: str = "TRADE_SUCCESS",
    name: str = "SuzuMail 邮箱服务 mail20",
) -> dict:
    params = {
        "pid": pid,
        "trade_no": trade_no,
        "out_trade_no": out_trade_no,
        "type": "alipay",
        "name": name,
        "money": money,
        "trade_status": trade_status,
    }
    params["sign"] = epay_sign(params, key)
    params["sign_type"] = "MD5"
    return params


def force_attempt_status(conn, attempt_id: str, status: str) -> None:
    """构造历史交错状态：旧尝试曾被判 FAILED、买家改用另一方式
    下单后旧单又在网关被支付——M-07-R1 禁换号后，两个不同方式的
    存活尝试只能经这种历史产生，测试以直接改状态模拟该历史。"""
    from sales_api.db import immediate

    with immediate(conn):
        conn.execute(
            "UPDATE payment_attempts SET attempt_status=? WHERE id=?",
            (status, attempt_id),
        )
