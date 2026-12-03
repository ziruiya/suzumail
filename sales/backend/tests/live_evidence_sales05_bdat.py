"""SALES-05 R4 / M-07-R1-R1 活体证据（BDAT 臂）：CHUNKING 已宣告，
BDAT 与 DATA 共用 queue_message 入队点，最终入队前复核对 BDAT
同样生效——受控阻塞点（MTA Hook Stage::Data 延迟）窗口内撤销后，
BDAT 整封须以 530（补丁文案）拒绝；对照组同流程正常 250。

在补丁栈容器网络内运行（env 同 window 脚本；HOOK_DELAY 一致）。
"""

from __future__ import annotations

import os
import socket
import ssl
import sys
import threading
import time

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


class RawSMTP:
    def __init__(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((HOST, 465), timeout=60)
        self.sock = ctx.wrap_socket(raw, server_hostname=HOST)
        self.buf = b""
        self.read_resp()

    def read_resp(self):
        while True:
            while b"\r\n" not in self.buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise RuntimeError("connection closed")
                self.buf += chunk
            line, self.buf = self.buf.split(b"\r\n", 1)
            text = line.decode("utf-8", "replace")
            if len(text) >= 4 and text[3] == " ":
                return int(text[:3]), text[4:]

    def cmd(self, line: str):
        self.sock.sendall(line.encode() + b"\r\n")
        return self.read_resp()

    def bdat_last(self, msg: bytes):
        self.sock.sendall(f"BDAT {len(msg)} LAST\r\n".encode() + msg)
        return self.read_resp()

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def bdat_send(addr: str, secret: str, subject: str):
    import base64
    s = RawSMTP()
    try:
        code, _ = s.cmd("EHLO evidence.local")
        assert code == 250, code
        token = base64.b64encode(
            f"\x00{addr}\x00{secret}".encode()).decode()
        code, text = s.cmd(f"AUTH PLAIN {token}")
        assert code == 235, (code, text)
        code, text = s.cmd(f"MAIL FROM:<{addr}>")
        assert code == 250, (code, text)
        code, text = s.cmd(f"RCPT TO:<{addr}>")
        assert code == 250, (code, text)
        msg = (f"Subject: {subject}\r\nFrom: {addr}\r\nTo: {addr}\r\n"
               f"\r\nbody\r\n").encode()
        return s.bdat_last(msg)
    finally:
        s.close()


def main() -> int:
    # 账户脚手架与 window 脚本同口径（同栈串行运行不冲突）
    import base64 as b64
    import json
    import urllib.request
    import urllib.error

    def http(method, url, auth=None, data=None):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(
            url, data=body, method=method,
            headers={"Content-Type": "application/json"} if body else {})
        if auth:
            token = b64.b64encode(
                f"{auth[0]}:{auth[1]}".encode()).decode()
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

    addr = f"s5bdat@{DOMAIN}"
    resp = jmap(ADMIN, [["x:Account/set", {"create": {"n": {
        "@type": "User", "name": "s5bdat", "domainId": did,
        "credentials": {"0": {"@type": "Password", "secret": PW1}},
        "quotas": {"maxDiskQuota": 1000000},
        "description": "sales05 bdat evidence",
    }}}, "c"]])
    pid = args_of(resp, "x:Account/set")["created"]["n"]["id"]
    try:
        resp = jmap((addr, PW1), [[
            "x:AppPassword/set", {"create": {"a": {"description": "ev"}}},
            "c"]])
        app_secret = args_of(resp, "x:AppPassword/set")["created"]["a"]["secret"]

        t0 = time.time()
        code, text = bdat_send(addr, app_secret, "control-bdat")
        elapsed = time.time() - t0
        report("BDAT control: delayed by hook yet queued",
               code == 250 and elapsed >= 5,
               f"code={code} elapsed={elapsed:.1f}s text={text[:60]!r}")

        outcome: dict = {}

        def _send():
            outcome["result"] = bdat_send(addr, app_secret, "window-bdat")

        thread = threading.Thread(target=_send, daemon=True)
        thread.start()
        time.sleep(3)
        client.set_password_hash(pid, hash_password(PW3))
        removed = client.revoke_secondary_credentials(pid)
        report("BDAT revocation inside processing window executed",
               removed == 1, f"removed={removed}")
        thread.join(timeout=60)
        code, text = outcome.get("result", (0, "no-result"))
        report("BDAT final queue gate rejects after in-window revocation",
               code == 530 and REVOKE_MARK in text,
               f"code={code} text={text[:90]!r}")
    finally:
        jmap(ADMIN, [["x:Account/set", {"destroy": [pid]}, "d"]])

    resp = jmap(ADMIN, [["x:Account/query", {}, "q"]])
    ids = args_of(resp, "x:Account/query").get("ids") or []
    resp = jmap(ADMIN, [["x:Account/get", {"ids": ids}, "g"]])
    names = [a.get("name") for a in
             args_of(resp, "x:Account/get").get("list") or []]
    report("no evidence accounts left behind",
           not any(str(n).startswith("s5bdat") for n in names),
           f"names={names}")

    failed = [t for t, st in RESULTS if st == "FAIL"]
    print(f"== sales05 bdat evidence: "
          f"{len(RESULTS) - len(failed)} PASS, {len(failed)} FAIL ==",
          flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
