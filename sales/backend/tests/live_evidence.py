"""SALES-02 活体证据脚本（在 UMIDORI 上对 p0 测试栈运行，不被 pytest 收集）。

环境变量：SALES_STALWART_API_URL / SALES_STALWART_API_USER /
SALES_STALWART_API_PASSWORD / SALES_LIVE_DOMAIN（默认 p0.local）/
SALES_LIVE_IMAP_HOST（默认 127.0.0.1）/ SALES_LIVE_IMAP_PORT（默认 18993）。

覆盖义务：L1 同步字段映射全覆盖（账户/别名/列表/列表别名）；
L2 分页完整；L3 方法级错误被识别（不作空集成功）；L4 Argon2id 哈希
导入往返（IMAP 登录）；L5 PBKDF2 回归；L6 全链开户（真实客户端＋
配额 20,000,000,000 读回＋IMAP 登录＋committed 绑定＋重复事件幂等）；
L7 他人账户不覆盖；L8 配额写读回。收尾删除全部 s2* 探针并验基线。
"""

from __future__ import annotations

import hashlib
import imaplib
import json
import os
import re
import secrets
import ssl
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sales_api import (  # noqa: E402
    capacity,
    claims,
    committed,
    credentials,
    inventory,
    orders,
    pricing,
    provisioning,
    reserved,
    verification,
)
from sales_api.db import connect, migrate  # noqa: E402
from sales_api.stalwart_client import (  # noqa: E402
    StalwartClient,
    StalwartMethodError,
)

DOMAIN = os.environ.get("SALES_LIVE_DOMAIN", "p0.local")
IMAP_HOST = os.environ.get("SALES_LIVE_IMAP_HOST", "127.0.0.1")
IMAP_PORT = int(os.environ.get("SALES_LIVE_IMAP_PORT", "18993"))
QUOTA = 20_000_000_000
BASELINE_NAMES = {"admin", "loadtest", "aux", "scanner", "suzu-live-instance"}

# A09-R3-B（R4）：服务器侧可读回的随机实例标识落点——测试栈里
# 一个专用系统账户（永不登录、永不收信），其 description 字段
# 存放部署时注入的随机令牌。实例身份＝该令牌（服务器侧状态）
# 与连接端点/域名映射指纹的组合摘要；令牌在服务器上读不到、
# 或与登记绑定不一致，即不是当初登记的那个实例。
IDENTITY_ACCOUNT_NAME = "suzu-live-instance"
IDENTITY_DESCRIPTION_PREFIX = "suzu-live-instance-token:"

# R5 返工（A09-R4-B）：实例令牌格式与身份账户隔离口径。
# 令牌由 secrets.token_hex(16) 生成＝32 位小写十六进制；读回严
# 格式校验——非此形态一律视为身份缺失（旧夹具 tok-r2 式占位
# 令牌不得再被接受）。
IDENTITY_TOKEN_PATTERN = re.compile(r"^[0-9a-f]{32}$")
# 身份账户的服务器侧真隔离：permissions 以 Merge 显式停用
# authenticate（登录路径断言，覆盖 SASL/JMAP/OAuth）与
# emailReceive（投递路径断言）。随机口令不保存、quota=0 都不
# 构成禁用证明；只有权限面的显式停用＋读回复核才算隔离成立。
IDENTITY_DISABLED_PERMISSIONS = ("authenticate", "emailReceive")

RESULTS: list[tuple[str, bool, str]] = []


def report(tag: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((tag, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {tag} {detail}")


def now() -> datetime:
    return datetime.now(timezone.utc)


def imap_login(address: str, password: str) -> bool:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx) as m:
            m.login(address, password)
            m.logout()
            return True
    except Exception:
        return False


class FakeDisk:
    def total_bytes(self) -> int:
        return 2_000_000_000_000

    def used_bytes(self) -> int:
        return 100_000_000_000


def fresh_conn() -> object:
    tmp = tempfile.mkdtemp(prefix="sales02-live-")
    conn = connect(Path(tmp) / "sales.db")
    migrate(conn)
    pricing.seed_pricing(conn)
    reserved.seed_reserved(conn, now())
    capacity.seed_plan(conn)
    capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")
    return conn


def build_paid_order(
    conn, address: str, password: str, algorithm: str, force_claim: bool = False
) -> dict:
    t = now()
    source = inventory.StalwartInventorySource(
        client=CLIENT, domain=DOMAIN
    )
    sync = inventory.sync_inventory(conn, source, t)
    assert sync.ok, f"fixture sync failed: {sync.error}"
    customer = verification.create_customer(conn, t)
    identity = verification.get_or_create_identity(
        conn, customer, "live-buyer@example.com", t
    )
    token = verification.start_verification(conn, identity["id"], t)
    assert verification.confirm_verification(conn, token, t) == identity["id"]
    inputs = capacity.AdmissionInputs(
        committed_quota_bytes=0, host_ok=True, backup_ok=True,
        relay_ok=True, observed_at=t,
    )
    result, rid = capacity.admit_and_reserve(
        conn, address, QUOTA, FakeDisk(), inputs, t
    )
    assert result.admitted, result.reason
    order_no = orders.create_order(
        conn, customer_id=customer, normalized_address=address,
        plan_code="mail20", plan_version=1, duration_months=1,
        amount_minor=990, currency="CNY", quota_bytes=QUOTA,
        idempotency_key=f"live-{address}", recovery_identity_id=identity["id"],
        capacity_reservation_id=rid, now=t,
    )
    assert capacity.mark_paid_capacity(conn, rid, t)
    if force_claim:
        # 模拟竞态：地址在锁名后、开通前被外部占用——绕过锁名闸门直插
        # PAID_PROVISIONING 锁，专测 Saga 的最终权威查重（最后一道防线）。
        ts = t.isoformat()
        conn.execute(
            "INSERT INTO address_claims (normalized_address, claim_type, "
            "claim_phase, claim_status, order_id, account_id, "
            "checkout_session_id, locked_at, expires_at, updated_at, "
            "version, funds_unresolved) VALUES (?, 'PAID_PROVISIONING', "
            "'CHECKOUT', 'ACTIVE', ?, NULL, NULL, ?, NULL, ?, 1, 0)",
            (address, order_no, ts, ts),
        )
    else:
        claim_res = claims.create_claim(conn, address, t, order_id=order_no)
        assert claim_res.ok, claim_res.reason
        claim = claims.get_claim(conn, address)
        assert claims.mark_paid_provisioning(
            conn, address, order_no, claim["version"], t
        )
    credentials.store_preset(
        conn, order_no, credentials.hash_password(password, algorithm), t
    )
    assert orders.mark_paid(conn, order_no, t)
    job_id = provisioning.enqueue_provisioning(conn, order_no, t)
    return {"order_no": order_no, "job_id": job_id}


CLIENT = StalwartClient()

# GPT 全审 M2-35（R2 返工 A09）：清理授权改为**创建登记制**。
# 旧口径的固定名称清单（OWNED_*_NAMES）只是「本脚本惯用名」的
# 自述——同名对象完全可能是他人在同域里建的，名称不构成所有
# 权证据。现口径：
#   1. 测试实例正向授权：运行者必须以 SALES_LIVE_TEST_INSTANCE
#      环境变量**明确写出**目标测试实例的域名（与 DOMAIN 一致）
#      才许运行；缺失/不一致即中止——不是「没发现是生产就放
#      行」，而是「没被正向指认为测试实例就不许动」。
#   2. 生产硬拒不靠连接字符串：除域名/URL 字符串层外，再查目
#      标服务器的**实际状态**——该服务器若托管生产域 nopei.com
#      （无论经 IP/localhost/代理地址连入），一律拒绝。字符串
#      检查挡不住换地址绕行，服务器自身状态挡得住。
#   3. 清理只删**本脚本创建成功后持久登记的对象 ID**（登记文
#      件跨运行保留，起点清理据此回收上轮残留）；删除前再核
#      对象现名与登记名、domainId 与登记域一致——固定名称只作
#      这道附加校验，绝不单独构成删除授权。
#
# R3 返工（A09-R2）三处 fail-closed 收紧：
#   4. 生产域查询只认**权威不存在**（域名全量清单成功取回且其
#      中确无生产域）才放行；连接失败、权限不足、方法错误、解
#      析失败等一切不确定结果一律拒绝——不再「异常即不存在」。
#   5. 登记绑定**经核验的实例身份**（授权通过后由目标服务器的
#      域名映射＋连接端点＋测试域指纹构成）：登记文件与每条登
#      记都带 instanceId，清理时与当前实例不符即整体拒绝，跨
#      实例同 ID/同名/同 domainId 不得误授权删除。
#   6. 邮件列表删除必须核验成功（set 应答 destroyed 成员，或
#      权威读回确认已不存在）才销记；notDestroyed/方法错误时
#      登记保留待查，绝不先销记后丢授权。
#
# R4 返工（A09-R3-A/B/C）：
#   7. 生产安全门不再经 domain_id_for——它读 domain_names() 的
#      进程内缓存（refresh=False 默认），「不存在」结论可能来
#      自过期缓存。现口径：安全门直接 domain_names(refresh=
#      True) 取权威全量映射、在映射内直判生产域存否；映射获
#      取失败或客户端无此接口一律拒绝（A09-R3-A）。
#   8. 实例身份不再只靠指纹（api_url＋域名映射）：同端点同映射
#      的两个实例指纹必然相同。现口径：测试栈部署时向服务器
#      注入随机实例令牌（专用系统账户 suzu-live-instance 的
#      description 字段，经 JMAP 读回——见文件头常量），身份
#      摘要以该令牌为首要成分；每次安全门执行都重新读回令牌
#      与权威映射现算身份，不做进程级永久缓存。令牌缺失/读不
#      回/与登记不符一律不得清理（A09-R3-B）。令牌的注入只发
#      生在部署入口 provision_instance_identity()（main 起始处
#      调用）：它只能为**尚无身份**的栈建立身份，永远无法让旧
#      登记授权到新身份上——新栈现算身份与旧登记绑定不一致，
#      cleanup/_register 仍整体拒绝。
#   9. 账户删除与列表删除对齐：必须核验 destroyed 确认或权威
#      读回已不存在，才销记；此前账户删除只查 notDestroyed 即
#      销记。逐条登记 instanceId 改严格相等——缺失（None）即
#      不授权，与顶层绑定同口径（A09-R3-C）。
#
# R5 返工（A09-R4-B）：
#   10. 身份账户隔离真正落地＋读回严校验＋注入入口自带门：
#       ①建户载荷带 permissions（Merge 停用 authenticate 与
#       emailReceive）——普通 User＋随机口令＋quota=0 不等于
#       禁用，隔离以服务器权限面为准；②_server_instance_token
#       严校验：同名账户恰一个、domainId 经权威映射解析回测
#       试域、令牌符合 32 位 hex 格式、disabledPermissions 双
#       项读回在位，任一不过＝身份缺失；③provision_instance_
#       identity 函数自身先过正向授权＋生产硬拒（与 _authorize
#       共用 _assert_authorized_target），不只依赖 main() 的调
#       用顺序，防未来独立调用遗漏前置安全门。
PRODUCTION_DOMAIN = "nopei.com"
REGISTRY_PATH = Path(
    os.environ.get(
        "SALES_LIVE_REGISTRY_PATH",
        str(Path.home() / ".suzumail-live-evidence-registry.json"),
    )
)


def _load_registry() -> dict:
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("accounts", {})
            data.setdefault("lists", {})
            data.setdefault("instanceId", None)
            return data
    except Exception:  # noqa: BLE001 — 登记缺失/损坏＝无授权对象
        pass
    return {"accounts": {}, "lists": {}, "instanceId": None}


def _save_registry(reg: dict) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(REGISTRY_PATH)


def _identity_account() -> dict | None:
    """读回并严格校验实例身份账户（A09-R3-B＋A09-R4-B）。

    校验全过才返回账户对象，任一不过返回 None（身份缺失，由
    调用方 fail-closed）：同名账户恰一个；账户 domainId 经权
    威映射（refresh=True）解析回测试域 DOMAIN；description 令
    牌符合 32 位 hex 格式；permissions 已显式停用 authenticate
    与 emailReceive（隔离真正成立的读回证明，而非靠随机口令/
    quota 推断）。
    """
    matches = [
        acct for acct in CLIENT.list_accounts()
        if str(acct.get("name", "")) == IDENTITY_ACCOUNT_NAME
    ]
    if len(matches) != 1:
        return None
    acct = matches[0]
    domain_names = getattr(CLIENT, "domain_names", None)
    if not callable(domain_names):
        return None
    try:
        mapping = domain_names(refresh=True)
    except Exception:  # noqa: BLE001 — 读回不确定即身份不成立
        return None
    hosted = str(mapping.get(str(acct.get("domainId", "")), ""))
    if hosted.lower() != DOMAIN.lower():
        return None
    desc = str(acct.get("description") or "")
    if not desc.startswith(IDENTITY_DESCRIPTION_PREFIX):
        return None
    token = desc[len(IDENTITY_DESCRIPTION_PREFIX):].strip()
    if not IDENTITY_TOKEN_PATTERN.match(token):
        return None
    permissions = acct.get("permissions") or {}
    disabled = permissions.get("disabledPermissions") or {}
    if any(
        disabled.get(name) is not True
        for name in IDENTITY_DISABLED_PERMISSIONS
    ):
        return None
    return acct


def _server_instance_token() -> str | None:
    """从服务器侧读回部署时注入的随机实例令牌（A09-R3-B）。

    落点：专用系统账户 IDENTITY_ACCOUNT_NAME 的 description 字
    段（`suzu-live-instance-token:<hex>`），经 JMAP 账户列表读
    回。身份账户的严格校验（唯一性/域归属/令牌格式/隔离在
    位）见 _identity_account——任一不过都视为身份缺失（返回
    None），由调用方 fail-closed。
    """
    acct = _identity_account()
    if acct is None:
        return None
    desc = str(acct.get("description") or "")
    return desc[len(IDENTITY_DESCRIPTION_PREFIX):].strip()


def provision_instance_identity() -> str:
    """部署入口：为尚无身份的测试栈注入随机实例令牌并读回核验。

    函数自身先过正向授权＋生产硬拒（_assert_authorized_target，
    A09-R4-B）——不只依赖 main() 的调用顺序，未来任何独立调
    用本入口的代码路径都自带这道门。身份账户以 permissions
    显式停用 authenticate/emailReceive 建立（服务器权限面的
    真隔离）；随机口令永不保存只是纵深，不是隔离依据。已存
    在合法身份时原样返回，绝不覆盖——覆盖等于换身份，旧登记
    应随之整体失效而不是被悄悄重新授权；存在同名账户但校验
    不过（无令牌/格式不符/域不符/重名/隔离未成立）时拒绝，
    不许悄悄修复或覆盖一个来历不明的身份对象。新建后必须经
    严格读回校验与写入值一致。
    """
    _assert_authorized_target()
    existing = _server_instance_token()
    if existing is not None:
        return existing
    for acct in CLIENT.list_accounts():
        if str(acct.get("name", "")) == IDENTITY_ACCOUNT_NAME:
            raise SystemExit(
                "live_evidence refuses: identity account exists but "
                "fails validation (token missing or malformed, "
                "wrong domain, duplicate, or isolation not in "
                "force); refusing to overwrite an unverifiable "
                "deployment identity"
            )
    token = secrets.token_hex(16)
    domain_id = CLIENT.domain_id_for(DOMAIN)
    created = CLIENT.call(
        [[
            "x:Account/set",
            {"create": {"new": {
                "@type": "User",
                "name": IDENTITY_ACCOUNT_NAME,
                "domainId": domain_id,
                "credentials": {"0": {
                    "@type": "Password",
                    "secret": secrets.token_urlsafe(32),
                }},
                "quotas": {"maxDiskQuota": 0},
                "roles": {"@type": "User"},
                "permissions": {
                    "@type": "Merge",
                    "disabledPermissions": {
                        name: True
                        for name in IDENTITY_DISABLED_PERMISSIONS
                    },
                },
                "description": f"{IDENTITY_DESCRIPTION_PREFIX}{token}",
            }}},
            "p",
        ]]
    )
    created_args = None
    if isinstance(created, list):
        for entry in created:
            if entry and entry[0] == "x:Account/set":
                created_args = entry[1]
    elif isinstance(created, dict):
        created_args = created
    if not isinstance(created_args, dict) or "new" not in (
        created_args.get("created") or {}
    ):
        raise SystemExit(
            "live_evidence refuses: identity account creation was "
            "not confirmed by the server: "
            f"{(created_args or {}).get('notCreated')}"
        )
    readback = _server_instance_token()
    if readback != token:
        raise SystemExit(
            "live_evidence refuses: instance token readback mismatch "
            "after provisioning; deployment identity not established"
        )
    return token


def _instance_identity() -> str:
    """经核验的目标测试实例身份（A09-R2＋A09-R3-B）。

    首要成分是**服务器侧可读回的随机实例令牌**（部署时注入，
    见 _server_instance_token）——指纹成分（连接端点＋权威域名
    映射＋测试域）只作附加区分，单独绝不构成身份：同端点同映
    射的两个实例指纹相同、令牌不同，身份即不同。每次调用都重
    新读回令牌与权威映射现算，不做进程级缓存——安全门每次执
    行都必须复验实际目标仍是此前确认的实例。令牌缺失即
    SystemExit fail-closed。
    """
    token = _server_instance_token()
    if not token:
        raise SystemExit(
            "live_evidence refuses: server-side instance identity "
            "is missing or unreadable (no instance token on "
            f"{IDENTITY_ACCOUNT_NAME}); run the deployment step "
            "provision_instance_identity() when the test stack is "
            "deployed — cleanup is never authorized without it"
        )
    domain_names = getattr(CLIENT, "domain_names", None)
    if callable(domain_names):
        domains = domain_names(refresh=True)
        mapping = sorted(
            (str(k), str(v).lower()) for k, v in domains.items()
        )
    else:
        # 客户端无全量映射接口时退到测试域的权威 ID（仍是服务
        # 器侧状态，非调用方自述）。
        mapping = [(CLIENT.domain_id_for(DOMAIN), DOMAIN.lower())]
    payload = json.dumps(
        {
            "instance_token": token,
            "api_url": os.environ.get("SALES_STALWART_API_URL", ""),
            "domain": DOMAIN,
            "domains": mapping,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _register(kind: str, obj_id: str, name: str, domain_id: str) -> None:
    """对象创建成功后立即持久登记其 ID——清理的唯一授权来源。

    登记同时绑定当前经核验的实例身份（A09-R2）：登记文件已有
    其他实例的绑定时拒绝写入，绝不让本实例的登记混入他实例
    的授权集（反之亦然，见 cleanup 的实例核验）。
    """
    identity = _authorize_test_instance()
    reg = _load_registry()
    bound = reg.get("instanceId")
    if bound is None:
        reg["instanceId"] = identity
    elif bound != identity:
        raise SystemExit(
            "live_evidence registry is bound to a different instance; "
            "refusing to register objects into it"
        )
    reg[kind][obj_id] = {
        "name": name, "domainId": domain_id, "instanceId": identity,
    }
    _save_registry(reg)


def _assert_authorized_target() -> None:
    """正向授权声明＋生产硬拒（字符串层＋服务器状态层）。

    _authorize_test_instance 与 provision_instance_identity 共
    用（A09-R4-B）：注入入口自身必须过门，不许只依赖 main()
    的调用顺序——任一层不过即 SystemExit，绝不在未过门的目
    标上建身份账户或做任何写操作。
    """
    declared = os.environ.get("SALES_LIVE_TEST_INSTANCE", "")
    if declared != DOMAIN:
        raise SystemExit(
            "live_evidence requires positive test-instance authorization: "
            f"set SALES_LIVE_TEST_INSTANCE={DOMAIN} to declare the target "
            f"a test instance (got {declared!r})"
        )
    api_url = os.environ.get("SALES_STALWART_API_URL", "")
    if DOMAIN == PRODUCTION_DOMAIN or PRODUCTION_DOMAIN in api_url:
        raise SystemExit(
            "live_evidence refuses production targets "
            f"(domain={DOMAIN}, api={api_url})"
        )
    _assert_not_production()


def _authorize_test_instance() -> str:
    """正向授权＋生产硬拒（A09/A09-R2）。任一层不过即 SystemExit。

    返回经核验的实例身份指纹（供登记绑定与清理核验）。
    """
    _assert_authorized_target()
    return _instance_identity()


def _assert_not_production() -> None:
    """服务器状态层生产硬拒（A09/A09-R3-A）：目标服务器实际托管
    生产域 → 无论连接字符串如何伪装（IP/localhost/代理）都拒绝。

    直接以 refresh=True 取**权威全量域名映射**、在映射内直判
    生产域存否——不再经 domain_id_for（它读 domain_names() 的
    进程内缓存，「不存在」可能来自过期缓存）。映射获取失败、
    客户端无此接口等一切不确定结果一律拒绝，绝不把查询失败
    解释成生产域不存在。
    """
    domain_names = getattr(CLIENT, "domain_names", None)
    if not callable(domain_names):
        raise SystemExit(
            "live_evidence refuses: client cannot produce an "
            "authoritative domain mapping; failing closed"
        )
    try:
        mapping = domain_names(refresh=True)
    except Exception as exc:  # noqa: BLE001 — 一切不确定结果拒绝
        raise SystemExit(
            "live_evidence refuses: authoritative domain mapping "
            f"could not be retrieved ({type(exc).__name__}: {exc}); "
            "failing closed"
        ) from exc
    hosted = {str(name).lower() for name in mapping.values()}
    if PRODUCTION_DOMAIN in hosted:
        raise SystemExit(
            "live_evidence refuses: target server actually hosts "
            f"the production domain {PRODUCTION_DOMAIN}"
        )


def _destroy_confirmed(res, obj_id: str, method: str, exists) -> bool:
    """删除成功核验（A09-R2 列表＋A09-R3-C 账户对齐）：set 应答
    destroyed 成员命中才算成功；notDestroyed 命中即失败；应答
    未明示时以权威读回（exists() 现查对象仍在与否）为准。读回
    异常向上抛，由 cleanup fail-closed 处理（不销记）。"""
    args = None
    if isinstance(res, list):
        for entry in res:
            if entry and entry[0] == method:
                args = entry[1]
    elif isinstance(res, dict):
        args = res
    if isinstance(args, dict):
        if obj_id in (args.get("destroyed") or []):
            return True
        if obj_id in (args.get("notDestroyed") or {}):
            return False
    return not exists()


def cleanup() -> None:
    """只删创建登记中的对象 ID（名称/域仅作附加校验）并验基线。"""
    identity = _authorize_test_instance()
    reg = _load_registry()
    # A09-R2：登记必须属于**当前**经核验实例——登记文件绑定了
    # 另一实例，或存有未绑定实例的旧登记（无 instanceId）时，
    # 同 ID/同名/同 domainId 也可能是另一实例的对象，整体拒绝
    # 清理、登记原样保留，绝不跨实例误授权。
    bound = reg.get("instanceId")
    has_entries = bool(reg["accounts"] or reg["lists"])
    if has_entries and bound != identity:
        report(
            "CLEANUP registry instance mismatch (kept)", False,
            "registry is not bound to the current verified instance; "
            "refusing cross-instance cleanup",
        )
        return
    try:
        accounts = {str(a["id"]): a for a in CLIENT.list_accounts()}
        for obj_id, meta in list(reg["accounts"].items()):
            acct = accounts.get(obj_id)
            if acct is None:
                reg["accounts"].pop(obj_id, None)
                continue
            # A09-R3-C：逐条 instanceId 严格相等——缺失（None）
            # 与不符同样不授权，与顶层绑定同口径。
            if meta.get("instanceId") != identity:
                report("CLEANUP registry mismatch (kept)", False,
                       f"account {obj_id} bound to another instance")
                continue
            if str(acct.get("name", "")) != meta["name"] or str(
                acct.get("domainId", "")
            ) != meta["domainId"]:
                # 登记与现状不符：不删（附加校验），保留登记待查。
                report("CLEANUP registry mismatch (kept)", False,
                       f"account {obj_id} name/domain changed")
                continue
            res = CLIENT.call(
                [["x:Account/set", {"destroy": [obj_id]}, "d"]]
            )
            # A09-R3-C：账户删除与列表删除对齐——必须核验
            # destroyed 确认或权威读回已不存在才销记；未经确认
            # 的响应（只查 notDestroyed 的旧 delete_account 口
            # 径）不得销记，登记保留待查。
            if not _destroy_confirmed(
                res, obj_id, "x:Account/set",
                lambda oid=obj_id: oid in {
                    str(a.get("id")) for a in CLIENT.list_accounts()
                },
            ):
                report("CLEANUP account destroy not verified (kept)",
                       False,
                       f"account {obj_id} destroy not confirmed by server")
                continue
            reg["accounts"].pop(obj_id, None)
        lists = {str(l["id"]): l for l in CLIENT.list_mailing_lists()}
        for obj_id, meta in list(reg["lists"].items()):
            lst = lists.get(obj_id)
            if lst is None:
                reg["lists"].pop(obj_id, None)
                continue
            if meta.get("instanceId") != identity:
                report("CLEANUP registry mismatch (kept)", False,
                       f"list {obj_id} bound to another instance")
                continue
            if str(lst.get("name", "")) != meta["name"] or str(
                lst.get("domainId", "")
            ) != meta["domainId"]:
                report("CLEANUP registry mismatch (kept)", False,
                       f"list {obj_id} name/domain changed")
                continue
            res = CLIENT.call(
                [["x:MailingList/set", {"destroy": [obj_id]}, "d"]]
            )
            # A09-R2：删除必须核验成功才销记——notDestroyed/方法
            # 错误/读回仍在时登记保留待查（方法错误由 CLIENT.call
            # 抛错走下方 fail-closed 分支，同样不销记不落盘）。
            if not _destroy_confirmed(
                res, obj_id, "x:MailingList/set",
                lambda oid=obj_id: oid in {
                    str(l.get("id")) for l in CLIENT.list_mailing_lists()
                },
            ):
                report("CLEANUP list destroy not verified (kept)", False,
                       f"list {obj_id} destroy not confirmed by server")
                continue
            reg["lists"].pop(obj_id, None)
        _save_registry(reg)
    except Exception as exc:  # noqa: BLE001
        report("CLEANUP", False, f"{type(exc).__name__}: {exc}")
        return
    names = {str(a.get("name")) for a in CLIENT.list_accounts()}
    lists = CLIENT.list_mailing_lists()
    report(
        "CLEANUP baseline restored",
        names == BASELINE_NAMES and lists == [],
        f"accounts={sorted(names)} lists={len(lists)}",
    )


def main() -> int:
    # A09-R3-B 部署身份注入点：栈部署后首次运行在此建立服务器
    # 侧随机实例令牌（已存在则原样读回、绝不覆盖）；此后的
    # _authorize/cleanup/_register 只读回核验、从不创建。注入是
    # 写操作，必须排在正向授权声明与生产硬拒之后——未过门的
    # 目标连身份账户都不许建。
    declared = os.environ.get("SALES_LIVE_TEST_INSTANCE", "")
    api_url = os.environ.get("SALES_STALWART_API_URL", "")
    if (
        declared != DOMAIN
        or DOMAIN == PRODUCTION_DOMAIN
        or PRODUCTION_DOMAIN in api_url
    ):
        # 与 _authorize_test_instance 同口径的前置拒绝（细节报错
        # 由随后正式授权给出，这里只保证注入绝不先行）。
        _authorize_test_instance()
    _assert_not_production()
    provision_instance_identity()
    _authorize_test_instance()
    # 起点清理（按创建登记回收先前运行残留的自建探针对象）
    cleanup()

    # L1 同步全覆盖（账户夹具带别名在建户时一并写入，形状经探针实证）
    domain_id = CLIENT.domain_id_for(DOMAIN)
    created = CLIENT.call(
        [
            [
                "x:Account/set",
                {"create": {"f": {
                    "@type": "User", "name": "s2fix1", "domainId": domain_id,
                    "credentials": {"0": {
                        "@type": "Password", "secret": "Fixture-Pass-123",
                    }},
                    "aliases": {"0": {
                        "enable": True, "name": "s2fix1alias",
                        "domainId": domain_id,
                    }},
                    "quotas": {"maxDiskQuota": QUOTA},
                    "roles": {"@type": "User"},
                    "description": "live fixture",
                }}},
                "c",
            ]
        ]
    )
    fix1 = CLIENT._args(created, "x:Account/set")["created"]["f"]["id"]
    _register("accounts", fix1, "s2fix1", domain_id)
    created_list = CLIENT.call(
        [
            [
                "x:MailingList/set",
                {"create": {"l": {
                    "name": "s2fixlist", "domainId": domain_id,
                    "aliases": {"0": {
                        "enable": True, "name": "s2fixlistalias",
                        "domainId": domain_id,
                    }},
                    "recipients": {},
                }}},
                "c",
            ]
        ]
    )
    list_id = CLIENT._args(created_list, "x:MailingList/set")["created"]["l"]["id"]
    _register("lists", list_id, "s2fixlist", domain_id)
    conn = fresh_conn()
    source = inventory.StalwartInventorySource(client=CLIENT, domain=DOMAIN)
    sync = inventory.sync_inventory(conn, source, now())
    expected = BASELINE_NAMES | {
        "s2fix1", "s2fix1alias", "s2fixlist", "s2fixlistalias",
    }
    got = {
        r["normalized_address"]
        for r in conn.execute("SELECT normalized_address FROM address_inventory")
    }
    report("L1 sync coverage", sync.ok and got == expected,
           f"missing={sorted(expected - got)} extra={sorted(got - expected)}")

    # L2 分页完整
    paged = CLIENT.list_accounts(page_size=2)
    full = CLIENT.list_accounts(page_size=200)
    report("L2 pagination",
           len(paged) == len(full) == len(BASELINE_NAMES) + 1,
           f"paged={len(paged)} full={len(full)}")

    # L3 方法级错误识别
    try:
        CLIENT.call([["x:Group/query", {"limit": 1}, "q"]])
        report("L3 method error detected", False, "no exception")
    except StalwartMethodError:
        report("L3 method error detected", True, "unknownMethod raised")

    # L4 Argon2id 往返
    phc_argon = credentials.hash_password("Argon2-Live-42!", "argon2id")
    argon_id = CLIENT.create_account(
        "s2argon", domain_id, phc_argon, QUOTA, "live argon2id"
    )
    _register("accounts", argon_id, "s2argon", domain_id)
    ok_login = imap_login(f"s2argon@{DOMAIN}", "Argon2-Live-42!")
    bad_login = imap_login(f"s2argon@{DOMAIN}", "Argon2-Live-42?")
    report("L4 argon2id import + IMAP", ok_login and not bad_login,
           f"login={ok_login} wrong_rejected={not bad_login} id={argon_id}")

    # L5 PBKDF2 回归
    phc_pbk = credentials.hash_password("Pbkdf2-Live-42!", "pbkdf2-sha256")
    pbk_id = CLIENT.create_account("s2pbk", domain_id, phc_pbk, QUOTA, "live pbkdf2")
    _register("accounts", pbk_id, "s2pbk", domain_id)
    ok_login = imap_login(f"s2pbk@{DOMAIN}", "Pbkdf2-Live-42!")
    report("L5 pbkdf2 import + IMAP", ok_login, f"login={ok_login}")

    # L8 配额写读回（独立一单）
    CLIENT.set_disk_quota(fix1, QUOTA)
    readback = CLIENT.disk_quota_of(CLIENT.get_account(fix1) or {})
    report("L8 quota write/readback", readback == QUOTA, f"quota={readback}")

    # L6 全链开户（真实客户端）
    conn2 = fresh_conn()
    fx = build_paid_order(conn2, "s2live1", "Live-Buyer-42!", "argon2id")
    status = provisioning.run_job(
        conn2, CLIENT, fx["job_id"], "live-worker", now(), DOMAIN
    )
    live_pid = (provisioning.get_job(conn2, fx["job_id"]) or {})[
        "stalwart_principal_id"
    ]
    if live_pid:
        _register("accounts", str(live_pid), "s2live1", domain_id)
    account = CLIENT.get_account(live_pid or "")
    quota = CLIENT.disk_quota_of(account or {})
    login_ok = imap_login(f"s2live1@{DOMAIN}", "Live-Buyer-42!")
    snap = committed.committed_snapshot(conn2, 0, now())
    violations = committed.snapshot_violations(conn2, snap)
    report(
        "L6 full provisioning live",
        status == "SUCCEEDED" and quota == QUOTA and login_ok
        and snap.sales_quota_bytes == QUOTA and not violations,
        f"status={status} quota={quota} imap={login_ok} "
        f"committed={snap.sales_quota_bytes} gen={snap.committed_generation} "
        f"violations={violations}",
    )
    # 重复事件幂等：再入队＋重跑，账户数不变
    before = len(CLIENT.list_accounts())
    provisioning.enqueue_provisioning(conn2, fx["order_no"], now())
    provisioning.run_job(conn2, CLIENT, fx["job_id"], "live-worker", now(), DOMAIN)
    after = len(CLIENT.list_accounts())
    report("L6b duplicate event idempotent", before == after,
           f"accounts {before}->{after}")

    # L7 他人账户不覆盖
    foreign_id = CLIENT.create_account(
        "s2foreign", domain_id, "Foreign-Live-42!", QUOTA, "external owner"
    )
    _register("accounts", foreign_id, "s2foreign", domain_id)
    conn3 = fresh_conn()
    fx3 = build_paid_order(
        conn3, "s2foreign", "Buyer-Other-42!", "pbkdf2-sha256", force_claim=True
    )
    status3 = provisioning.run_job(
        conn3, CLIENT, fx3["job_id"], "live-worker", now(), DOMAIN
    )
    foreign_ok = imap_login(f"s2foreign@{DOMAIN}", "Foreign-Live-42!")
    buyer_blocked = not imap_login(f"s2foreign@{DOMAIN}", "Buyer-Other-42!")
    report(
        "L7 foreign account untouched",
        status3 == "MANUAL_REVIEW" and foreign_ok and buyer_blocked,
        f"status={status3} foreign_login={foreign_ok} buyer_blocked={buyer_blocked}",
    )

    cleanup()
    failed = [t for t, ok, _ in RESULTS if not ok]
    print(f"== live evidence: {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS ==")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
