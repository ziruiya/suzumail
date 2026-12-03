"""Stalwart 管理（JMAP）API 客户端（SALES-02 活体收紧版）。

字段形态全部经 p0 测试栈实证（2026-12-02，证据见 research/sales-02-live-evidence）：
- 账户对象：name＝本地名、emailAddress＝完整地址、aliases＝{"0": {enable,
  name, domainId}} 索引映射（别名 name 是本地名、域名看 domainId）、
  quotas＝{"maxDiskQuota": 字节数}、credentials 写入口 {"0": {"@type":
  "Password", "secret": <明文或 PHC 哈希>}}（以 $/{ 开头且合法 PHC 时原样
  存入＝哈希导入，源码 principal.rs is_password_hash 分支）。
- 邮件列表是独立对象 x:MailingList（name/domainId/aliases/emailAddress），
  同样占用地址；x:Group 不存在（unknownMethod 方法级错误）。
- 查询分页：x:*/query 支持 limit＋position，逐页取尽才算完整。
- 方法级错误形态：["error", {"type": ...}]——绝不能当空结果；
  本客户端一律抛 StalwartMethodError（同步层据此判失败、毒化新鲜度）。

错误分类（Saga 据此决定重试语义）：
- StalwartUnavailable：传输失败/超时/5xx——结果未知，写操作须走对账接管。
- StalwartMethodError：方法级错误响应——来源不可信，读操作判失败。
- StalwartRejected：set 被拒（notCreated/notUpdated）或鉴权失败——配置/
  权限类错误，不盲重试。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

USING = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]
DISK_QUOTA_KEY = "maxDiskQuota"


class StalwartError(Exception):
    pass


class StalwartUnavailable(StalwartError):
    """传输层失败：请求可能已生效，写路径结果未知。"""


class StalwartMethodError(StalwartError):
    """方法级错误响应（["error", ...]）：来源结果不可信。"""


class StalwartRejected(StalwartError):
    """set 操作被拒或鉴权失败：不盲重试。"""

    def __init__(self, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.detail = detail or {}


@dataclass(frozen=True)
class AddressOwner:
    kind: str  # account / account_alias / list / list_alias
    principal_id: str
    address: str  # 完整地址（小写）


class StalwartClient:
    def __init__(
        self,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        token: str | None = None,
        timeout: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("SALES_STALWART_API_URL", "")
        ).rstrip("/")
        self.username = username or os.environ.get("SALES_STALWART_API_USER", "")
        self.password = password or os.environ.get("SALES_STALWART_API_PASSWORD", "")
        self.token = token or os.environ.get("SALES_STALWART_API_TOKEN", "")
        self.timeout = timeout
        self._transport = transport
        self._domain_names: dict[str, str] | None = None

    # ---- 传输与方法响应校验 ----

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _auth(self) -> httpx.BasicAuth | None:
        if self.token:
            return None
        if self.username:
            return httpx.BasicAuth(self.username, self.password)
        return None

    def call(self, method_calls: list[list]) -> list[list]:
        """发一次 JMAP 请求，返回 methodResponses；方法级 error 一律抛错。"""
        if not self.base_url:
            raise StalwartMethodError("SALES_STALWART_API_URL 未配置")
        payload = {"using": USING, "methodCalls": method_calls}
        try:
            with httpx.Client(
                timeout=self.timeout, transport=self._transport
            ) as client:
                resp = client.post(
                    f"{self.base_url}/jmap",
                    json=payload,
                    headers=self._headers(),
                    auth=self._auth(),
                )
        except httpx.HTTPError as exc:
            raise StalwartUnavailable(f"传输失败：{type(exc).__name__}") from exc
        if resp.status_code in (401, 403):
            raise StalwartRejected(f"管理 API 鉴权失败：HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise StalwartUnavailable(f"管理 API HTTP {resp.status_code}")
        data = resp.json()
        responses = data.get("methodResponses")
        if not isinstance(responses, list):
            raise StalwartMethodError("响应缺少 methodResponses")
        for entry in responses:
            if entry and entry[0] == "error":
                detail = entry[1] if len(entry) > 1 else {}
                raise StalwartMethodError(
                    f"方法级错误：{detail.get('type', 'unknown')}"
                )
        return responses

    @staticmethod
    def _args(responses: list[list], method: str) -> dict:
        for entry in responses:
            if entry and entry[0] == method:
                return entry[1]
        raise StalwartMethodError(f"响应缺少 {method}")

    # ---- 分页全量读取（完整性硬门：取尽才返回，异常不返回部分结果） ----

    def _query_all_ids(self, method: str, page_size: int = 200) -> list[str]:
        """分页取尽并验证完整性（M-04）：queryState 中途变化、重复 id、
        分页无进展、total 对不上——任一成立整轮判失败，不返回部分结果。"""
        ids: list[str] = []
        seen: set[str] = set()
        position = 0
        query_state: str | None = None
        while True:
            args = self._args(
                self.call([[f"{method}/query", {"limit": page_size, "position": position}, "q"]]),
                f"{method}/query",
            )
            page = args.get("ids")
            if not isinstance(page, list):
                raise StalwartMethodError(f"{method}/query 响应 ids 异常")
            state = args.get("queryState")
            if query_state is None:
                query_state = state
            elif state != query_state:
                raise StalwartMethodError(
                    f"{method}/query 分页期间 queryState 变化，来源不稳定"
                )
            for raw in page:
                pid = str(raw)
                if pid in seen:
                    raise StalwartMethodError(
                        f"{method}/query 返回重复 id：{pid}（分页无进展/来源变化）"
                    )
                seen.add(pid)
                ids.append(pid)
            if len(page) < page_size:
                break
            position += len(page)
        total = args.get("total")
        if total is not None and int(total) != len(ids):
            raise StalwartMethodError(
                f"{method}/query total={total} 与取尽数量 {len(ids)} 不一致"
            )
        return ids

    def _get_objects(self, method: str, ids: list[str]) -> list[dict]:
        objects: list[dict] = []
        for start in range(0, len(ids), 200):
            chunk = ids[start : start + 200]
            args = self._args(
                self.call([[f"{method}/get", {"ids": chunk}, "g"]]), f"{method}/get"
            )
            not_found = args.get("notFound") or []
            if not_found:
                # 查询与读取之间对象消失＝来源不完整，整轮同步判失败，
                # 不许把缺口当空集成功（R1 异常响应硬门）。
                raise StalwartMethodError(
                    f"{method}/get 出现 notFound：{len(not_found)} 个"
                )
            objects.extend(args.get("list") or [])
        returned_ids = [str(o.get("id")) for o in objects]
        if set(returned_ids) != set(ids) or len(returned_ids) != len(ids):
            # 只比数量不够：等量错误 id / 重复 id 同样判不完整（M-04）
            raise StalwartMethodError(
                f"{method}/get 返回 id 集合与请求不一致"
            )
        return objects

    def list_accounts(self, page_size: int = 200) -> list[dict]:
        return self._get_objects("x:Account", self._query_all_ids("x:Account", page_size))

    def list_mailing_lists(self, page_size: int = 200) -> list[dict]:
        return self._get_objects(
            "x:MailingList", self._query_all_ids("x:MailingList", page_size)
        )

    def domain_names(self, refresh: bool = False) -> dict[str, str]:
        """domainId → 域名映射（别名地址拼接用）。

        占用读取与权威查重一律 refresh=True 现取（M-04：不许长期缓存
        的旧映射支撑「地址不存在」结论）。
        """
        if self._domain_names is None or refresh:
            domains = self._get_objects("x:Domain", self._query_all_ids("x:Domain"))
            self._domain_names = {
                str(d["id"]): str(d["name"]).lower() for d in domains
            }
        return self._domain_names

    def domain_id_for(self, domain_name: str) -> str:
        for did, name in self.domain_names().items():
            if name == domain_name.lower():
                return did
        raise StalwartMethodError(f"域名不存在：{domain_name}")

    # ---- 地址占用（账户名/账户别名/列表名/列表别名） ----

    @staticmethod
    def _alias_addresses(obj: dict, domains: dict[str, str]) -> list[str]:
        """别名地址展开；domainId 无法解析即整轮失败（M-04 失败关闭：
        不许把未知归属别名静默跳过后宣称地址未占用）。"""
        out: list[str] = []
        aliases = obj.get("aliases") or {}
        values = aliases.values() if isinstance(aliases, dict) else aliases
        for alias in values:
            if not isinstance(alias, dict) or not alias.get("enable", True):
                continue
            domain = domains.get(str(alias.get("domainId")))
            name = str(alias.get("name") or "").strip().lower()
            if not domain or not name:
                raise StalwartMethodError(
                    "别名 domainId 无法解析或别名为空，来源不完整"
                )
            out.append(f"{name}@{domain}")
        return out

    @staticmethod
    def _primary_address(obj: dict) -> str:
        primary = str(obj.get("emailAddress") or "").strip().lower()
        if not primary or "@" not in primary:
            raise StalwartMethodError(
                "主体缺失 emailAddress，来源不完整（失败关闭）"
            )
        return primary

    def occupied_addresses(self, domain: str) -> list[tuple[str, AddressOwner]]:
        """目标域名下全部被占用地址：（完整地址, 归属）列表。

        任一来源读取异常直接抛错——调用方（同步）据此判失败，绝不把
        部分/空结果当完整快照。域名映射现取，不用长期缓存。
        """
        domain = domain.lower()
        domains = self.domain_names(refresh=True)
        out: list[tuple[str, AddressOwner]] = []
        for acct in self.list_accounts():
            primary = self._primary_address(acct)
            if primary.endswith("@" + domain):
                out.append((primary, AddressOwner("account", str(acct["id"]), primary)))
            for alias_addr in self._alias_addresses(acct, domains):
                if alias_addr.endswith("@" + domain):
                    out.append(
                        (alias_addr, AddressOwner("account_alias", str(acct["id"]), alias_addr))
                    )
        for lst in self.list_mailing_lists():
            primary = self._primary_address(lst)
            if primary.endswith("@" + domain):
                out.append((primary, AddressOwner("list", str(lst["id"]), primary)))
            for alias_addr in self._alias_addresses(lst, domains):
                if alias_addr.endswith("@" + domain):
                    out.append(
                        (alias_addr, AddressOwner("list_alias", str(lst["id"]), alias_addr))
                    )
        return out

    def find_address_owner(self, address: str) -> AddressOwner | None:
        """开户前最终权威查重：全量扫描目标地址的实际归属（不信投影）。"""
        address = address.strip().lower()
        domain = address.rsplit("@", 1)[-1]
        for occupied, owner in self.occupied_addresses(domain):
            if occupied == address:
                return owner
        return None

    # ---- 写操作 ----

    def create_account(
        self,
        local_name: str,
        domain_id: str,
        secret: str,
        quota_bytes: int,
        description: str,
    ) -> str:
        """建户：凭据 secret 原样写入（PHC 哈希由 Stalwart 原样存入＝导入）。

        返回新主体 id。被拒抛 StalwartRejected；传输失败抛
        StalwartUnavailable（可能已建成，调用方必须走对账接管）。
        """
        payload = {
            "@type": "User",
            "name": local_name,
            "domainId": domain_id,
            "credentials": {"0": {"@type": "Password", "secret": secret}},
            "quotas": {DISK_QUOTA_KEY: int(quota_bytes)},
            "roles": {"@type": "User"},
            "description": description,
        }
        args = self._args(
            self.call([["x:Account/set", {"create": {"new": payload}}, "s"]]),
            "x:Account/set",
        )
        created = args.get("created") or {}
        if "new" in created:
            return str(created["new"]["id"])
        not_created = args.get("notCreated") or {}
        raise StalwartRejected(
            "建户被拒", detail=not_created.get("new", {})
        )

    def get_account(self, principal_id: str) -> dict | None:
        args = self._args(
            self.call([["x:Account/get", {"ids": [principal_id]}, "g"]]),
            "x:Account/get",
        )
        found = args.get("list") or []
        return found[0] if found else None

    def set_disk_quota(self, principal_id: str, quota_bytes: int) -> None:
        args = self._args(
            self.call(
                [
                    [
                        "x:Account/set",
                        {"update": {principal_id: {"quotas": {DISK_QUOTA_KEY: int(quota_bytes)}}}},
                        "s",
                    ]
                ]
            ),
            "x:Account/set",
        )
        not_updated = args.get("notUpdated") or {}
        if principal_id in not_updated:
            raise StalwartRejected("配额写入被拒", detail=not_updated[principal_id])
        if principal_id not in (args.get("updated") or {}):
            raise StalwartMethodError("配额写入响应未确认更新")

    def get_account_credentials(self, principal_id: str) -> dict:
        """读回账户凭据图（secret/otpUrl 均为掩码，只用结构信息）。"""
        account = self.get_account(principal_id)
        if account is None:
            raise StalwartMethodError("账户不存在，无法读取凭据图")
        return dict(account.get("credentials") or {})

    def _account_patch(self, principal_id: str, patch: dict) -> None:
        args = self._args(
            self.call(
                [["x:Account/set", {"update": {principal_id: patch}}, "s"]]
            ),
            "x:Account/set",
        )
        not_updated = args.get("notUpdated") or {}
        if principal_id in not_updated:
            raise StalwartRejected("账户更新被拒", detail=not_updated[principal_id])
        if principal_id not in (args.get("updated") or {}):
            raise StalwartMethodError("账户更新响应未确认")

    def set_password_hash(self, principal_id: str, phc_hash: str) -> None:
        """改密（SALES-05 收口）：对 Password 凭据做指针 patch 只换
        secret——整对象写 credentials 会整图替换（删应用密码、抹
        TOTP），已经 p0 活体证伪；指针 patch 保全 TOTP 与通行密钥
        结构（p0 活体实证，见 research/sales-05-live-evidence）。
        PHC 原样存入＝哈希导入，与 create_account 同口径。"""
        credentials = self.get_account_credentials(principal_id)
        password_keys = [
            key for key, cred in credentials.items()
            if isinstance(cred, dict) and cred.get("@type") == "Password"
        ]
        if len(password_keys) != 1:
            raise StalwartMethodError(
                f"Password 凭据数量异常：{len(password_keys)}"
            )
        self._account_patch(
            principal_id, {f"credentials/{password_keys[0]}/secret": phc_hash}
        )

    def set_credentials_expiry(self, principal_id: str, expires_at: datetime | None) -> None:
        credentials = expiry_credentials(self.get_account_credentials(principal_id))
        expiry = (
            expires_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            if expires_at is not None else None
        )
        self._account_patch(principal_id, {
            f"credentials/{key.replace('~', '~0').replace('/', '~1')}/expiresAt": expiry
            for key in credentials
        })

    def set_credentials_expiry_map(self, principal_id: str, expiry_by_key: dict) -> None:
        """逐凭据设置 expiresAt（SALES-06 R3 / M-09）：只 patch 映射内的
        凭据键，未列入的凭据一律不动；值 None＝清除该键的过期时间。
        键必须是现存的过期相关凭据（Password/AppPassword/ApiKey）。"""
        credentials = expiry_credentials(self.get_account_credentials(principal_id))
        unknown = set(expiry_by_key) - set(credentials)
        if unknown:
            raise StalwartMethodError(f"凭据键不存在：{sorted(unknown)}")
        patch = {}
        for key, value in expiry_by_key.items():
            expiry = (
                value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                if value is not None else None
            )
            patch[f"credentials/{key.replace('~', '~0').replace('/', '~1')}/expiresAt"] = expiry
        if patch:
            self._account_patch(principal_id, patch)

    def set_account_permissions(self, principal_id: str, permissions: dict) -> None:
        self._account_patch(principal_id, {"permissions": permissions})

    def revoke_secondary_credentials(
        self, principal_id: str, only_keys: set | None = None
    ) -> int:
        """撤销二级凭据（AppPassword/ApiKey）：指针置 null 删除
        （SALES-05 改密后会话撤销的销售侧补强——应用密码会话在凭据
        删除后失效，p0 活体实证）。Password/Passkey 不动。返回删除
        条数。only_keys 给定时只删快照内的键（M-01-R1：撤销责任
        重跑不得误删重置后合法新增的凭据）。"""
        credentials = self.get_account_credentials(principal_id)
        patch = {
            f"credentials/{key}": None
            for key, cred in credentials.items()
            if isinstance(cred, dict)
            and cred.get("@type") in ("AppPassword", "ApiKey")
            and (only_keys is None or key in only_keys)
        }
        if not patch:
            return 0
        self._account_patch(principal_id, patch)
        return len(patch)

    # 登录核验分类（SALES-05 R2 / M-05）：活体定版的状态码语义
    LOGIN_SUCCESS = "SUCCESS"
    LOGIN_MFA_REQUIRED = "MFA_REQUIRED"
    LOGIN_AUTH_FAILED = "AUTH_FAILED"
    LOGIN_SERVICE_ERROR = "SERVICE_ERROR"

    def classify_user_login(self, address: str, password: str) -> str:
        """以用户身份做一次 Basic 认证取 JMAP 会话并分类结果：
        200＝SUCCESS；402＝MFA_REQUIRED（密码正确、账户带 TOTP，
        Basic 无法提供第二因子——p0 活体定版）；401＝AUTH_FAILED
        （密码不被接受）；其余状态/传输异常＝SERVICE_ERROR。
        四类必须分开记录，不得合并成布尔（M-05）。"""
        if not self.base_url:
            return self.LOGIN_SERVICE_ERROR
        try:
            with httpx.Client(
                timeout=self.timeout, transport=self._transport
            ) as client:
                resp = client.get(
                    f"{self.base_url}/jmap/session",
                    auth=httpx.BasicAuth(address, password),
                )
        except httpx.HTTPError:
            return self.LOGIN_SERVICE_ERROR
        if resp.status_code == 200:
            return self.LOGIN_SUCCESS
        if resp.status_code == 402:
            return self.LOGIN_MFA_REQUIRED
        if resp.status_code == 401:
            return self.LOGIN_AUTH_FAILED
        return self.LOGIN_SERVICE_ERROR

    def verify_user_login(self, address: str, password: str) -> bool:
        """兼容旧签名：仅 SUCCESS 视为通过。撤销步已改用
        classify_user_login 分开记录（M-05）。"""
        return self.classify_user_login(address, password) == self.LOGIN_SUCCESS

    def disk_quota_of(self, account: dict) -> int | None:
        quotas = account.get("quotas") or {}
        value = quotas.get(DISK_QUOTA_KEY)
        return int(value) if value is not None else None

    def delete_account(self, principal_id: str) -> None:
        args = self._args(
            self.call([["x:Account/set", {"destroy": [principal_id]}, "s"]]),
            "x:Account/set",
        )
        not_destroyed = args.get("notDestroyed") or {}
        if principal_id in not_destroyed:
            raise StalwartRejected("删户被拒", detail=not_destroyed[principal_id])


SECONDARY_CREDENTIALS = frozenset({"AppPassword", "ApiKey"})


def expiry_credentials(credentials: dict) -> dict:
    if any(not isinstance(cred, dict) for cred in credentials.values()):
        raise StalwartMethodError("凭据结构非法")
    relevant = {
        key: cred for key, cred in credentials.items()
        if cred.get("@type") in SECONDARY_CREDENTIALS | {"Password"}
    }
    passwords = sum(cred["@type"] == "Password" for cred in relevant.values())
    if passwords != 1:
        raise StalwartMethodError(f"Password 凭据数量异常：{passwords}")
    return relevant


def account_restrictions(account: dict, now: datetime) -> dict:
    credentials = expiry_credentials(account.get("credentials") or {})
    try:
        expired = {
            key: bool(cred.get("expiresAt")) and datetime.fromisoformat(cred["expiresAt"]) <= now
            for key, cred in credentials.items()
        }
    except (ValueError, TypeError) as exc:
        raise StalwartMethodError("凭据过期时间非法") from exc
    permissions = account.get("permissions") or {}
    disabled = (
        permissions.get("disabledPermissions") or {}
        if permissions.get("@type") in ("Merge", "Replace") else {}
    )
    return {
        "login_expired": next(expired[key] for key, cred in credentials.items()
                              if cred["@type"] == "Password"),
        "any_secondary_expired": all(expired[key] for key, cred in credentials.items()
                                     if cred["@type"] in SECONDARY_CREDENTIALS),
        "send_blocked": "emailSend" in disabled,
        "receive_blocked": "emailReceive" in disabled,
    }
