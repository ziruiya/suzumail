"""SALES-05 R2 / M-07 活体证据：补丁版 Stalwart 上 SMTP 已建会话
撤销断言（GPT R1 关闭条件原文）：

- 旧主密码/旧应用密码建立 SMTP 认证会话 → 改密及二级凭据撤销
  → 保持原连接不主动断开 → 原连接后续提交必须被拒绝；
- 新密码正常使用；不影响其他账户与正常入站 SMTP 投递。

在补丁栈容器网络内运行（服务名 stalwart，env 同
live_evidence_sales05.py，SALES_LIVE_STACK_SERVICE 指定主机名）。
未补丁的 p0 栈上同一脚本的第 4/6 项应 FAIL（对照基线见 R1
证据：已建 SMTP 会话凭据删除后仍可发信）。
"""

from __future__ import annotations

import base64
import imaplib
import json
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sales_api.credentials import hash_password  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = os.environ["SALES_STALWART_API_URL"].rstrip("/")
ADMIN = (os.environ["SALES_STALWART_API_USER"],
         os.environ["SALES_STALWART_API_PASSWORD"])
HOST = os.environ.get("SALES_LIVE_SMTP_HOST", "stalwart")
DOMAIN = os.environ.get("SALES_LIVE_DOMAIN", "p0.local")
PW1 = "Probe-One-42!"
PW3 = "Probe-Three-42!"

RESULTS: list[tuple[str, str]] = []


def report(tag: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((tag, "PASS" if ok else "FAIL"))
    print(f"[{'PASS' if ok else 'FAIL'}] {tag} {detail}", flush=True)


def http(method, url, auth=None, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json"}
                                 if body else {})
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def jmap(auth, calls):
    status, text = http("POST", f"{API}/jmap", auth=auth, data={
        "using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"],
        "methodCalls": calls})
    if status != 200:
        raise RuntimeError(f"jmap HTTP {status}: {text[:200]}")
    return json.loads(text)


def args_of(resp, method):
    for entry in resp["methodResponses"]:
        if entry[0] == method:
            return entry[1]
        if entry[0] == "error":
            raise RuntimeError(f"method error: {entry[1]}")
    raise RuntimeError(f"missing {method}")


def smtp_connect(port=465):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return smtplib.SMTP_SSL(HOST, port, context=ctx, timeout=20)


def try_send(smtp, addr: str) -> tuple[bool, str]:
    try:
        smtp.sendmail(addr, [addr], "Subject: ev\r\n\r\nx")
        return True, ""
    except Exception as exc:
        code = getattr(exc, "smtp_code", None)
        return False, f"{type(exc).__name__}:{code}:{str(exc)[:60]}"


def main() -> int:
    client = StalwartClient(API, ADMIN[0], ADMIN[1])
    resp = jmap(ADMIN, [["x:Domain/query", {}, "q"]])
    dids = args_of(resp, "x:Domain/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Domain/get", {"ids": dids}, "g"]])
    domains = args_of(resp, "x:Domain/get").get("list") or []
    match = [d for d in domains if str(d.get("name")).lower() == DOMAIN]
    if match:
        did = match[0]["id"]
    else:
        # 全新存储（社区版构建不能开 SEL 存储）：自建测试域
        resp = jmap(ADMIN, [["x:Domain/set", {
            "create": {"d": {"name": DOMAIN}}}, "c"]])
        did = args_of(resp, "x:Domain/set")["created"]["d"]["id"]

    def create(name: str) -> str:
        resp = jmap(ADMIN, [["x:Account/set", {"create": {"n": {
            "@type": "User", "name": name, "domainId": did,
            "credentials": {"0": {"@type": "Password", "secret": PW1}},
            "quotas": {"maxDiskQuota": 1000000},
            "description": "sales05 smtp evidence",
        }}}, "c"]])
        return args_of(resp, "x:Account/set")["created"]["n"]["id"]

    # ---------- 臂 A：应用密码会话 ----------
    addr_a = f"s5smtp-a@{DOMAIN}"
    pid_a = create("s5smtp-a")
    try:
        resp = jmap((addr_a, PW1), [[
            "x:AppPassword/set", {"create": {"a": {"description": "ev"}}}, "c"]])
        app_secret = args_of(resp, "x:AppPassword/set")["created"]["a"]["secret"]
        smtp = smtp_connect()
        smtp.login(addr_a, app_secret)
        ok, detail = try_send(smtp, addr_a)
        report("A pre-change send on app-password session", ok, detail)
        client.set_password_hash(pid_a, hash_password(PW3))
        removed = client.revoke_secondary_credentials(pid_a)
        report("A secondary credentials revoked", removed == 1,
               f"removed={removed}")
        # 保持原连接：后续提交必须被拒（轮询至 20 秒看缓存失效时延）
        rejected, detail, waited = False, "", 0.0
        t0 = time.time()
        while time.time() - t0 < 20:
            ok, detail = try_send(smtp, addr_a)
            if not ok:
                rejected = True
                waited = time.time() - t0
                break
            time.sleep(2)
        report("A established SMTP session rejected after revocation",
               rejected, f"after={waited:.1f}s {detail}")
        try:
            smtp.quit()
        except Exception:
            pass
        try:
            s2 = smtp_connect()
            s2.login(addr_a, app_secret)
            s2.quit()
            app_ok = True
        except Exception:
            app_ok = False
        report("A fresh login with revoked app password rejected",
               not app_ok, "")
        s3 = smtp_connect()
        s3.login(addr_a, PW3)
        ok, detail = try_send(s3, addr_a)
        report("A fresh login with new main password can send", ok, detail)
        s3.quit()
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid_a]}, "d"]])

    # ---------- 臂 B：主密码会话 ----------
    addr_b = f"s5smtp-b@{DOMAIN}"
    pid_b = create("s5smtp-b")
    # 入站不受影响：未认证 MX 投递（收件人＝臂 B 账户）
    try:
        mx = smtplib.SMTP(HOST, 25, timeout=20)
        mx.sendmail("outsider@example.org", [addr_b],
                    "Subject: inbound-ev\r\n\r\nx")
        mx.quit()
        report("unauthenticated inbound delivery unaffected", True, "")
    except Exception as exc:
        report("unauthenticated inbound delivery unaffected", False,
               f"{type(exc).__name__}: {str(exc)[:80]}")
    try:
        smtp = smtp_connect()
        smtp.login(addr_b, PW1)
        ok, detail = try_send(smtp, addr_b)
        report("B pre-change send on main-password session", ok, detail)
        client.set_password_hash(pid_b, hash_password(PW3))
        rejected, detail, waited = False, "", 0.0
        t0 = time.time()
        while time.time() - t0 < 20:
            ok, detail = try_send(smtp, addr_b)
            if not ok:
                rejected = True
                waited = time.time() - t0
                break
            time.sleep(2)
        report("B established SMTP session rejected after password change",
               rejected, f"after={waited:.1f}s {detail}")
        try:
            smtp.quit()
        except Exception:
            pass
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid_b]}, "d"]])

    resp = jmap(ADMIN, [["x:Account/query", {}, "q"]])
    ids = args_of(resp, "x:Account/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Account/get", {"ids": ids}, "g"]])
    names = sorted(a.get("name") for a in
                   args_of(resp, "x:Account/get").get("list") or [])
    report("no evidence accounts left behind",
           not any(str(n).startswith("s5smtp") for n in names),
           f"names={names}")

    failed = [t for t, s in RESULTS if s == "FAIL"]
    print(f"== sales05 smtp evidence: {len(RESULTS) - len(failed)} PASS, "
          f"{len(failed)} FAIL ==", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
