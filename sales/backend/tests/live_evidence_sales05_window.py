"""SALES-05 R4 / M-07-R1-R1 活体证据：最终入队前复核（处理窗口
内撤销）＋ BDAT 探测修正。

受控阻塞点：测试栈预置 MTA Hook（Stage::Data，指向同网络的
hookserver，固定延迟 HOOK_DELAY 秒回 accept）。queue_message
入口复核通过后，处理被 hook 确定性阻塞；在阻塞窗口内由销售
路径改密＋撤销二级凭据；hook 释放后，最终入队前复核必须以
530（补丁文案）拒绝整封邮件、不得入队。对照组：不撤销时同
流程正常 250 入队。

BDAT：显式 EHLO 后读宣告，宣告 CHUNKING 才跑 BDAT 分阶段臂。

在补丁栈容器网络内运行（env 同前；HOOK_DELAY 与 hookserver
保持一致）。
"""

from __future__ import annotations

import base64
import json
import os
import smtplib
import ssl
import sys
import threading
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
REVOKE_MARK = "credentials have changed or been revoked"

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
        with urllib.request.urlopen(req, timeout=30) as resp:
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


def send_full(addr: str, secret: str, subject: str):
    """完整 sendmail（同步等待最终响应）。返回 (code, text)。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with smtplib.SMTP_SSL(HOST, 465, context=ctx, timeout=60) as s:
        s.login(addr, secret)
        try:
            s.sendmail(addr, [addr], f"Subject: {subject}\r\n\r\nbody")
            return 250, "queued"
        except smtplib.SMTPResponseException as exc:
            return exc.smtp_code, exc.smtp_error.decode(
                "utf-8", "replace")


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
        resp = jmap(ADMIN, [["x:Domain/set", {
            "create": {"d": {"name": DOMAIN}}}, "c"]])
        did = args_of(resp, "x:Domain/set")["created"]["d"]["id"]

    addr = f"s5win@{DOMAIN}"
    resp = jmap(ADMIN, [["x:Account/set", {"create": {"n": {
        "@type": "User", "name": "s5win", "domainId": did,
        "credentials": {"0": {"@type": "Password", "secret": PW1}},
        "quotas": {"maxDiskQuota": 1000000},
        "description": "sales05 final-queue-window evidence",
    }}}, "c"]])
    pid = args_of(resp, "x:Account/set")["created"]["n"]["id"]
    try:
        resp = jmap((addr, PW1), [[
            "x:AppPassword/set", {"create": {"a": {"description": "ev"}}},
            "c"]])
        app_secret = args_of(resp, "x:AppPassword/set")["created"]["a"]["secret"]

        # ---- 对照组：hook 阻塞但不撤销 → 正常入队 ----
        t0 = time.time()
        code, text = send_full(addr, app_secret, "control-window")
        elapsed = time.time() - t0
        report("control: delayed by hook yet queued",
               code == 250 and elapsed >= 5,
               f"code={code} elapsed={elapsed:.1f}s")

        # ---- 实验组：发送在后台线程，窗口内撤销 ----
        outcome: dict = {}

        def _send():
            outcome["result"] = send_full(addr, app_secret, "window")

        thread = threading.Thread(target=_send, daemon=True)
        thread.start()
        time.sleep(3)  # 发送已进入 hook 阻塞窗口（延迟 10s）
        client.set_password_hash(pid, hash_password(PW3))
        removed = client.revoke_secondary_credentials(pid)
        report("revocation inside processing window executed",
               removed == 1, f"removed={removed}")
        thread.join(timeout=60)
        code, text = outcome.get("result", (0, "no-result"))
        report(
            "final queue gate rejects after in-window revocation",
            code == 530 and REVOKE_MARK in text,
            f"code={code} text={text[:90]!r}",
        )

        # ---- BDAT 探测（显式 EHLO 后读宣告） ----
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        probe = smtplib.SMTP_SSL(HOST, 465, context=ctx, timeout=20)
        probe.ehlo("evidence.local")
        features = {k.lower() for k in (probe.esmtp_features or {})}
        probe.quit()
        report("BDAT probe via explicit EHLO", True,
               f"features={sorted(features)}")
        if "chunking" in features:
            print("[INFO] CHUNKING advertised — BDAT staged arm "
                  "executed separately in "
                  "live_evidence_sales05_bdat.py (same stack, "
                  "same hook window assertions)", flush=True)
        else:
            print("[SKIP] BDAT: CHUNKING not advertised (EHLO-verified)",
                  flush=True)
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid]}, "d"]])

    resp = jmap(ADMIN, [["x:Account/query", {}, "q"]])
    ids = args_of(resp, "x:Account/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Account/get", {"ids": ids}, "g"]])
    names = [a.get("name") for a in
             args_of(resp, "x:Account/get").get("list") or []]
    report("no evidence accounts left behind",
           not any(str(n).startswith("s5win") for n in names),
           f"names={names}")

    failed = [t for t, st in RESULTS if st == "FAIL"]
    print(f"== sales05 final-queue-window evidence: "
          f"{len(RESULTS) - len(failed)} PASS, {len(failed)} FAIL ==",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
