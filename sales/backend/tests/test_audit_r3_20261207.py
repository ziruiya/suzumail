"""GPT 全审 A 组修复批 R3 返工（2026-12-07）定向**负向**测试。

R2 复核剩余五组中，Python 侧两组的点名反例：
- A03-R2：公开 HTTP 横幅入口必须强制非空 account_email 并核验
  归属——真实 HTTP 路由层验证：缺失字段、空串、空白串一律不
  得进入内部兼容分支（状态回 invalid、重发回 409）；无 outbox
  登记（无预定投递对象）的句柄在路由层同样 invalid。正确账
  户为对照组，必须正常 pending/重发成功，证明不是全拒。
- A09-R2：live_evidence 三处 fail-closed——①生产域查询异常
  （传输失败/方法错误等不确定结果）一律拒绝，只有权威不存
  在才放行；②登记绑定经核验的实例身份，跨实例（同 ID/同名/
  同 domainId）不得误授权清理或登记；③列表删除未核验成功
  （notDestroyed）时登记保留，核验成功才销记。
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sales_api import capacity, inventory, verification
from sales_api.app import create_app
from sales_api.db import connect
from sales_api.payments import PaymentConfig
from sales_api.seed_data import seed_all
from sales_api.stalwart_client import StalwartMethodError, StalwartUnavailable

from jmap_emulator import JmapEmulator, make_client

PID = "2001"
KEY = "test-key-r3"
OWNER_BOX = "ownerbox@p0.local"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _EmptySource:
    def list_occupied(self):
        return []

    def source_version(self):
        return "v-test"


class _FakeDisk:
    def total_bytes(self) -> int:
        return 200_000_000_000

    def used_bytes(self) -> int:
        return 10_000_000_000


def _admission_provider(conn, now):
    from sales_api.committed import admission_inputs, committed_snapshot

    snapshot = committed_snapshot(conn, 0, now)
    inputs = admission_inputs(
        snapshot, host_ok=True, backup_ok=True, relay_ok=True)
    return _FakeDisk(), inputs


@pytest.fixture()
def http_stack(tmp_path):
    db_path = tmp_path / "sales.db"
    seed_all(db_path, _now())
    conn = connect(db_path)
    try:
        capacity.set_config(conn, "sales_enabled", "true")
        inventory.sync_inventory(conn, _EmptySource(), _now())
        from sales_api import risk as _risk

        for _key in _risk.LIMIT_DEFAULTS:
            capacity.set_config(conn, _key, "1000000")
    finally:
        conn.close()
    emulator = JmapEmulator()
    emulator.domains = {"b": "nopei.com", "e": "other.test"}
    stalwart = make_client(emulator)
    app = create_app(
        db_path,
        PaymentConfig(pid=PID, key=KEY, api_base="https://pay.invalid/"),
        mock_gateway=True,
        admission_provider=_admission_provider,
        password_changer=stalwart.set_password_hash,
        cookie_secure=False,
    )
    return {"client": TestClient(app), "db_path": db_path}


def _issue_marker(db_path, deliver_to=OWNER_BOX):
    """签发一枚标记：deliver_to 给定时生成 INBOX outbox 登记。"""
    conn = connect(db_path)
    try:
        customer = verification.create_customer(conn, _now())
        identity = verification.get_or_create_identity(
            conn, customer, "owner@example.com", _now())
        issued_at = _now() - timedelta(seconds=120)  # 过重发冷却
        if deliver_to:
            verification.start_verification(
                conn, identity["id"], issued_at, also_deliver_to=deliver_to)
        else:
            verification.start_verification(conn, identity["id"], issued_at)
        return verification.latest_marker_id(conn, identity["id"])
    finally:
        conn.close()


# ---------------------------------------------------------------- A03

def test_a03r2_status_route_rejects_missing_or_empty_account_email(http_stack):
    marker = _issue_marker(http_stack["db_path"])
    client = http_stack["client"]
    # 对照：正确账户邮箱 → 真实状态 pending
    resp = client.post(
        "/api/v1/sales/recovery-banner/status",
        json={"marker_id": marker, "account_email": OWNER_BOX},
    )
    assert resp.status_code == 200 and resp.json()["state"] == "pending"
    # 反例：缺失字段——R2 时退回兼容分支直接回 pending（绕过）
    resp = client.post(
        "/api/v1/sales/recovery-banner/status", json={"marker_id": marker})
    assert resp.status_code == 200 and resp.json() == {"state": "invalid"}
    # 反例：空串
    resp = client.post(
        "/api/v1/sales/recovery-banner/status",
        json={"marker_id": marker, "account_email": ""},
    )
    assert resp.json() == {"state": "invalid"}
    # 反例：纯空白
    resp = client.post(
        "/api/v1/sales/recovery-banner/status",
        json={"marker_id": marker, "account_email": "   "},
    )
    assert resp.json() == {"state": "invalid"}


def test_a03r2_status_route_no_delivery_record_is_invalid(http_stack):
    """令牌存在但从未生成标记信（无 outbox 登记）：路由层即使
    声称了账户邮箱也只能 invalid（预定投递对象不存在）。"""
    marker = _issue_marker(http_stack["db_path"], deliver_to=None)
    resp = http_stack["client"].post(
        "/api/v1/sales/recovery-banner/status",
        json={"marker_id": marker, "account_email": OWNER_BOX},
    )
    assert resp.status_code == 200 and resp.json() == {"state": "invalid"}


def test_a03r2_resend_route_rejects_missing_or_empty_account_email(http_stack):
    marker = _issue_marker(http_stack["db_path"])
    client = http_stack["client"]
    # 反例：缺失字段 → 409（R2 时可绕过归属核验直接重发）
    resp = client.post(
        "/api/v1/sales/recovery-banner/resend", json={"marker_id": marker})
    assert resp.status_code == 409, resp.text
    # 反例：空串 → 409
    resp = client.post(
        "/api/v1/sales/recovery-banner/resend",
        json={"marker_id": marker, "account_email": ""},
    )
    assert resp.status_code == 409, resp.text
    # 对照：正确账户邮箱 → 重发成功并回后继句柄
    resp = client.post(
        "/api/v1/sales/recovery-banner/resend",
        json={"marker_id": marker, "account_email": OWNER_BOX},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "pending"
    assert resp.json()["marker_id"] and resp.json()["marker_id"] != marker


# ---------------------------------------------------------------- A09

def _load_live_evidence():
    path = Path(__file__).resolve().parent / "live_evidence.py"
    spec = importlib.util.spec_from_file_location("live_evidence_r3", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeClientR3:
    """假 Stalwart 客户端（R3）：域名映射/删除应答可编程。"""

    def __init__(self, domains, accounts=(), lists=(),
                 prod_error=None, destroy_mode="ok",
                 instance_token="a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3"):
        self._domains = dict(domains)  # domainId -> name
        self._accounts = list(accounts)
        self._lists = list(lists)
        self.prod_error = prod_error
        self.destroy_mode = destroy_mode
        self.instance_token = instance_token
        self.deleted_accounts: list[str] = []

    def domain_names(self, refresh=False):
        # R4/A09-R3-A：生产门改走 refresh=True 权威映射——查询
        # 异常在此抛出（旧夹具只在 domain_id_for 抛，已随门改）。
        if self.prod_error is not None:
            raise self.prod_error
        return dict(self._domains)

    def domain_id_for(self, name):
        if name == "nopei.com" and self.prod_error is not None:
            raise self.prod_error
        for did, dname in self._domains.items():
            if dname == name:
                return did
        # 与真实客户端一致的唯一结论性错误（权威不存在）
        raise RuntimeError(f"域名不存在：{name}")

    def list_accounts(self):
        # R4/A09-R3-B：含部署时注入的实例身份账户（服务器侧令牌）
        if self.instance_token is None:
            return list(self._accounts)
        identity = {
            "id": "identity-1", "name": "suzu-live-instance",
            # R5/A09-R4-B：domainId 按本假实例的域名映射派生
            # （映射中测试域的 id），令牌为合法 32-hex 格式，
            # 隔离权限面在位——与真校验口径一致。
            "domainId": next(
                did for did, dname in self._domains.items()
                if dname == "p0.local"
            ),
            "description":
                f"suzu-live-instance-token:{self.instance_token}",
            "permissions": {
                "@type": "Merge",
                "disabledPermissions": {
                    "authenticate": True, "emailReceive": True,
                },
            },
        }
        return [identity, *self._accounts]

    def list_mailing_lists(self):
        return list(self._lists)

    def delete_account(self, obj_id):
        self.deleted_accounts.append(obj_id)
        self._accounts = [
            a for a in self._accounts if str(a["id"]) != obj_id]

    def call(self, calls):
        method, args, _tag = calls[0]
        if method == "x:Account/set":
            # R4/A09-R3-C：账户删除走 set 应答 destroyed 核验
            destroy = list(args.get("destroy") or [])
            self.deleted_accounts.extend(destroy)
            self._accounts = [
                a for a in self._accounts
                if str(a["id"]) not in destroy]
            return [[method, {"destroyed": destroy,
                              "notDestroyed": {}}, _tag]]
        assert method == "x:MailingList/set"
        destroy = list(args.get("destroy") or [])
        if self.destroy_mode == "ok":
            self._lists = [
                lst for lst in self._lists
                if str(lst["id"]) not in destroy]
            out = {"destroyed": destroy, "notDestroyed": {}}
        else:  # notDestroyed：服务器明确拒绝删除
            out = {
                "destroyed": [],
                "notDestroyed": {destroy[0]: {"type": "forbidden"}},
            }
        return [["x:MailingList/set", out, "d"]]


def _prep_le(tmp_path, monkeypatch, fake, api_url="http://127.0.0.1:19080"):
    le = _load_live_evidence()
    registry = tmp_path / "registry.json"
    monkeypatch.setattr(le, "REGISTRY_PATH", registry)
    monkeypatch.setenv("SALES_LIVE_TEST_INSTANCE", le.DOMAIN)
    monkeypatch.setenv("SALES_STALWART_API_URL", api_url)
    le.CLIENT = fake
    return le, registry


def test_a09r2_production_query_errors_fail_closed(tmp_path, monkeypatch):
    """生产域查询的任何不确定异常（传输失败/方法错误）都不得
    被解释为「生产域不存在」——必须拒绝（SystemExit）。"""
    for err in (
        StalwartUnavailable("传输失败：ConnectError"),
        StalwartMethodError("方法级错误：invalidArguments"),
        RuntimeError("unexpected parse failure"),
    ):
        le, _ = _prep_le(
            tmp_path, monkeypatch, _FakeClientR3({"d1": "p0.local"},
                                                 prod_error=err))
        with pytest.raises(SystemExit):
            le._authorize_test_instance()
    # 对照：权威不存在（结论性错误）→ 放行并返回实例身份
    le, _ = _prep_le(
        tmp_path, monkeypatch, _FakeClientR3({"d1": "p0.local"}))
    assert le._authorize_test_instance()


def test_a09r2_cross_instance_registry_not_authorized(tmp_path, monkeypatch):
    """实例 A 登记的对象，切到实例 B（同 ID/同名/同 domainId
    的对象在 B 上也存在）后：B 不得删除它、不得往 A 的登记里
    写入新对象——登记绑定实例身份，跨实例不构成授权。"""
    acct = {"id": "acct-1", "name": "s2fix1", "domainId": "dX"}
    fake_a = _FakeClientR3({"dA": "p0.local"}, accounts=[acct])
    le, registry = _prep_le(tmp_path, monkeypatch, fake_a,
                            api_url="http://127.0.0.1:19080")
    le._register("accounts", "acct-1", "s2fix1", "dX")
    # 切换实例 B（模拟新进程连到另一台测试服务器）：同 ID/名/
    # domainId 的对象在 B 上同样存在——旧口径会误删。
    fake_b = _FakeClientR3({"dB": "p0.local"}, accounts=[dict(acct)])
    le.CLIENT = fake_b
    le._INSTANCE_ID = None  # 新进程：实例身份重新核验
    monkeypatch.setenv("SALES_STALWART_API_URL", "http://127.0.0.1:29080")
    le.cleanup()
    assert fake_b.deleted_accounts == []
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "acct-1" in saved["accounts"], "跨实例不得销记他人登记"
    # B 也不得往 A 的登记集里登记新对象
    with pytest.raises(SystemExit):
        le._register("accounts", "acct-2", "s2other", "dX")


def test_a09r2_list_destroy_not_verified_keeps_registry(tmp_path, monkeypatch):
    """列表删除被服务器明确拒绝（notDestroyed）时：登记保留、
    对象不销记；对照组核验成功（destroyed）时才销记。"""
    lst = {"id": "list-1", "name": "s2fixlist", "domainId": "d1"}
    fake = _FakeClientR3({"d1": "p0.local"}, lists=[lst],
                         destroy_mode="refuse")
    le, registry = _prep_le(tmp_path, monkeypatch, fake)
    le._register("lists", "list-1", "s2fixlist", "d1")
    le.cleanup()
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "list-1" in saved["lists"], "删除未核验成功不得销记"
    # 对照：服务器确认 destroyed → 销记
    fake.destroy_mode = "ok"
    le.cleanup()
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "list-1" not in saved["lists"]
