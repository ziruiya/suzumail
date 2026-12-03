"""SALES-05 R3 / M-07-R1 活体证据：SMTP 事务中途撤销的最终接受
硬门（GPT R2 裁决关闭条件原文）：

- 已认证会话先完成 MAIL FROM＋RCPT TO（均 250），此时凭据被
  销售路径撤销/改密，随后 DATA 提交整封邮件——必须以补丁的
  具体拒绝码 530 5.7.0（"credentials have changed or been
  revoked"）拒绝，不得入队。断言校验拒绝码与文案，不把任意
  网络异常计为通过。
- 若服务器宣告 CHUNKING，BDAT 末块路径同样断言。

在补丁栈容器网络内运行（env 同 live_evidence_sales05_smtp.py）。
"""

from __future__ import annotations

import base64
import json
import os
import smtplib
import socket
import ssl
import sys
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


class RawSmtp:
    """最小原始 SMTP 客户端：分阶段命令＋逐行读回。"""

    def __init__(self, host: str, port: int = 465):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout=20)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        self.buf = b""
        self.greeting = self._read_reply()

    def _read_reply(self) -> tuple[int, str]:
        lines = []
        while True:
            while b"\r\n" not in self.buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("server closed connection")
                self.buf += chunk
            line, self.buf = self.buf.split(b"\r\n", 1)
            text = line.decode("utf-8", "replace")
            lines.append(text)
            if len(text) < 4 or text[3] != "-":
                break
        code = int(lines[-1][:3])
        return code, "\n".join(lines)

    def cmd(self, line: str) -> tuple[int, str]:
        self.sock.sendall(line.encode() + b"\r\n")
        return self._read_reply()

    def data(self, payload: bytes) -> tuple[int, str]:
        code, text = self.cmd("DATA")
        if code != 354:
            return code, text
        self.sock.sendall(payload + b"\r\n.\r\n")
        return self._read_reply()

    def close(self):
        try:
            self.cmd("QUIT")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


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

    addr = f"s5mid@{DOMAIN}"
    resp = jmap(ADMIN, [["x:Account/set", {"create": {"n": {
        "@type": "User", "name": "s5mid", "domainId": did,
        "credentials": {"0": {"@type": "Password", "secret": PW1}},
        "quotas": {"maxDiskQuota": 1000000},
        "description": "sales05 mid-transaction evidence",
    }}}, "c"]])
    pid = args_of(resp, "x:Account/set")["created"]["n"]["id"]
    try:
        resp = jmap((addr, PW1), [[
            "x:AppPassword/set", {"create": {"a": {"description": "ev"}}},
            "c"]])
        app_secret = args_of(resp, "x:AppPassword/set")["created"]["a"]["secret"]

        # ---- 分阶段事务：AUTH → MAIL FROM → RCPT TO → 撤销 → DATA
        s = RawSmtp(HOST)
        code, _ = s.cmd("EHLO evidence.local")
        report("EHLO accepted", code == 250, f"code={code}")
        token = base64.b64encode(
            f"\x00{addr}\x00{app_secret}".encode()).decode()
        code, _ = s.cmd(f"AUTH PLAIN {token}")
        report("AUTH with app password accepted", code == 235,
               f"code={code}")
        code, _ = s.cmd(f"MAIL FROM:<{addr}>")
        report("MAIL FROM accepted before revocation", code == 250,
               f"code={code}")
        code, _ = s.cmd(f"RCPT TO:<{addr}>")
        report("RCPT TO accepted before revocation", code == 250,
               f"code={code}")
        # 事务中途：销售路径改密＋撤销二级凭据
        client.set_password_hash(pid, hash_password(PW3))
        removed = client.revoke_secondary_credentials(pid)
        report("mid-transaction revocation executed", removed == 1,
               f"removed={removed}")
        code, text = s.data(b"Subject: mid-tx\r\n\r\nshould-not-queue")
        report(
            "DATA after mid-transaction revocation rejected with 530",
            code == 530 and REVOKE_MARK in text,
            f"code={code} text={text[:90]!r}",
        )
        s.close()

        # ---- 对照：新凭据完整事务可正常入队 ----
        s2 = RawSmtp(HOST)
        s2.cmd("EHLO evidence.local")
        token2 = base64.b64encode(
            f"\x00{addr}\x00{PW3}".encode()).decode()
        code, _ = s2.cmd(f"AUTH PLAIN {token2}")
        ok_auth = code == 235
        code, _ = s2.cmd(f"MAIL FROM:<{addr}>")
        code2, _ = s2.cmd(f"RCPT TO:<{addr}>")
        code3, text3 = s2.data(b"Subject: control\r\n\r\nshould-queue")
        report("control transaction with new password queues",
               ok_auth and code == 250 and code2 == 250 and code3 == 250,
               f"auth/data={code3}")
        s2.close()

        # ---- BDAT 路径（服务器宣告 CHUNKING 时） ----
        probe = smtplib.SMTP_SSL(
            HOST, 465, context=ssl._create_unverified_context(),
            timeout=20)
        features = probe.esmtp_features or {}
        probe.quit()
        if "chunking" in {k.lower() for k in features}:
            s3 = RawSmtp(HOST)
            s3.cmd("EHLO evidence.local")
            token3 = base64.b64encode(
                f"\x00{addr}\x00{PW3}".encode()).decode()
            code, _ = s3.cmd(f"AUTH PLAIN {token3}")
            code, _ = s3.cmd(f"MAIL FROM:<{addr}>")
            code, _ = s3.cmd(f"RCPT TO:<{addr}>")
            report("BDAT setup accepted", code == 250, f"code={code}")
            # 再次改密使 s3 的令牌失效，然后 BDAT LAST 提交
            client.set_password_hash(pid, hash_password(PW1))
            body = b"Subject: bdat\r\n\r\nchunk-body"
            s3.sock.sendall(
                f"BDAT {len(body)} LAST\r\n".encode() + body)
            code, text = s3._read_reply()
            report(
                "BDAT LAST after revocation rejected with 530",
                code == 530 and REVOKE_MARK in text,
                f"code={code} text={text[:90]!r}",
            )
            s3.close()
        else:
            print("[SKIP] BDAT: CHUNKING not advertised", flush=True)
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid]}, "d"]])

    resp = jmap(ADMIN, [["x:Account/query", {}, "q"]])
    ids = args_of(resp, "x:Account/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Account/get", {"ids": ids}, "g"]])
    names = [a.get("name") for a in
             args_of(resp, "x:Account/get").get("list") or []]
    report("no evidence accounts left behind",
           not any(str(n).startswith("s5mid") for n in names),
           f"names={names}")

    failed = [t for t, st in RESULTS if st == "FAIL"]
    print(f"== sales05 mid-transaction evidence: "
          f"{len(RESULTS) - len(failed)} PASS, {len(failed)} FAIL ==",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
