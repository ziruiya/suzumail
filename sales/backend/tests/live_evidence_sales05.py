"""SALES-05 活体证据：在 p0 真实 Stalwart 上实证改密后会话撤销矩阵
（契约 §G 六项）。走销售侧真实代码路径（StalwartClient 的指针
patch 改密 + 二级凭据撤销 + 登录验证），不是探针脚本。

执行环境：宿主机网关 IP 已被 p0 的防爆破按源 IP 持久封禁（探针
阶段多次失败登录触发——与 2026-12-02 生产事故同机制），故本
脚本在 p0 容器网络内运行（源 IP 为容器地址，不受封禁影响）：

  docker run --rm --network suzumail-p0_default \
    --env-file <env> -v <backend>:/app -w /app python:3.12-slim \
    sh -c "pip install -q httpx argon2-cffi && \
           python tests/live_evidence_sales05.py"

env：SALES_STALWART_API_URL=http://suzumail-p0-stalwart:8080、
SALES_STALWART_API_USER/PASSWORD＝p0 管理凭据、
SALES_LIVE_IMAP_HOST/SMTP_HOST=suzumail-p0-stalwart。

判定：硬断言失败 exit 1；SMTP 已建会话不撤销是原生限制，记
LIMIT 不算失败（无等效实现，如实登记）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import imaplib
import json
import os
import smtplib
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sales_api.credentials import hash_password  # noqa: E402
from sales_api.stalwart_client import StalwartClient  # noqa: E402

API = os.environ["SALES_STALWART_API_URL"].rstrip("/")
ADMIN = (os.environ["SALES_STALWART_API_USER"],
         os.environ["SALES_STALWART_API_PASSWORD"])
HOST = os.environ.get("SALES_LIVE_IMAP_HOST", "suzumail-p0-stalwart")
DOMAIN = os.environ.get("SALES_LIVE_DOMAIN", "p0.local")
PW1 = "Probe-One-42!"
PW3 = "Probe-Three-42!"
TOTP_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
OTP_URL = f"otpauth://totp/x?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

RESULTS: list[tuple[str, str]] = []


def report(tag: str, status: str, detail: str = "") -> None:
    RESULTS.append((tag, status))
    print(f"[{status}] {tag} {detail}", flush=True)


def totp(secret_b32: str, when: int | None = None) -> str:
    when = int(time.time()) if when is None else when
    key = base64.b32decode(secret_b32)
    digest = hmac.new(key, struct.pack(">Q", when // 30), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[off:off + 4])[0] & 0x7FFFFFFF) % 10**6:06d}"


def http(method, url, auth=None, data=None, form=None):
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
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


def domain_id() -> str:
    resp = jmap(ADMIN, [["x:Domain/query", {}, "q"]])
    dids = args_of(resp, "x:Domain/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Domain/get", {"ids": dids}, "g"]])
    return next(d["id"] for d in args_of(resp, "x:Domain/get").get("list") or []
                if str(d.get("name")).lower() == DOMAIN)


def create_account(did: str, name: str) -> str:
    resp = jmap(ADMIN, [["x:Account/set", {"create": {"n": {
        "@type": "User", "name": name, "domainId": did,
        "credentials": {"0": {"@type": "Password", "secret": PW1}},
        "quotas": {"maxDiskQuota": 1000000}, "roles": {"@type": "User"},
        "description": "sales05 live evidence",
    }}}, "c"]])
    return args_of(resp, "x:Account/set")["created"]["n"]["id"]


def imap_connect(address: str, password: str):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = imaplib.IMAP4_SSL(HOST, 993, ssl_context=ctx)
    conn.login(address, password)
    return conn


def noop_result(conn) -> str:
    try:
        return conn.noop()[0]
    except Exception as exc:  # BYE/abort 都算被撤销
        return f"EXC:{type(exc).__name__}"


def device_flow(client_id: str, address: str, password: str,
                with_totp: bool):
    status, text = http("POST", f"{API}/auth/device", form={
        "client_id": client_id, "scope": "openid profile email"})
    if status != 200:
        return None, None
    dev = json.loads(text)
    payload = {"type": "authDevice", "accountName": address,
               "accountSecret": password, "code": dev["user_code"],
               "consent": True}
    if with_totp:
        payload["mfaToken"] = totp(TOTP_SECRET)
    status2, text2 = http("POST", f"{API}/api/auth", data=payload)
    if status2 != 200 or '"verified"' not in text2:
        if with_totp:
            payload["mfaToken"] = totp(TOTP_SECRET, int(time.time()) + 30)
            status2, text2 = http("POST", f"{API}/api/auth", data=payload)
    if status2 != 200 or '"verified"' not in text2:
        return None, None
    for _ in range(12):
        status3, text3 = http("POST", f"{API}/auth/token", form={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": dev["device_code"], "client_id": client_id})
        if status3 == 200:
            tok = json.loads(text3)
            return tok.get("access_token"), tok.get("refresh_token")
        time.sleep(2)
    return None, None


def bearer_status(token: str) -> int:
    req = urllib.request.Request(
        f"{API}/jmap", method="POST",
        data=json.dumps({"using": ["urn:ietf:params:jmap:core"],
                         "methodCalls": [["Core/echo", {"x": 1}, "e"]]}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return -1


def main() -> int:
    client = StalwartClient(API, ADMIN[0], ADMIN[1])
    did = domain_id()
    # ---- OAuth 客户端注册（loopback，含 device/refresh 授权） ----
    status, text = http("POST", f"{API}/auth/register", data={
        "client_name": "sales05-evidence",
        "redirect_uris": ["http://127.0.0.1/callback"],
        "grant_types": ["authorization_code",
                        "urn:ietf:params:oauth:grant-type:device_code",
                        "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    })
    oauth_client = json.loads(text).get("client_id") if status in (200, 201) else None
    report("oauth client registered", "PASS" if oauth_client else "FAIL",
           f"http={status}")

    # ================= 账户 A：TOTP + 应用密码 + OAuth 令牌 =========
    addr_a = f"s5ev-a@{DOMAIN}"
    pid_a = create_account(did, "s5ev-a")
    try:
        resp = jmap((addr_a, PW1), [[
            "x:AppPassword/set", {"create": {"a": {"description": "ev"}}}, "c"]])
        app_secret = args_of(resp, "x:AppPassword/set")["created"]["a"]["secret"]
        jmap(ADMIN, [["x:Account/set", {"update": {
            pid_a: {"credentials/0/otpUrl": OTP_URL}}}, "u"]])
        access1, refresh1 = device_flow(oauth_client, addr_a, PW1, True)
        report("A device flow (pw1+totp) issues tokens",
               "PASS" if access1 else "FAIL", "")
        report("A bearer valid before change",
               "PASS" if access1 and bearer_status(access1) == 200 else "FAIL", "")
        imap_app = imap_connect(addr_a, app_secret)
        count0 = int(imap_app.select("INBOX")[1][0])
        # 已建 SMTP 会话（撤销前建立，撤销后测原生行为）
        sctx = ssl.create_default_context()
        sctx.check_hostname = False
        sctx.verify_mode = ssl.CERT_NONE
        smtp = smtplib.SMTP_SSL(HOST, 465, context=sctx, timeout=20)
        smtp.login(addr_a, app_secret)
        # ---- 销售路径改密 + 撤销步 ----
        client.set_password_hash(pid_a, hash_password(PW3))
        removed = client.revoke_secondary_credentials(pid_a)
        report("A secondary credentials revoked by sales step",
               "PASS" if removed == 1 else "FAIL", f"removed={removed}")
        verified = client.verify_user_login(addr_a, PW3)
        report("A verify_user_login on TOTP account is False (MFA by design)",
               "PASS" if verified is False else "FAIL", "")
        creds = client.get_account_credentials(pid_a)
        types = sorted(c.get("@type") for c in creds.values())
        report("A credential graph after change = Password only, TOTP kept",
               "PASS" if types == ["Password"]
               and creds[next(iter(creds))].get("otpUrl") == "****" else "FAIL",
               f"types={types}")
        code = bearer_status(access1) if access1 else -1
        report("A oauth access token rejected after change",
               "PASS" if code in (401, 403) else "FAIL", f"http={code}")
        if refresh1:
            status4, text4 = http("POST", f"{API}/auth/token", form={
                "grant_type": "refresh_token", "refresh_token": refresh1,
                "client_id": oauth_client})
            report("A oauth refresh token rejected after change",
                   "PASS" if status4 in (400, 401) else "FAIL",
                   f"http={status4}")
        try:
            bad = imap_connect(addr_a, PW1)
            bad.logout()
            old_ok = True
        except Exception:
            old_ok = False
        report("A old password login rejected", "PASS" if not old_ok else "FAIL", "")
        try:
            bad = imap_connect(addr_a, app_secret)
            bad.logout()
            app_ok = True
        except Exception:
            app_ok = False
        report("A revoked app password login rejected",
               "PASS" if not app_ok else "FAIL", "")
        access2, _ = device_flow(oauth_client, addr_a, PW3, True)
        report("A device flow (new pw + totp) succeeds — TOTP preserved",
               "PASS" if access2 else "FAIL", "")
        # 已建应用密码 IMAP 会话：撤销+新认证后应被 BYE（轮询 15 秒）
        revoked = False
        for _ in range(8):
            if noop_result(imap_app) != "OK":
                revoked = True
                break
            time.sleep(2)
        report("A established app-password IMAP session revoked",
               "PASS" if revoked else "FAIL", "")
        try:
            imap_app.logout()
        except Exception:
            pass
        report("A new access token valid after change",
               "PASS" if access2 and bearer_status(access2) == 200
               else "FAIL", "")
        try:
            smtp.sendmail(addr_a, [addr_a], "Subject: ev\r\n\r\nx")
            report("A established SMTP session NOT revoked (native limit)",
                   "LIMIT", "SMTP stack never revalidates sessions")
        except Exception as exc:
            report("A established SMTP session NOT revoked (native limit)",
                   "LIMIT", f"unexpectedly revoked: {str(exc)[:60]}")
        try:
            smtp.quit()
        except Exception:
            pass
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid_a]}, "d"]])

    # ================= 账户 B：无 TOTP，主密码既有会话 ==============
    addr_b = f"s5ev-b@{DOMAIN}"
    pid_b = create_account(did, "s5ev-b")
    try:
        imap_main = imap_connect(addr_b, PW1)
        imap_main.select("INBOX")
        # 先自投一封信，改密后核对邮件数据不变
        sctx_b = ssl.create_default_context()
        sctx_b.check_hostname = False
        sctx_b.verify_mode = ssl.CERT_NONE
        smtp_b = smtplib.SMTP_SSL(HOST, 465, context=sctx_b, timeout=20)
        smtp_b.login(addr_b, PW1)
        smtp_b.sendmail(addr_b, [addr_b], "Subject: ev-b\r\n\r\nbody")
        smtp_b.quit()
        count_b0 = None
        for _ in range(10):
            count_b0 = int(imap_main.select("INBOX")[1][0])
            if count_b0 >= 1:
                break
            time.sleep(2)
        report("B seed message delivered", "PASS" if count_b0 == 1
               else "FAIL", f"count={count_b0}")
        client.set_password_hash(pid_b, hash_password(PW3))
        removed_b = client.revoke_secondary_credentials(pid_b)
        verified_b = client.verify_user_login(addr_b, PW3)
        report("B verify_user_login with new password succeeds",
               "PASS" if verified_b else "FAIL", "")
        res = noop_result(imap_main)
        deadline = time.time() + 15
        while res == "OK" and time.time() < deadline:
            time.sleep(2)
            res = noop_result(imap_main)
        report("B established main-password IMAP session revoked",
               "PASS" if res != "OK" else "FAIL", f"noop={res}")
        try:
            imap_main.logout()
        except Exception:
            pass
        try:
            ok_conn = imap_connect(addr_b, PW3)
            count_b1 = int(ok_conn.select("INBOX")[1][0])
            ok_conn.logout()
            new_ok = True
        except Exception:
            count_b1 = None
            new_ok = False
        report("B new password login works", "PASS" if new_ok else "FAIL", "")
        report("B mail data unchanged after change",
               "PASS" if count_b1 == count_b0 else "FAIL",
               f"{count_b0}->{count_b1}")
        report("B no secondary credentials to revoke",
               "PASS" if removed_b == 0 else "FAIL", f"removed={removed_b}")
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid_b]}, "d"]])

    # ---- 基线恢复核对 ----
    resp = jmap(ADMIN, [["x:Account/query", {}, "q"]])
    ids = args_of(resp, "x:Account/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Account/get", {"ids": ids}, "g"]])
    names = sorted(a.get("name") for a in
                   args_of(resp, "x:Account/get").get("list") or [])
    report("baseline accounts restored",
           "PASS" if names == ["admin", "aux", "loadtest", "scanner"]
           else "FAIL", f"names={names}")

    failed = [t for t, s in RESULTS if s == "FAIL"]
    limits = [t for t, s in RESULTS if s == "LIMIT"]
    print(f"== sales05 live evidence: "
          f"{len(RESULTS) - len(failed) - len(limits)} PASS, "
          f"{len(limits)} LIMIT, {len(failed)} FAIL ==", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
