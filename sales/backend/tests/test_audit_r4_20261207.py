"""GPT 全审 A 组修复批 R4 返工（2026-12-07）定向**负向**测试。

R3 复核剩余四项中 Python 侧三项（A09-R3-A/B/C）的点名反例：
- A09-R3-A：生产安全门必须以 refresh=True 取权威域名映射直判
  存否——真实 StalwartClient 的进程内缓存先被一份不含生产域
  的映射灌满，服务器随后新增生产域，安全门若读缓存会得出
  「不存在」的错误放行结论；必须拒绝。映射获取失败同样拒绝，
  且必须能证明门确实发起了 refresh=True 的现取。
- A09-R3-B：实例身份引入服务器侧可读回的随机令牌。两个实例
  API URL、域名映射、对象 ID/名/domainId **全部相同**，仅令
  牌不同——旧登记不得授权删除新实例的对象；身份缺失（服务
  器上无令牌）时授权与清理一律拒绝。
- A09-R3-C：账户删除须核验 destroyed 确认/读回才销记——应答
  未明示 destroyed 且读回仍在、或 notDestroyed 时登记保留；
  逐条登记 instanceId 缺失（None）即不授权删除。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from sales_api.stalwart_client import StalwartClient

API_URL = "http://127.0.0.1:19080"
DOMAINS = {"d1": "p0.local"}


def _load_live_evidence():
    path = Path(__file__).resolve().parent / "live_evidence.py"
    spec = importlib.util.spec_from_file_location("live_evidence_r4", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeClientR4:
    """假 Stalwart 客户端（R4）：实例令牌/账户删除应答可编程。"""

    def __init__(self, domains=None, accounts=(), lists=(),
                 instance_token="a4a4a4a4a4a4a4a4a4a4a4a4a4a4a4a4",
                 account_destroy_mode="ok",
                 mapping_error=None):
        self._domains = dict(domains if domains is not None else DOMAINS)
        self._accounts = list(accounts)
        self._lists = list(lists)
        self.instance_token = instance_token
        self.account_destroy_mode = account_destroy_mode
        self.mapping_error = mapping_error
        self.destroyed_accounts: list[str] = []
        self.refresh_flags: list[bool] = []

    # -- 域名映射 --
    def domain_names(self, refresh=False):
        self.refresh_flags.append(refresh)
        if self.mapping_error is not None:
            raise self.mapping_error
        return dict(self._domains)

    def domain_id_for(self, name):
        for did, dname in self._domains.items():
            if dname == name:
                return did
        raise RuntimeError(f"域名不存在：{name}")

    # -- 对象读回 --
    def list_accounts(self):
        out = list(self._accounts)
        if self.instance_token is not None:
            out.insert(0, {
                "id": "identity-1", "name": "suzu-live-instance",
                "domainId": "d1",
                "description":
                    f"suzu-live-instance-token:{self.instance_token}",
                # R5/A09-R4-B：隔离权限面在位（与真校验口径一致）
                "permissions": {
                    "@type": "Merge",
                    "disabledPermissions": {
                        "authenticate": True, "emailReceive": True,
                    },
                },
            })
        return out

    def list_mailing_lists(self):
        return list(self._lists)

    # -- set 调用（删除核验路径） --
    def call(self, calls):
        method, args, tag = calls[0]
        destroy = list(args.get("destroy") or [])
        if method == "x:Account/set":
            if self.account_destroy_mode == "ok":
                self.destroyed_accounts.extend(destroy)
                self._accounts = [
                    a for a in self._accounts
                    if str(a["id"]) not in destroy]
                return [[method, {"destroyed": destroy,
                                  "notDestroyed": {}}, tag]]
            if self.account_destroy_mode == "refuse":
                return [[method, {
                    "destroyed": [],
                    "notDestroyed": {destroy[0]: {"type": "forbidden"}},
                }, tag]]
            # silent：应答既不确认 destroyed 也不报 notDestroyed，
            # 对象仍在——只有 notDestroyed 检查的旧口径会误销记。
            return [[method, {"destroyed": [], "notDestroyed": {}}, tag]]
        assert method == "x:MailingList/set"
        self._lists = [
            lst for lst in self._lists if str(lst["id"]) not in destroy]
        return [[method, {"destroyed": destroy,
                          "notDestroyed": {}}, tag]]


def _prep_le(tmp_path, monkeypatch, fake):
    le = _load_live_evidence()
    registry = tmp_path / "registry.json"
    monkeypatch.setattr(le, "REGISTRY_PATH", registry)
    monkeypatch.setenv("SALES_LIVE_TEST_INSTANCE", le.DOMAIN)
    monkeypatch.setenv("SALES_STALWART_API_URL", API_URL)
    le.CLIENT = fake
    return le, registry


ACCT = {"id": "acct-1", "name": "s2fix1", "domainId": "d1"}


# ---------------------------------------------------------------- A09-A

def test_a09r4a_gate_uses_refresh_true_authoritative_mapping(
        tmp_path, monkeypatch):
    """生产门必须现取权威映射：全程记录 refresh 标志，门执行的
    每次 domain_names 调用都必须是 refresh=True（不许读缓存）。"""
    fake = _FakeClientR4()
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._authorize_test_instance()
    assert fake.refresh_flags, "生产门从未取域名映射"
    assert all(fake.refresh_flags), (
        f"生产门存在 refresh=False 的映射读取：{fake.refresh_flags}")


def test_a09r4a_mapping_fetch_failure_fails_closed(tmp_path, monkeypatch):
    fake = _FakeClientR4(mapping_error=RuntimeError("connect reset"))
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def _real_client_with_mutable_domains():
    """真实 StalwartClient＋MockTransport：域名集合可变。

    handler 按 JMAP 方法名回放当前服务器状态——query 回 id 集
    合、get 回对象（含实例身份账户的 description 令牌）。
    """
    state = {
        "domains": {"d1": "p0.local"},
        "accounts": {
            "identity-1": {
                "id": "identity-1", "name": "suzu-live-instance",
                "domainId": "d1",
                "description":
                    "suzu-live-instance-token:"
                    "f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0",
                "permissions": {
                    "@type": "Merge",
                    "disabledPermissions": {
                        "authenticate": True, "emailReceive": True,
                    },
                },
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        method, args, tag = payload["methodCalls"][0]
        kind, _, op = method.partition("/")
        if op == "query":
            pool = state["domains"] if kind == "x:Domain" \
                else state["accounts"]
            ids = list(pool)
            return httpx.Response(200, json={"methodResponses": [
                [method, {"ids": ids, "total": len(ids),
                          "queryState": "s1"}, tag]]})
        if op == "get":
            pool = state["domains"] if kind == "x:Domain" \
                else state["accounts"]
            out = []
            for oid in args["ids"]:
                if kind == "x:Domain":
                    out.append({"id": oid, "name": state["domains"][oid]})
                else:
                    out.append(state["accounts"][oid])
            return httpx.Response(200, json={"methodResponses": [
                [method, {"list": out, "notFound": []}, tag]]})
        return httpx.Response(200, json={"methodResponses": [
            ["error", {"type": "unknownMethod"}, tag]]})

    client = StalwartClient(
        base_url=API_URL, username="admin", password="x",
        transport=httpx.MockTransport(handler),
    )
    return client, state


def test_a09r4a_real_client_stale_cache_cannot_clear_production_gate(
        tmp_path, monkeypatch):
    """GPT 点名反例（真实客户端缓存行为）：先用不含生产域的映
    射把真实客户端缓存灌满（domain_id_for 读缓存得出「生产域
    不存在」），服务器随后新增生产域——安全门若沿用缓存就会
    错误放行；refresh=True 权威直判必须拒绝。"""
    client, state = _real_client_with_mutable_domains()
    # 灌满缓存：此刻服务器确实没有生产域
    with pytest.raises(Exception):
        client.domain_id_for("nopei.com")
    assert client._domain_names == {"d1": "p0.local"}
    # 服务器状态变化：新增生产域（缓存仍是旧的）
    state["domains"]["d9"] = "nopei.com"
    # 缓存口径下仍会误判不存在——证明反例成立的前提
    with pytest.raises(Exception):
        client.domain_id_for("nopei.com")
    le, _ = _prep_le(tmp_path, monkeypatch, client)
    with pytest.raises(SystemExit):
        le._authorize_test_instance()
    # 对照：服务器撤下生产域后，同一客户端的安全门应放行
    del state["domains"]["d9"]
    assert le._authorize_test_instance()


# ---------------------------------------------------------------- A09-B

def test_a09r4b_same_fingerprint_different_token_not_authorized(
        tmp_path, monkeypatch):
    """GPT 点名反例：两个实例 API URL、域名映射、对象属性全部
    相同，仅服务器侧实例令牌不同——A 的登记不得授权删除 B 上
    同 ID/同名/同 domainId 的对象，也不得让 B 往 A 的登记集
    里写入新对象。"""
    fake_a = _FakeClientR4(
        accounts=[dict(ACCT)],
        instance_token="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    le, registry = _prep_le(tmp_path, monkeypatch, fake_a)
    le._register("accounts", "acct-1", "s2fix1", "d1")
    # 切到实例 B：除令牌外一切输入与 A 逐字相同（指纹相同）
    fake_b = _FakeClientR4(
        accounts=[dict(ACCT)],
        instance_token="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    le.CLIENT = fake_b
    le.cleanup()
    assert fake_b.destroyed_accounts == [], (
        "指纹相同、令牌不同的实例不得凭旧登记删除对象")
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "acct-1" in saved["accounts"], "跨实例不得销记他人登记"
    with pytest.raises(SystemExit):
        le._register("accounts", "acct-2", "s2other", "d1")


def test_a09r4b_missing_instance_token_refuses_authorization(
        tmp_path, monkeypatch):
    """服务器上读不到实例令牌（未注入/被抹除）：授权与清理一律
    拒绝——身份缺失不得以指纹相同为由放行。"""
    fake = _FakeClientR4(accounts=[dict(ACCT)], instance_token=None)
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    with pytest.raises(SystemExit):
        le._authorize_test_instance()
    with pytest.raises(SystemExit):
        le.cleanup()


def test_a09r4b_provision_establishes_identity_once(tmp_path, monkeypatch):
    """部署注入：无令牌时建立并读回核验；已有令牌时原样返回、
    绝不覆盖（覆盖＝悄悄换身份）。"""
    fake = _FakeClientR4(instance_token=None)
    created = {}

    def call(calls):
        # R5/A09-R4-B：建户改走 x:Account/set 全载荷（带隔离
        # permissions），夹具按新路径捕获载荷并回放创建确认。
        method, args, tag = calls[0]
        assert method == "x:Account/set" and "create" in args
        payload = args["create"]["new"]
        created.update(payload)
        fake.instance_token = payload["description"].split(":", 1)[1]
        return [[method, {
            "created": {"new": {"id": "identity-1"}},
            "notCreated": {},
        }, tag]]

    fake.call = call
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    token = le.provision_instance_identity()
    assert token and created["name"] == "suzu-live-instance"
    assert le._server_instance_token() == token
    # 再次调用：返回同一令牌，不再建户
    created.clear()
    assert le.provision_instance_identity() == token
    assert not created


# ---------------------------------------------------------------- A09-C

def test_a09r4c_account_destroy_unconfirmed_keeps_registry(
        tmp_path, monkeypatch):
    """账户删除应答未确认 destroyed 且读回仍在（silent）、或明
    确 notDestroyed（refuse）时：登记保留、不得销记；对照组确
    认 destroyed 时才销记。"""
    for mode in ("silent", "refuse"):
        fake = _FakeClientR4(accounts=[dict(ACCT)],
                             account_destroy_mode=mode)
        le, registry = _prep_le(tmp_path, monkeypatch, fake)
        le._register("accounts", "acct-1", "s2fix1", "d1")
        le.cleanup()
        saved = json.loads(registry.read_text(encoding="utf-8"))
        assert "acct-1" in saved["accounts"], (
            f"mode={mode}：删除未核验成功不得销记")
    fake = _FakeClientR4(accounts=[dict(ACCT)], account_destroy_mode="ok")
    le, registry = _prep_le(tmp_path, monkeypatch, fake)
    le._register("accounts", "acct-1", "s2fix1", "d1")
    le.cleanup()
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "acct-1" not in saved["accounts"]
    assert fake.destroyed_accounts == ["acct-1"]


def test_a09r4c_entry_without_instance_id_not_authorized(
        tmp_path, monkeypatch):
    """逐条登记缺失 instanceId（旧登记形态）：顶层绑定即使与当
    前实例一致，该条也必须严格拒绝删除并保留登记——接受 None
    即漏洞（R3 旧口径 `not in (None, identity)`）。"""
    fake = _FakeClientR4(accounts=[dict(ACCT)])
    le, registry = _prep_le(tmp_path, monkeypatch, fake)
    identity = le._authorize_test_instance()
    registry.write_text(json.dumps({
        "instanceId": identity,
        "accounts": {
            "acct-1": {"name": "s2fix1", "domainId": "d1"},
        },
        "lists": {},
    }), encoding="utf-8")
    le.cleanup()
    assert fake.destroyed_accounts == [], (
        "逐条 instanceId 缺失不得授权删除")
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert "acct-1" in saved["accounts"], "未授权条目必须保留登记"
