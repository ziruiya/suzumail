"""Stalwart 管理 JMAP API 仿真器（httpx MockTransport）。

响应形状按 p0 测试栈实测复刻：query 支持 limit/position 分页、get 回
list/notFound、账户 aliases 为索引映射、quotas 为 {"maxDiskQuota": n}、
get 时凭据 secret 脱敏为 "****"、方法不存在回 ["error", unknownMethod]。
故障旋钮供 Saga 测试注入：整站不可用、建户响应丢失（已建但回 500）、
建户被拒、指定方法报方法级错误、get 出现 notFound、建户配额被改写。
"""

from __future__ import annotations

import base64
import copy
import json
from datetime import datetime, timezone

import httpx


class JmapEmulator:
    def __init__(self) -> None:
        self.domains = {"b": "p0.local", "e": "other.test"}
        self.accounts: dict[str, dict] = {}
        self.lists: dict[str, dict] = {}
        self._seq = 0
        self.now: datetime | None = None
        self.known_passwords: dict[str, str] = {}
        # 故障旋钮
        self.down = False
        self.fail_create_transport_once = False
        self.fail_create_response_once = False
        self.reject_create = False
        self.method_error_methods: set[str] = set()
        self.get_notfound_extra = False
        self.create_quota_override: int | None = None
        # 观测
        self.create_calls = 0
        self.last_create_payload: dict | None = None

    # ---- 夹具直填 ----

    def add_account(
        self,
        name: str,
        domain_id: str = "b",
        *,
        secret: str = "External-Pass-123",
        quota: int | None = None,
        description: str | None = "external",
        aliases: list[str] | None = None,
        roles: str = "User",
    ) -> str:
        self._seq += 1
        pid = f"a{self._seq}"
        obj = {
            "id": pid,
            "@type": "User",
            "name": name,
            "domainId": domain_id,
            "emailAddress": f"{name}@{self.domains[domain_id]}",
            "credentials": {
                "0": {"@type": "Password", "secret": secret, "credentialId": "a"}
            },
            "quotas": {} if quota is None else {"maxDiskQuota": quota},
            "roles": {"@type": roles},
            "description": description,
            "aliases": {
                str(i): {"enable": True, "name": a, "domainId": domain_id}
                for i, a in enumerate(aliases or [])
            },
        }
        self.accounts[pid] = obj
        return pid

    def add_list(
        self, name: str, domain_id: str = "b", *, aliases: list[str] | None = None
    ) -> str:
        self._seq += 1
        pid = f"l{self._seq}"
        self.lists[pid] = {
            "id": pid,
            "name": name,
            "domainId": domain_id,
            "emailAddress": f"{name}@{self.domains[domain_id]}",
            "aliases": {
                str(i): {"enable": True, "name": a, "domainId": domain_id}
                for i, a in enumerate(aliases or [])
            },
            "recipients": {},
        }
        return pid

    def raw_account(self, pid: str) -> dict:
        return self.accounts[pid]

    # ---- 方法路由（由 make_client 包成 MockTransport handler） ----

    def _route(self, method: str, args: dict):
        if method == "x:Domain/query":
            return self._query(list(self.domains.keys()), args)
        if method == "x:Domain/get":
            out = [
                {"id": did, "name": name}
                for did, name in self.domains.items()
                if did in args["ids"]
            ]
            return {"list": out, "notFound": []}
        if method == "x:Account/query":
            return self._query(list(self.accounts.keys()), args)
        if method == "x:MailingList/query":
            return self._query(list(self.lists.keys()), args)
        if method == "x:Account/get":
            return self._get(self.accounts, args)
        if method == "x:MailingList/get":
            return self._get(self.lists, args)
        if method == "x:Account/set":
            return self._account_set(args)
        return {"type": "unknownMethod"}

    @staticmethod
    def _query(ids: list[str], args: dict) -> dict:
        position = args.get("position") or 0
        limit = args.get("limit")
        page = ids[position:] if limit is None else ids[position : position + limit]
        return {
            "accountId": "d333333",
            "queryState": "n",
            "canCalculateChanges": True,
            "position": position,
            "ids": page,
        }

    def _get(self, store: dict, args: dict) -> dict:
        out = []
        not_found = []
        for pid in args["ids"]:
            if pid in store:
                obj = copy.deepcopy(store[pid])
                for cred in (obj.get("credentials") or {}).values():
                    if isinstance(cred, dict) and "secret" in cred:
                        cred["secret"] = "****"
                    if isinstance(cred, dict) and "otpUrl" in cred:
                        cred["otpUrl"] = "****"
                out.append(obj)
            else:
                not_found.append(pid)
        if self.get_notfound_extra:
            not_found.append("zzz-missing")
        return {"list": out, "notFound": not_found}

    def _account_set(self, args: dict) -> dict:
        result: dict = {}
        if "create" in args:
            created, not_created = {}, {}
            for key, payload in args["create"].items():
                self.create_calls += 1
                self.last_create_payload = copy.deepcopy(payload)
                if self.reject_create:
                    not_created[key] = {
                        "type": "invalidProperties",
                        "description": "emulator reject",
                    }
                    continue
                name = payload["name"]
                domain_id = payload["domainId"]
                quota = (payload.get("quotas") or {}).get("maxDiskQuota")
                if self.create_quota_override is not None:
                    quota = self.create_quota_override
                pid = self.add_account(
                    name,
                    domain_id,
                    secret=payload["credentials"]["0"]["secret"],
                    quota=quota,
                    description=payload.get("description"),
                    roles=(payload.get("roles") or {}).get("@type", "User"),
                )
                created[key] = {"id": pid}
                if self.fail_create_response_once:
                    self.fail_create_response_once = False
                    raise _Http500()
            result["created"] = created
            if not_created:
                result["notCreated"] = not_created
        if "update" in args:
            updated, not_updated = {}, {}
            for pid, patch in args["update"].items():
                if pid not in self.accounts:
                    not_updated[pid] = {"type": "notFound"}
                    continue
                account = self.accounts[pid]
                for key, value in patch.items():
                    if key == "quotas":
                        account["quotas"] = dict(value)
                    elif key == "credentials":
                        # 整图替换（与真实服务器整对象 patch 语义一致）
                        account["credentials"] = copy.deepcopy(value)
                    elif key.startswith("credentials/"):
                        # 指针 patch（SALES-05 活体定版语义）：只动被
                        # 指的条目/字段，其余凭据保全；置 null 删条目
                        parts = key.split("/")
                        creds = account.setdefault("credentials", {})
                        if len(parts) == 2:
                            if value is None:
                                creds.pop(parts[1], None)
                            else:
                                creds[parts[1]] = copy.deepcopy(value)
                        elif len(parts) == 3:
                            entry = creds.setdefault(parts[1], {})
                            if value is None:
                                entry.pop(parts[2], None)
                            else:
                                entry[parts[2]] = copy.deepcopy(value)
                    else:
                        account[key] = copy.deepcopy(value)
                updated[pid] = None
            result["updated"] = updated
            if not_updated:
                result["notUpdated"] = not_updated
        if "destroy" in args:
            destroyed, not_destroyed = [], {}
            for pid in args["destroy"]:
                if pid in self.accounts:
                    del self.accounts[pid]
                    destroyed.append(pid)
                else:
                    not_destroyed[pid] = {"type": "notFound"}
            result["destroyed"] = destroyed
            if not_destroyed:
                result["notDestroyed"] = not_destroyed
        return result


class _Http500(Exception):
    pass


def make_client(emulator: JmapEmulator):
    """把仿真器接成真实 StalwartClient（走真实客户端代码路径）。

    注意：仿真器的 _Http500/_MethodError 需要在 handler 层转成响应；
    这里包一层：方法级错误回 ["error", ...] 条目、_Http500 回 500。
    """
    import httpx as _httpx

    from sales_api.stalwart_client import StalwartClient

    def handler(request: _httpx.Request) -> _httpx.Response:
        payload = json.loads(request.content)
        responses = []
        for method, args, call_id in payload["methodCalls"]:
            if method in emulator.method_error_methods:
                responses.append(
                    ["error", {"type": "unknownMethod", "description": method}, call_id]
                )
                continue
            try:
                result = emulator._route(method, args)
            except _Http500:
                return _httpx.Response(500, json={})
            responses.append([method, result, call_id])
        return _httpx.Response(200, json={"methodResponses": responses})

    def user_session(request: _httpx.Request) -> _httpx.Response:
        try:
            scheme, encoded = request.headers.get("Authorization", "").split(" ", 1)
            if scheme.lower() != "basic":
                return _httpx.Response(401)
            email, password = base64.b64decode(encoded, validate=True).decode().split(":", 1)
        except ValueError:
            return _httpx.Response(401)
        email = email.lower()
        now = emulator.now or datetime.now(timezone.utc)
        for account in emulator.accounts.values():
            if account["emailAddress"].lower() != email:
                continue
            for credential in account.get("credentials", {}).values():
                if credential.get("@type") != "Password":
                    continue
                expiry = credential.get("expiresAt")
                if expiry and datetime.fromisoformat(expiry) <= now:
                    return _httpx.Response(401)
                secret = credential.get("secret") or ""
                if secret.startswith("$"):
                    known = emulator.known_passwords.get(email)
                    valid = password == known if known is not None else bool(password)
                else:
                    valid = password == secret
                if valid:
                    if credential.get("otpUrl"):
                        return _httpx.Response(402)
                    return _httpx.Response(200, json={
                        "apiUrl": "http://emu.local/jmap", "accounts": {}, "capabilities": {},
                    })
        return _httpx.Response(401)

    def transport_handler(request: _httpx.Request) -> _httpx.Response:
        if emulator.down:
            raise _httpx.ConnectError("emulator down", request=request)
        if request.method == "GET" and request.url.path == "/jmap/session":
            return user_session(request)
        if emulator.fail_create_transport_once:
            payload = json.loads(request.content)
            for method, args, _cid in payload["methodCalls"]:
                if method == "x:Account/set" and "create" in args:
                    emulator.fail_create_transport_once = False
                    raise _httpx.ConnectError(
                        "create transport failed", request=request
                    )
        return handler(request)

    return StalwartClient(
        base_url="http://emu.local",
        username="admin",
        password="emu-pass",
        transport=_httpx.MockTransport(transport_handler),
    )
