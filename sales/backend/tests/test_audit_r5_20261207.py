"""GPT 全审 A 组修复批 R5 返工（2026-12-07）定向**负向**测试。

唯一残余 A09-R4-B（P2）的三处子项点名反例：
- 身份账户隔离未真正实现：普通 User＋密码凭据建户、随机口令
  不保存/quota=0 都不构成禁用——读回校验必须以 permissions
  显式停用 authenticate＋emailReceive 为隔离成立条件，缺一
  即身份不成立；provision 建户载荷必须带该隔离。
- 令牌读回校验不严：同名账户必须恰一个、必须属指定测试域、
  令牌必须符合 32 位 hex 格式——旧夹具式 tok-r2/tok-r3 占位
  令牌、重名、异域、格式不符一律身份缺失。
- provision 入口保护：provision_instance_identity 自身必须过
  正向授权＋生产硬拒，不依赖 main() 调用顺序——未声明测试实
  例/目标托管生产域时，建户调用一次都不许发生；已存在校验
  不过的同名账户时拒绝，不许覆盖或悄悄修复。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

API_URL = "http://127.0.0.1:19080"
DOMAINS = {"d1": "p0.local"}
VALID_TOKEN = "a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5a5"
ISOLATION = {
    "@type": "Merge",
    "disabledPermissions": {
        "authenticate": True, "emailReceive": True,
    },
}


def _load_live_evidence():
    path = Path(__file__).resolve().parent / "live_evidence.py"
    spec = importlib.util.spec_from_file_location("live_evidence_r5", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _identity_account(token=VALID_TOKEN, domain_id="d1",
                      permissions=ISOLATION, acct_id="identity-1"):
    acct = {
        "id": acct_id, "name": "suzu-live-instance",
        "domainId": domain_id,
        "description": f"suzu-live-instance-token:{token}",
    }
    if permissions is not None:
        acct["permissions"] = permissions
    return acct


class _FakeClientR5:
    """假 Stalwart 客户端（R5）：身份账户形态全可编程，建户载荷
    捕获，创建后按载荷把账户放回读回集合（模拟服务器落盘）。"""

    def __init__(self, domains=None, identity_accounts="default",
                 hosts_production=False):
        self._domains = dict(domains if domains is not None else DOMAINS)
        if hosts_production:
            self._domains["d9"] = "nopei.com"
        if identity_accounts == "default":
            self._identity = [_identity_account()]
        elif identity_accounts is None:
            self._identity = []
        else:
            self._identity = list(identity_accounts)
        self.created_payloads: list[dict] = []

    def domain_names(self, refresh=False):
        return dict(self._domains)

    def domain_id_for(self, name):
        for did, dname in self._domains.items():
            if dname == name:
                return did
        raise RuntimeError(f"域名不存在：{name}")

    def list_accounts(self):
        return list(self._identity)

    def call(self, calls):
        method, args, tag = calls[0]
        assert method == "x:Account/set"
        if "create" in args:
            payload = dict(args["create"]["new"])
            self.created_payloads.append(payload)
            self._identity = [_identity_account(
                token=payload["description"].split(":", 1)[1],
                domain_id=payload["domainId"],
                permissions=payload.get("permissions"),
            )]
            return [[method, {
                "created": {"new": {"id": "identity-1"}},
                "notCreated": {},
            }, tag]]
        raise AssertionError(f"未预期的 set 调用：{args}")


def _prep_le(tmp_path, monkeypatch, fake, declare=True):
    le = _load_live_evidence()
    registry = tmp_path / "registry.json"
    monkeypatch.setattr(le, "REGISTRY_PATH", registry)
    if declare:
        monkeypatch.setenv("SALES_LIVE_TEST_INSTANCE", le.DOMAIN)
    else:
        monkeypatch.delenv("SALES_LIVE_TEST_INSTANCE", raising=False)
    monkeypatch.setenv("SALES_STALWART_API_URL", API_URL)
    le.CLIENT = fake
    return le, registry


# ------------------------------------------------------------ 令牌严校验

@pytest.mark.parametrize("bad_token", [
    "tok-r2",            # 旧夹具占位令牌（GPT 点名）
    "tok-r3",
    "a" * 31,            # 长度不足
    "a" * 33,            # 长度超限
    "A" * 32,            # 大写 hex（token_hex 只产小写）
    "g" * 32,            # 非 hex 字符
    "",                  # 空令牌
])
def test_r5_malformed_token_is_identity_missing(
        tmp_path, monkeypatch, bad_token):
    fake = _FakeClientR5(
        identity_accounts=[_identity_account(token=bad_token)])
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._server_instance_token() is None
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def test_r5_duplicate_identity_accounts_refused(tmp_path, monkeypatch):
    """同名身份账户出现两个（哪怕各自形态都合法）：唯一性不
    成立即身份缺失——不得取其一冒充已核验身份。"""
    fake = _FakeClientR5(identity_accounts=[
        _identity_account(acct_id="identity-1"),
        _identity_account(
            token="b5b5b5b5b5b5b5b5b5b5b5b5b5b5b5b5",
            acct_id="identity-2"),
    ])
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._server_instance_token() is None
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def test_r5_identity_account_in_wrong_domain_refused(
        tmp_path, monkeypatch):
    """身份账户挂在别的域下（domainId 经权威映射解析不到测试
    域）：令牌再合法也不是本测试实例的身份。"""
    domains = {"d1": "p0.local", "d2": "other.local"}
    fake = _FakeClientR5(
        domains=domains,
        identity_accounts=[_identity_account(domain_id="d2")])
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._server_instance_token() is None
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


@pytest.mark.parametrize("permissions", [
    None,  # permissions 字段整体缺失（R4 前的普通 User 形态）
    {"@type": "Inherit"},
    {"@type": "Merge", "disabledPermissions": {"authenticate": True}},
    {"@type": "Merge", "disabledPermissions": {"emailReceive": True}},
    {"@type": "Merge", "disabledPermissions": {
        "authenticate": False, "emailReceive": True}},
])
def test_r5_identity_account_without_isolation_refused(
        tmp_path, monkeypatch, permissions):
    """隔离未真正成立（未停用/只停一项/停用值为假）：随机口令
    与 quota 都不在校验面内，permissions 缺一即身份缺失。"""
    fake = _FakeClientR5(
        identity_accounts=[_identity_account(permissions=permissions)])
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._server_instance_token() is None
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def test_r5_valid_isolated_identity_accepted(tmp_path, monkeypatch):
    """正对照：唯一、同域、合法令牌、隔离双项在位——授权通过
    且身份摘要稳定可复算。"""
    fake = _FakeClientR5()
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    assert le._server_instance_token() == VALID_TOKEN
    identity = le._authorize_test_instance()
    assert identity and identity == le._authorize_test_instance()


# ------------------------------------------------------------ 注入入口门

def test_r5_provision_requires_positive_authorization(
        tmp_path, monkeypatch):
    """未声明测试实例时直接调用 provision（绕过 main 顺序）：
    函数自身必须拒绝，且建户调用一次都不许发生。"""
    fake = _FakeClientR5(identity_accounts=None)
    le, _ = _prep_le(tmp_path, monkeypatch, fake, declare=False)
    with pytest.raises(SystemExit):
        le.provision_instance_identity()
    assert fake.created_payloads == []


def test_r5_provision_refuses_production_hosting_server(
        tmp_path, monkeypatch):
    """目标服务器实际托管生产域：provision 自身的生产硬拒必
    须先于任何建户动作。"""
    fake = _FakeClientR5(identity_accounts=None, hosts_production=True)
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    with pytest.raises(SystemExit):
        le.provision_instance_identity()
    assert fake.created_payloads == []


def test_r5_provision_refuses_existing_unverifiable_identity(
        tmp_path, monkeypatch):
    """同名账户已存在但校验不过（无隔离的旧形态）：拒绝，不
    许覆盖、也不许悄悄补权限把它「修复」成合法身份。"""
    fake = _FakeClientR5(
        identity_accounts=[_identity_account(permissions=None)])
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    with pytest.raises(SystemExit):
        le.provision_instance_identity()
    assert fake.created_payloads == []


def test_r5_provision_creates_isolated_identity(tmp_path, monkeypatch):
    """部署注入正路径：建户载荷必须带 permissions 隔离（停用
    authenticate＋emailReceive）、令牌为 32-hex 且与返回值一
    致、读回严校验通过；再次调用不重复建户。"""
    fake = _FakeClientR5(identity_accounts=None)
    le, _ = _prep_le(tmp_path, monkeypatch, fake)
    token = le.provision_instance_identity()
    assert len(fake.created_payloads) == 1
    payload = fake.created_payloads[0]
    assert payload["name"] == "suzu-live-instance"
    assert payload["domainId"] == "d1"
    disabled = payload["permissions"]["disabledPermissions"]
    assert disabled == {"authenticate": True, "emailReceive": True}
    assert payload["description"] == f"suzu-live-instance-token:{token}"
    assert len(token) == 32 and all(
        c in "0123456789abcdef" for c in token)
    assert le._server_instance_token() == token
    # 已有合法身份：原样返回，不再建户
    assert le.provision_instance_identity() == token
    assert len(fake.created_payloads) == 1
    # 登记文件未被注入动作污染
    registry = tmp_path / "registry.json"
    assert not registry.exists() or json.loads(
        registry.read_text(encoding="utf-8"))["accounts"] == {}
