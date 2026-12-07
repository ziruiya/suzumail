"""GPT 全审 A 组修复批 R2 返工（2026-12-07）定向**负向**测试。

GPT 终审明示：本轮重点是针对 A01–A09 反例的可重复负向测试——
错误状态、迟到结果、错误资源无法绕过保护，不是堆成功路径。

覆盖：
- A01（M1-38）：冷却双层并存——他 identity 的已消费新令牌不得
  掩盖本 identity 尚在冷却内的未消费令牌；相同 created_at 下
  排序确定性；合法同邮箱第二单（已消费豁免）继续通过。
- A03（M6-4）：标记归属由服务端可信投递记录核验——伪造标记
  （无投递记录）/错误账户声称一律 invalid，错误账户触发不了
  重发；正确账户正常。
- A09（M2-35）：live_evidence 正向授权缺失即拒；经 IP/localhost
  连入实际托管生产域的服务器即拒（不靠 URL 字符串）；清理只
  删创建登记中的对象 ID，同名未登记者绝不删。
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from sales_api import storefront as sf
from sales_api import verification
from sales_api.db import immediate, utc_iso

from conftest import NOW


def _insert_token(conn, identity_id, created_at, consumed_at=None,
                  token_id=None):
    tid = token_id or uuid.uuid4().hex
    with immediate(conn):
        conn.execute(
            "INSERT INTO verification_tokens (id, recovery_identity_id, "
            "purpose, token_hash, expires_at, created_at, consumed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                tid,
                identity_id,
                verification.PURPOSE_RECOVERY_VERIFY,
                uuid.uuid4().hex,
                utc_iso(created_at + timedelta(hours=72)),
                utc_iso(created_at),
                utc_iso(consumed_at) if consumed_at else None,
            ),
        )
    return tid


def _two_identities(conn, email="dual@example.com"):
    cust_a = verification.create_customer(conn, NOW)
    ident_a = verification.get_or_create_identity(conn, cust_a, email, NOW)
    cust_b = verification.create_customer(conn, NOW)
    ident_b = verification.get_or_create_identity(conn, cust_b, email, NOW)
    return ident_a, ident_b


# ---------------------------------------------------------------- A01

def test_a01_identity_cooldown_not_masked_by_other_identity_consumed(conn):
    """反例：全局最新令牌属另一 identity 且已消费，旧单层邮箱查
    询据此豁免——但本 identity 尚有 20 秒前签发、未消费的令牌，
    新签发会把它提前作废。双层口径下 identity 层必须独立拒绝。"""
    ident_a, ident_b = _two_identities(conn)
    # A 的未消费令牌（20 秒前）
    _insert_token(conn, ident_a["id"], NOW - timedelta(seconds=20))
    # B 的更新令牌（10 秒前）且已消费——全局最新，但与 A 无关
    _insert_token(
        conn, ident_b["id"], NOW - timedelta(seconds=10),
        consumed_at=NOW - timedelta(seconds=5),
    )
    with pytest.raises(verification.CooldownError):
        verification.start_verification(conn, ident_a["id"], NOW)


def test_a01_same_timestamp_ordering_is_deterministic(conn):
    """相同 created_at：未消费令牌无论 id 大小都必须被冷却层选
    中（ORDER BY created_at DESC, id DESC＋未消费过滤确定）。"""
    ident_a, _ = _two_identities(conn, "ts@example.com")
    # 同一时刻两枚：一枚已消费（id 大）、一枚未消费（id 小）
    _insert_token(conn, ident_a["id"], NOW - timedelta(seconds=10),
                  consumed_at=NOW - timedelta(seconds=9),
                  token_id="f" * 32)
    _insert_token(conn, ident_a["id"], NOW - timedelta(seconds=10),
                  token_id="0" * 32)
    with pytest.raises(verification.CooldownError):
        verification.start_verification(conn, ident_a["id"], NOW)
    # 反向 id 分配再验一次：结论必须相同（确定性）。
    ident_c, _ = _two_identities(conn, "ts2@example.com")
    _insert_token(conn, ident_c["id"], NOW - timedelta(seconds=10),
                  consumed_at=NOW - timedelta(seconds=9),
                  token_id="0" * 31 + "1")
    _insert_token(conn, ident_c["id"], NOW - timedelta(seconds=10),
                  token_id="f" * 31 + "1")
    with pytest.raises(verification.CooldownError):
        verification.start_verification(conn, ident_c["id"], NOW)


def test_a01_legit_second_purchase_still_passes(conn):
    """合法同邮箱第二单：第一单令牌已消费（持有者已证明控制
    权），第二单 identity 立即签发必须通过（GPT APPROVED 口径）。"""
    ident_a, ident_b = _two_identities(conn, "second@example.com")
    token = verification.start_verification(conn, ident_a["id"], NOW)
    assert verification.confirm_verification(conn, token, NOW) == ident_a["id"]
    # 同一时刻、另一 identity（第二单）签发：无任何未消费令牌在
    # 冷却内 → 必须放行。
    verification.start_verification(conn, ident_b["id"], NOW)


def test_a01_mailbox_layer_still_blocks_cross_identity(conn):
    """邮箱层保留：A 的未消费令牌在冷却内，B（同邮箱）签发拒绝。"""
    ident_a, ident_b = _two_identities(conn, "mbox@example.com")
    verification.start_verification(conn, ident_a["id"], NOW)
    with pytest.raises(verification.CooldownError):
        verification.start_verification(
            conn, ident_b["id"], NOW + timedelta(seconds=30))


# ---------------------------------------------------------------- A03

def _issued_marker(conn, deliver_to="buyer@p0.local"):
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "owner@example.com", NOW)
    verification.start_verification(
        conn, identity["id"], NOW, also_deliver_to=deliver_to)
    return verification.latest_marker_id(conn, identity["id"])


def test_a03_status_bound_to_delivery_account(conn):
    marker = _issued_marker(conn)
    # 正确账户（标记信真实投递到的邮箱）→ 真实状态
    out = verification.marker_status_for_account(
        conn, marker, "buyer@p0.local", NOW)
    assert out["state"] == "pending"
    # 错误账户声称发现同一句柄（伪造标记信场景）→ invalid，
    # 不泄露真实状态
    out = verification.marker_status_for_account(
        conn, marker, "attacker@evil.example", NOW)
    assert out == {"state": "invalid"}


def test_a03_forged_marker_without_delivery_record_is_invalid(conn):
    """令牌存在但从未生成标记信（无投递记录）：任何账户声称在
    邮箱里发现它都不成立 → invalid。"""
    customer = verification.create_customer(conn, NOW)
    identity = verification.get_or_create_identity(
        conn, customer, "nodlv@example.com", NOW)
    verification.start_verification(conn, identity["id"], NOW)
    marker = verification.latest_marker_id(conn, identity["id"])
    out = verification.marker_status_for_account(
        conn, marker, "buyer@p0.local", NOW)
    assert out == {"state": "invalid"}
    # 完全虚构的句柄同样 invalid
    out = verification.marker_status_for_account(
        conn, "ab" * 16, "buyer@p0.local", NOW)
    assert out == {"state": "invalid"}


def test_a03_resend_rejected_from_wrong_account(conn):
    marker = _issued_marker(conn)
    later = NOW + timedelta(seconds=61)
    with pytest.raises(sf.StorefrontError):
        sf.resend_recovery_confirmation(
            conn, marker, later, account_email="attacker@evil.example")
    # 正确账户可正常重发并拿到后继
    out = sf.resend_recovery_confirmation(
        conn, marker, later, account_email="buyer@p0.local")
    assert out["state"] == "pending"
    assert out["marker_id"] and out["marker_id"] != marker


# ---------------------------------------------------------------- A09

def _load_live_evidence():
    path = Path(__file__).resolve().parent / "live_evidence.py"
    spec = importlib.util.spec_from_file_location("live_evidence_r2", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeClient:
    """假 Stalwart 客户端：记录删除调用，domain 状态可编程。"""

    def __init__(self, hosts_production=False, accounts=(), lists=()):
        self.hosts_production = hosts_production
        self._accounts = list(accounts)
        self._lists = list(lists)
        self.deleted_accounts: list[str] = []
        self.destroyed_lists: list[str] = []

    def domain_id_for(self, name):
        if name == "nopei.com" and self.hosts_production:
            return "prod-domain-id"
        if name == "p0.local":
            return "test-domain-id"
        raise RuntimeError(f"域名不存在：{name}")

    def domain_names(self, refresh=False):
        # R4/A09-R3-A：生产门改走 refresh=True 权威映射直判
        out = {"test-domain-id": "p0.local"}
        if self.hosts_production:
            out["prod-domain-id"] = "nopei.com"
        return out

    def list_accounts(self):
        # R4/A09-R3-B：含部署时注入的实例身份账户（服务器侧令牌）
        identity = {
            "id": "identity-1", "name": "suzu-live-instance",
            "domainId": "test-domain-id",
            # R5/A09-R4-B：合法 32-hex 令牌＋隔离权限面在位
            "description":
                "suzu-live-instance-token:"
                "a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2a2",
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

    def call(self, calls):
        # R4/A09-R3-C：账户删除改走 set 应答 destroyed 核验路径
        method, args, tag = calls[0]
        destroy = list(args.get("destroy") or [])
        if method == "x:Account/set":
            self.deleted_accounts.extend(destroy)
            self._accounts = [
                a for a in self._accounts
                if str(a["id"]) not in destroy]
            return [[method, {"destroyed": destroy,
                              "notDestroyed": {}}, tag]]
        self.destroyed_lists.extend(destroy)
        self._lists = [
            lst for lst in self._lists if str(lst["id"]) not in destroy]
        return [[method, {"destroyed": destroy,
                          "notDestroyed": {}}, tag]]


def test_a09_refuses_without_positive_test_instance_declaration(monkeypatch):
    le = _load_live_evidence()
    monkeypatch.delenv("SALES_LIVE_TEST_INSTANCE", raising=False)
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def test_a09_refuses_production_hosting_server_via_localhost(monkeypatch):
    """绕行反例：DOMAIN 是测试域、API URL 是 localhost——字符串
    层全过；但目标服务器实际托管生产域 nopei.com，必须拒绝。"""
    le = _load_live_evidence()
    monkeypatch.setenv("SALES_LIVE_TEST_INSTANCE", le.DOMAIN)
    monkeypatch.setenv("SALES_STALWART_API_URL", "http://127.0.0.1:19080")
    le.CLIENT = _FakeClient(hosts_production=True)
    with pytest.raises(SystemExit):
        le._authorize_test_instance()


def test_a09_cleanup_deletes_only_registered_ids(tmp_path, monkeypatch):
    le = _load_live_evidence()
    registry = tmp_path / "registry.json"
    monkeypatch.setattr(le, "REGISTRY_PATH", registry)
    monkeypatch.setenv("SALES_LIVE_TEST_INSTANCE", le.DOMAIN)
    domain_id = "test-domain-id"
    registered = {"id": "acct-registered", "name": "s2fix1",
                  "domainId": domain_id}
    # 同名但从未登记者（他人对象）——名称相同也不许删
    impostor = {"id": "acct-impostor", "name": "s2fix1",
                "domainId": domain_id}
    fake = _FakeClient(accounts=[registered, impostor], lists=[])
    le.CLIENT = fake
    le._register("accounts", "acct-registered", "s2fix1", domain_id)
    le.cleanup()
    assert fake.deleted_accounts == ["acct-registered"]
    # 登记已消费：再次 cleanup 不得重复删
    le.cleanup()
    assert fake.deleted_accounts == ["acct-registered"]
