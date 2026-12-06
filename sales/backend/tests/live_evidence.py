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

import imaplib
import os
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
BASELINE_NAMES = {"admin", "loadtest", "aux", "scanner"}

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
PRODUCTION_DOMAIN = "nopei.com"
REGISTRY_PATH = Path(
    os.environ.get(
        "SALES_LIVE_REGISTRY_PATH",
        str(Path.home() / ".suzumail-live-evidence-registry.json"),
    )
)


def _load_registry() -> dict:
    try:
        import json

        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("accounts", {})
            data.setdefault("lists", {})
            return data
    except Exception:  # noqa: BLE001 — 登记缺失/损坏＝无授权对象
        pass
    return {"accounts": {}, "lists": {}}


def _save_registry(reg: dict) -> None:
    import json

    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(REGISTRY_PATH)


def _register(kind: str, obj_id: str, name: str, domain_id: str) -> None:
    """对象创建成功后立即持久登记其 ID——清理的唯一授权来源。"""
    reg = _load_registry()
    reg[kind][obj_id] = {"name": name, "domainId": domain_id}
    _save_registry(reg)


def _authorize_test_instance() -> None:
    """正向授权＋生产硬拒（A09）。任一层不过即 SystemExit。"""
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
    # 服务器状态层：目标服务器实际托管生产域 → 无论连接字符串
    # 如何伪装（IP/localhost/代理）都拒绝。
    try:
        CLIENT.domain_id_for(PRODUCTION_DOMAIN)
    except Exception:  # noqa: BLE001 — 域不存在＝非生产服务器
        return
    raise SystemExit(
        "live_evidence refuses: target server actually hosts the "
        f"production domain {PRODUCTION_DOMAIN}"
    )


def cleanup() -> None:
    """只删创建登记中的对象 ID（名称/域仅作附加校验）并验基线。"""
    _authorize_test_instance()
    try:
        reg = _load_registry()
        accounts = {str(a["id"]): a for a in CLIENT.list_accounts()}
        for obj_id, meta in list(reg["accounts"].items()):
            acct = accounts.get(obj_id)
            if acct is None:
                reg["accounts"].pop(obj_id, None)
                continue
            if str(acct.get("name", "")) != meta["name"] or str(
                acct.get("domainId", "")
            ) != meta["domainId"]:
                # 登记与现状不符：不删（附加校验），保留登记待查。
                report("CLEANUP registry mismatch (kept)", False,
                       f"account {obj_id} name/domain changed")
                continue
            CLIENT.delete_account(obj_id)
            reg["accounts"].pop(obj_id, None)
        lists = {str(l["id"]): l for l in CLIENT.list_mailing_lists()}
        for obj_id, meta in list(reg["lists"].items()):
            lst = lists.get(obj_id)
            if lst is None:
                reg["lists"].pop(obj_id, None)
                continue
            if str(lst.get("name", "")) != meta["name"] or str(
                lst.get("domainId", "")
            ) != meta["domainId"]:
                report("CLEANUP registry mismatch (kept)", False,
                       f"list {obj_id} name/domain changed")
                continue
            CLIENT.call(
                [["x:MailingList/set", {"destroy": [obj_id]}, "d"]]
            )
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
    report("L2 pagination", len(paged) == len(full) == 5,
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
