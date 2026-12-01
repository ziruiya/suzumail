#!/usr/bin/env python3
"""Selftest for storage_scanner.py: fake JMAP server + fake clamd.

Covers the frozen contract behaviours without a live stack:
  clean message -> ledger 'clean', no move, no notification
  virus         -> moved to Quarantine + keyword virusdetected +
                   notification submitted to the account
  oversize      -> attachments total > limit: quarantine +
                   keyword oversizeattachments + notification
  incomplete    -> heuristic encrypted verdict: keyword
                   incompletescan, message NOT moved, notification
  stale sigs    -> new mail deferred (not scanned); after recovery
                   it is rescanned with priority
  backlog       -> >100 pending triggers the backlog alert;
                   a 20-minute-old pending message triggers the
                   timeliness-violation alert
  persistence   -> a fresh Scanner on the same state dir does not
                   rescan processed mail (clamd call count frozen)

Run: python3 selftest.py   (exit 0 = all pass)
"""

import importlib.util
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "storage_scanner", os.path.join(HERE, "storage_scanner.py"))
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)

FAILURES = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name +
          (f"  {extra}" if extra and not cond else ""))
    if not cond:
        FAILURES.append(name)


# ---------------------------------------------------------------------------
# Fake clamd
# ---------------------------------------------------------------------------

class FakeClamd(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(50)
        self.port = self.sock.getsockname()[1]
        self.calls = 0
        self._lock = threading.Lock()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn):
        with self._lock:
            self.calls += 1
        data = b""
        try:
            conn.settimeout(10)
            hdr = conn.recv(10)
            assert hdr == b"zINSTREAM\x00", hdr
            while True:
                ln = b""
                while len(ln) < 4:
                    part = conn.recv(4 - len(ln))
                    if not part:
                        break
                    ln += part
                n = int.from_bytes(ln, "big")
                if n == 0:
                    break
                got = 0
                while got < n:
                    part = conn.recv(min(65536, n - got))
                    if not part:
                        break
                    data += part
                    got += len(part)
            if b"EICARTEST" in data:
                resp = b"stream: Eicar-Test-Signature FOUND\x00"
            elif b"ENCRYPTEDZIP" in data:
                resp = b"stream: Heuristics.Encrypted.Zip FOUND\x00"
            else:
                resp = b"stream: OK\x00"
            conn.sendall(resp)
        except Exception:
            pass
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Fake JMAP server
# ---------------------------------------------------------------------------

class Store:
    def __init__(self):
        self.accounts = {
            "u1": {"email": "user@test.local", "mailboxes": [
                        {"id": "inbox1", "name": "INBOX", "role": "inbox",
                         "parentId": None}],
                   "messages": {}},
            "s1": {"email": "scanner@test.local", "mailboxes": [
                        {"id": "drafts1", "name": "Drafts", "role": "drafts",
                         "parentId": None},
                        {"id": "sinbox", "name": "INBOX", "role": "inbox",
                         "parentId": None}],
                   "messages": {}},
        }
        self.blobs = {}
        self.submissions = []
        self.counter = 0
        self.lock = threading.Lock()

    def add(self, acct, raw, subject, received_at, attachments=None):
        with self.lock:
            self.counter += 1
            mid = f"m{self.counter}"
            blob = f"b{self.counter}"
            self.blobs[blob] = raw
            self.accounts[acct]["messages"][mid] = {
                "id": mid, "blobId": blob,
                "messageId": [f"<{mid}@test.local>"],
                "subject": subject, "receivedAt": received_at,
                "mailboxIds": {"inbox1": True}, "keywords": {},
                "attachments": attachments or [], "size": len(raw)}
            return mid


STORE = Store()
ACCT_BY_AUTH = {"user@test.local": "u1", "scanner@test.local": "s1"}


class Handler(BaseHTTPRequestHandler):
    download_base = "http://x"      # set to the real base in main()

    def log_message(self, *a):
        pass

    def _auth_acct(self):
        import base64
        h = self.headers.get("Authorization", "")
        try:
            email = base64.b64decode(h[6:]).decode().split(":")[0]
        except Exception:
            return None
        return ACCT_BY_AUTH.get(email)

    def _send(self, code, obj, ctype="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        acct = self._auth_acct()
        if self.path == "/jmap/session":
            self._send(200, {
                "primaryAccounts": {"urn:ietf:params:jmap:mail": acct},
                "accounts": {},
                "downloadUrl": (self.download_base +
                                "/jmap/download/{accountId}/"
                                "{blobId}/{name}?accept={type}")})
            return
        if self.path.startswith("/jmap/download/"):
            parts = self.path.split("/")
            blob = parts[4]
            if blob in STORE.blobs:
                self._send(200, STORE.blobs[blob],
                           "application/octet-stream")
            else:
                self._send(404, {})
            return
        self._send(404, {})

    def do_POST(self):
        acct = self._auth_acct()
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        if self.path.startswith("/jmap/upload/"):
            target = self.path.split("/")[3]
            with STORE.lock:
                STORE.counter += 1
                blob = f"up{STORE.counter}"
                STORE.blobs[blob] = body
            self._send(201, {"accountId": target, "blobId": blob,
                             "type": "application/octet-stream",
                             "size": len(body)})
            return
        req = json.loads(body)
        responses = []
        for name, args, cid in req["methodCalls"]:
            responses.append([name, self.dispatch(acct, name, args), cid])
        self._send(200, {"methodResponses": responses})

    def dispatch(self, acct, name, args):
        acc = STORE.accounts[acct]
        if name == "Mailbox/get":
            return {"list": acc["mailboxes"], "notFound": []}
        if name == "Mailbox/set":
            created = {}
            for key, spec_ in (args.get("create") or {}).items():
                mid = "q-" + spec_["name"].lower()
                acc["mailboxes"].append(
                    {"id": mid, "name": spec_["name"], "role": None,
                     "parentId": None})
                created[key] = {"id": mid}
            return {"created": created, "updated": {}, "destroyed": []}
        if name == "Email/query":
            msgs = sorted(acc["messages"].values(),
                          key=lambda m: m["receivedAt"], reverse=True)
            ids = [m["id"] for m in msgs]
            pos = args.get("position", 0)
            lim = args.get("limit", 1000)
            return {"ids": ids[pos:pos + lim], "total": len(ids),
                    "position": pos}
        if name == "Email/get":
            out = []
            for mid in args["ids"]:
                m = acc["messages"].get(mid)
                if m:
                    out.append({k: m[k] for k in args["properties"]
                                if k in m})
            return {"list": out, "notFound": []}
        if name == "Email/set":
            created = {}
            for key, spec_ in (args.get("create") or {}).items():
                with STORE.lock:
                    STORE.counter += 1
                    mid = f"n{STORE.counter}"
                    acc["messages"][mid] = {
                        "id": mid, "blobId": "", "messageId": [],
                        "subject": spec_.get("subject", ""),
                        "receivedAt": "2026-12-01T00:00:00Z",
                        "mailboxIds": spec_.get("mailboxIds", {}),
                        "keywords": spec_.get("keywords", {}),
                        "attachments": [], "size": 0}
                    created[key] = {"id": mid}
            for mid, patch in (args.get("update") or {}).items():
                m = acc["messages"][mid]
                for k, v in patch.items():
                    if k == "mailboxIds":
                        m["mailboxIds"] = v
                    elif k.startswith("keywords/"):
                        m["keywords"][k.split("/", 1)[1]] = v
            return {"created": created, "updated": {}, "destroyed": []}
        if name == "Identity/get":
            return {"list": [{"id": "ident1"}], "notFound": []}
        if name == "EmailSubmission/set":
            created = {}
            for key, spec_ in (args.get("create") or {}).items():
                STORE.submissions.append(spec_)
                created[key] = {"id": "sub-" + key}
            return {"created": created, "updated": {}, "destroyed": []}
        raise AssertionError("unhandled " + name)


def iso_ago(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() - seconds))


def main():
    clamd = FakeClamd()
    clamd.start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    Handler.download_base = base

    tmp = tempfile.mkdtemp(prefix="scanner-selftest-")
    state_dir = os.path.join(tmp, "state")
    av_path = os.path.join(tmp, "av-state.json")

    def write_av(status):
        json.dump({"sig_status": status,
                   "watchdog_heartbeat": time.time()},
                  open(av_path, "w"))

    write_av("fresh")
    cfg = {
        "jmap_base": base, "jmap_tls_verify": False,
        "state_dir": state_dir, "av_state_file": av_path,
        "clamd": {"host": "127.0.0.1", "port": clamd.port,
                  "timeout_s": 10},
        "accounts": [{"email": "user@test.local", "password": "pw"}],
        "notifier": {"email": "scanner@test.local", "password": "pw"},
        "attachment_limit_bytes": 26214400,
        "cycle_interval_s": 300, "max_messages_per_cycle": 1000,
        "scan_workers": 1,
    }

    def ledger_status(email_id):
        db = sqlite3.connect(os.path.join(state_dir, "ledger.sqlite3"))
        row = db.execute("SELECT status FROM messages WHERE email_id=?",
                         (email_id,)).fetchone()
        db.close()
        return row[0] if row else None

    # Cycle 0: one pre-existing message -> bootstrap baseline.
    seed = STORE.add("u1", b"From: a@b\r\n\r\nold mail", "old",
                     iso_ago(86400))
    sc = ss.Scanner(cfg)
    sc.run_cycle()
    check("bootstrap seeds baseline", ledger_status(seed) == "baseline")
    check("baseline not scanned", clamd.calls == 0)

    # New arrivals of each verdict class.
    clean = STORE.add("u1", b"hello clean body", "clean", iso_ago(60))
    virus = STORE.add("u1", b"xx EICARTEST yy", "virus", iso_ago(50))
    over = STORE.add("u1", b"small body", "over", iso_ago(40),
                     attachments=[{"size": 27000000, "name": "a.bin"}])
    enc = STORE.add("u1", b"ENCRYPTEDZIP payload", "enc", iso_ago(30))
    sc.run_cycle()
    check("clean -> clean", ledger_status(clean) == "clean")
    check("virus -> quarantined", ledger_status(virus) == "quarantined")
    check("oversize -> quarantined", ledger_status(over) == "quarantined")
    check("incomplete -> incomplete", ledger_status(enc) == "incomplete")
    msgs = STORE.accounts["u1"]["messages"]
    check("virus moved to quarantine",
          msgs[virus]["mailboxIds"] == {"q-quarantine": True})
    check("virus keyword set",
          msgs[virus]["keywords"].get("virusdetected") is True)
    check("oversize keyword set",
          msgs[over]["keywords"].get("oversizeattachments") is True)
    check("incomplete keyword set, not moved",
          msgs[enc]["keywords"].get("incompletescan") is True
          and msgs[enc]["mailboxIds"] == {"inbox1": True})
    kinds = [s["envelope"]["rcptTo"][0]["email"]
             for s in STORE.submissions]
    check("3 notifications submitted to the account",
          kinds == ["user@test.local"] * 3, str(kinds))
    calls_after = clamd.calls
    check("clamd saw 4 messages", calls_after == 4, str(calls_after))

    # Persistence: a new Scanner instance must not rescan.
    sc2 = ss.Scanner(cfg)
    sc2.run_cycle()
    check("restart does not rescan", clamd.calls == calls_after)

    # Stale signatures: defer, then priority rescan after recovery.
    write_av("stale")
    deferred = STORE.add("u1", b"clean but stale era", "deferred",
                         iso_ago(20))
    sc2.run_cycle()
    check("stale era -> deferred", ledger_status(deferred) == "deferred")
    check("deferred not scanned", clamd.calls == calls_after)
    write_av("fresh")
    sc2.run_cycle()
    check("recovery -> priority rescan to clean",
          ledger_status(deferred) == "clean")

    # Backlog + timeliness alerts (evaluated before processing).
    old = STORE.add("u1", b"old pending", "oldpending", iso_ago(1500))
    for i in range(104):
        STORE.add("u1", b"bulk", f"bulk{i}", iso_ago(10))
    status = sc2.run_cycle()
    alerts = " ".join(status["alerts"])
    check("backlog alert fired", "backlog" in alerts, alerts)
    check("timeliness violation fired",
          "timeliness violation" in alerts, alerts)
    check("old pending eventually processed",
          ledger_status(old) == "clean")

    print()
    if FAILURES:
        print(f"SELFTEST FAILED: {FAILURES}")
        return 1
    print("SELFTEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
