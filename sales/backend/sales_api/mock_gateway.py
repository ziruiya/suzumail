"""模拟支付网关（仅测试环境，SALES-04）。

用途：无真实 cilipay pid 时在测试环境跑通「下单→收银台→异步通知
→自动开通」全链。实现 cilipay 经典协议的服务端一侧：
- mapi.php：验签后建网关订单，返回 payurl 指向本站测试收银台；
- api.php act=order：查单（status 0/1）；
- api.php act=refund：直接成功（code=0）；
- 测试收银台：用户点「支付成功」→按协议拼装带正确签名的 notify
  参数，交给 app 的真实 handle_notify 处理（与生产通知同一代码
  路径，只差传输层）；点「支付失败」→不通知，订单保持待支付。

生产环境绝不启用：app.create_app 仅在显式传入 mock_gateway 时才
挂载本模块的 transport 与收银台路由，收银台页面带「测试网关」
明示标识，不冒充真实收银台（UI-09）。
"""

from __future__ import annotations

import itertools
import threading

from .payments import PaymentConfig, epay_sign, format_money, verify_sign


class MockGateway:
    def __init__(self, config: PaymentConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._orders: dict[str, dict] = {}
        self._seq = itertools.count(1)

    # ---------------------------------------------------------- transport

    def transport(self, method: str, url: str, params: dict) -> dict:
        if url.endswith("mapi.php"):
            return self._mapi(params)
        if "api.php" in url:
            act = params.get("act") or ("refund" if "act=refund" in url else "order")
            if act == "refund":
                return {"code": 0, "msg": "退款成功（模拟网关）"}
            return self._query(params)
        return {"code": -1, "msg": "mock gateway: unknown endpoint"}

    def _mapi(self, params: dict) -> dict:
        if str(params.get("pid")) != self.config.pid:
            return {"code": -1, "msg": "商户不存在（模拟网关）"}
        if not verify_sign({k: str(v) for k, v in params.items()}, self.config.key):
            return {"code": -1, "msg": "签名失败（模拟网关）"}
        out_trade_no = str(params["out_trade_no"])
        with self._lock:
            existing = self._orders.get(out_trade_no)
            if existing is not None:
                trade_no = existing["trade_no"]
            else:
                trade_no = f"MOCK{next(self._seq):012d}"
                self._orders[out_trade_no] = {
                    "trade_no": trade_no,
                    "type": str(params.get("type") or "alipay"),
                    "name": str(params.get("name") or ""),
                    "money": str(params.get("money") or ""),
                    "paid": False,
                }
        return {
            "code": 1,
            "msg": "下单成功（模拟网关）",
            "trade_no": trade_no,
            "payurl": f"/mock-cashier/{out_trade_no}",
        }

    def _query(self, params: dict) -> dict:
        if str(params.get("pid")) != self.config.pid or str(params.get("key")) != self.config.key:
            return {"code": -1, "msg": "商户校验失败（模拟网关）"}
        out_trade_no = str(params.get("out_trade_no") or "")
        with self._lock:
            order = self._orders.get(out_trade_no)
            if order is None:
                return {"code": -3, "msg": "订单不存在（模拟网关）"}
            return {
                "code": 1,
                "msg": "查询成功（模拟网关）",
                "trade_no": order["trade_no"],
                "out_trade_no": out_trade_no,
                "money": order["money"],
                "status": 1 if order["paid"] else 0,
            }

    # ------------------------------------------------------------ cashier

    def cashier_order(self, out_trade_no: str) -> dict | None:
        with self._lock:
            order = self._orders.get(out_trade_no)
            return dict(order) if order is not None else None

    def build_success_notify(self, out_trade_no: str) -> dict | None:
        """标记已付并拼装协议 notify 参数（签名真实，处理走生产路径）。"""
        with self._lock:
            order = self._orders.get(out_trade_no)
            if order is None:
                return None
            order["paid"] = True
            params = {
                "pid": self.config.pid,
                "trade_no": order["trade_no"],
                "out_trade_no": out_trade_no,
                "type": order["type"],
                "name": order["name"],
                "money": order["money"],
                "trade_status": "TRADE_SUCCESS",
            }
        params["sign"] = epay_sign(params, self.config.key)
        params["sign_type"] = "MD5"
        return params

    def expected_money(self, amount_minor: int) -> str:
        return format_money(amount_minor)
