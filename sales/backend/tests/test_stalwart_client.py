"""Stalwart 客户端活体语义（仿真器复刻 p0 实测形状）：分页、方法级
错误、notFound 不完整、字段映射、配额形状（SALES-02 义务 1/3）。"""

from __future__ import annotations

import pytest

from sales_api.stalwart_client import (
    StalwartMethodError,
    StalwartRejected,
)

from jmap_emulator import JmapEmulator, make_client


def test_pagination_collects_all_pages():
    emu = JmapEmulator()
    for i in range(5):
        emu.add_account(f"user{i}")
    client = make_client(emu)
    accounts = client.list_accounts(page_size=2)
    assert len(accounts) == 5
    assert {a["name"] for a in accounts} == {f"user{i}" for i in range(5)}


def test_method_error_raises_not_empty():
    emu = JmapEmulator()
    emu.add_account("someone")
    emu.method_error_methods.add("x:MailingList/query")
    client = make_client(emu)
    with pytest.raises(StalwartMethodError):
        client.occupied_addresses("p0.local")


def test_get_notfound_means_incomplete_source():
    emu = JmapEmulator()
    emu.add_account("someone")
    emu.get_notfound_extra = True
    client = make_client(emu)
    with pytest.raises(StalwartMethodError):
        client.list_accounts()


def test_occupied_mapping_covers_account_alias_list():
    emu = JmapEmulator()
    emu.add_account("alice", aliases=["alice2"])
    emu.add_account("bob", domain_id="e")  # 其他域名不计
    emu.add_list("team", aliases=["team2"])
    client = make_client(emu)
    occupied = dict(client.occupied_addresses("p0.local"))
    assert set(occupied) == {
        "alice@p0.local",
        "alice2@p0.local",
        "team@p0.local",
        "team2@p0.local",
    }
    assert occupied["alice@p0.local"].kind == "account"
    assert occupied["alice2@p0.local"].kind == "account_alias"
    assert occupied["team@p0.local"].kind == "list"
    assert occupied["team2@p0.local"].kind == "list_alias"


def test_disabled_alias_not_occupied():
    emu = JmapEmulator()
    pid = emu.add_account("carol", aliases=["carol2"])
    emu.accounts[pid]["aliases"]["0"]["enable"] = False
    client = make_client(emu)
    occupied = dict(client.occupied_addresses("p0.local"))
    assert "carol@p0.local" in occupied
    assert "carol2@p0.local" not in occupied


def test_create_payload_and_quota_shape():
    emu = JmapEmulator()
    client = make_client(emu)
    phc = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"
    pid = client.create_account("dave", "b", phc, 20_000_000_000, "marker")
    payload = emu.last_create_payload
    # 哈希原样写入（导入），配额键为 maxDiskQuota、字节精确
    assert payload["credentials"]["0"]["secret"] == phc
    assert payload["quotas"] == {"maxDiskQuota": 20_000_000_000}
    account = client.get_account(pid)
    assert client.disk_quota_of(account) == 20_000_000_000
    assert account["emailAddress"] == "dave@p0.local"


def test_create_rejected_raises():
    emu = JmapEmulator()
    emu.reject_create = True
    client = make_client(emu)
    with pytest.raises(StalwartRejected):
        client.create_account("erin", "b", "$argon2id$x", 100, "m")


def test_find_address_owner_and_none():
    emu = JmapEmulator()
    emu.add_account("frank", aliases=["frank2"])
    client = make_client(emu)
    owner = client.find_address_owner("frank2@p0.local")
    assert owner is not None and owner.kind == "account_alias"
    assert client.find_address_owner("nobody@p0.local") is None


def test_set_disk_quota_roundtrip():
    emu = JmapEmulator()
    pid = emu.add_account("gina", quota=1)
    client = make_client(emu)
    client.set_disk_quota(pid, 20_000_000_000)
    assert client.disk_quota_of(client.get_account(pid)) == 20_000_000_000
