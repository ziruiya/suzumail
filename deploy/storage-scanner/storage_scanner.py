#!/usr/bin/env python3
"""SuzuMail storage-entry periodic scanner.

Implements the frozen SuzuMail contract for the mail that the realtime
milter chain cannot cover (p0-determinations-r3 section 1 / section 4,
p0-determinations-r2 section 3):

  * Mail stored through the storage entry points (IMAP APPEND, JMAP
    drafts, Email/import) -- and, by construction, every other newly
    stored message not yet in the ledger -- is scanned asynchronously
    on a 5-minute cycle against a scanner-side ClamAV (clamd INSTREAM).
  * Virus hit        -> move to the account's Quarantine mailbox, add
                        keyword "virusdetected", notify the account.
  * Attachment total -> decoded attachment bytes (the server's own JMAP
    > 25 MiB            attachment accounting, the same list the
                        realtime milter rule was reconciled against in
                        P1) over the limit: same quarantine handling,
                        keyword "oversizeattachments", notify.
  * Incomplete scan  -> clamd alert verdicts (encrypted archive /
    (cannot fully       exceeds limits, via the scanner-side clamd
     inspect)           config AlertEncrypted / AlertExceedsMax):
                        keyword "incompletescan", notify the account,
                        message stays in place, original headers are
                        never modified.
  * While the signature database is stale (>72h, state published by
    the ClamAV watchdog in av-state.json) new stored mail is NOT
    counted as scanned: it is registered as deferred and rescanned
    with priority once signatures recover.
  * Backlog / timeliness alerts (r3 section 3): pending > 100 ->
    alert; oldest unscanned > 10 min -> warning; > 15 min -> a scan
    timeliness violation is recorded and alerted. 15 minutes is a
    service target under normal operation, not an absolute bound.

State: a SQLite ledger in the state directory keyed by
(account, JMAP email id) with the Message-ID recorded for every
processed message. Restarts never rescan the full mailbox: ids in the
ledger are skipped. The first cycle for an account with an empty
ledger seeds all pre-existing mail as "baseline" (it predates the
tool; in production the tool starts with the server) and only mail
stored afterwards goes through the scan queue.

Bounded resources: at most scan_workers messages are processed
concurrently (default 2), each clamd scan has a hard timeout
(default 120 s), at most max_messages_per_cycle messages are
processed per cycle (default 500), and one message's raw bytes are
held in memory at a time per worker (server-side message cap is
42 MiB, so worst case is a few tens of MiB per worker).

Stdlib only. Configuration is a JSON file (see config.example.json);
account passwords may be indirected through environment variables
("password_env"). Alerts are structured JSON log lines plus a
machine-readable status file (scanner-status.json in the state
directory); routing them to mail/webhook is a deployment-stage
wrapper around those two channels (see README).
"""

import argparse
import base64
import http.client
import json
import os
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

KEYWORD_VIRUS = "virusdetected"
KEYWORD_OVERSIZE = "oversizeattachments"
KEYWORD_INCOMPLETE = "incompletescan"

STATUS_BASELINE = "baseline"
STATUS_PENDING = "pending"
STATUS_DEFERRED = "deferred"        # stored while signatures stale
STATUS_CLEAN = "clean"
STATUS_QUARANTINED = "quarantined"
STATUS_INCOMPLETE = "incomplete"
STATUS_ERROR = "error"

USING = ["urn:ietf:params:jmap:core",
         "urn:ietf:params:jmap:mail",
         "urn:ietf:params:jmap:submission"]


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")) \
                .timestamp()
        except ValueError:
            return None


class Logger:
    def __init__(self, log_path=""):
        self._lock = threading.Lock()
        self._file = open(log_path, "a", buffering=1) if log_path else None

    def log(self, obj):
        obj = {"ts": now_iso(), **obj}
        line = json.dumps(obj, ensure_ascii=False)
        with self._lock:
            print(line, flush=True)
            if self._file:
                self._file.write(line + "\n")

    def info(self, event, **kw):
        self.log({"event": event, **kw})

    def alert(self, event, **kw):
        self.log({"level": "ALERT", "event": event, **kw})


# ---------------------------------------------------------------------------
# JMAP client (basic auth, one HTTP connection per call -> thread safe)
# ---------------------------------------------------------------------------

class JmapError(Exception):
    pass


class JmapClient:
    def __init__(self, base, email, password, tls_verify=True, timeout=60):
        self.base = base.rstrip("/")
        self.email = email
        self.password = password
        self.timeout = timeout
        self._auth = "Basic " + base64.b64encode(
            f"{email}:{password}".encode()).decode()
        ctx = None
        if self.base.startswith("https") and not tls_verify:
            ctx = ssl._create_unverified_context()
        # Never honour environment proxies: a server-side tool must
        # talk to its mail server directly.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx))
        self._session = None

    def _request(self, method, url, data=None, content_type=None):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        if content_type:
            req.add_header("Content-Type", content_type)
        # The server rate-limits its HTTP API (429). A 429 means the
        # request was rejected before processing, so retrying with
        # backoff is safe for every call this client makes.
        delay = 1.0
        for attempt in range(6):
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.code == 429 and attempt < 5:
                    time.sleep(delay)
                    delay = min(delay * 2, 30.0)
                    continue
                return e.code, body
            except (urllib.error.URLError, OSError,
                    http.client.HTTPException) as e:
                raise JmapError(f"transport error: {e}")

    def session(self):
        if self._session is None:
            status, data = self._request("GET", self.base + "/jmap/session")
            if status != 200:
                raise JmapError(f"session HTTP {status}")
            self._session = json.loads(data)
        return self._session

    def account_id(self):
        s = self.session()
        return s["primaryAccounts"]["urn:ietf:params:jmap:mail"]

    def call(self, methods, using=None):
        body = json.dumps({"using": using or USING,
                           "methodCalls": methods}).encode()
        status, data = self._request("POST", self.base + "/jmap", body,
                                     "application/json")
        if status != 200:
            raise JmapError(f"jmap HTTP {status}: {data[:200]!r}")
        return json.loads(data)["methodResponses"]

    def download(self, account_id, blob_id):
        s = self.session()
        url = s["downloadUrl"]
        url = url.replace("{accountId}", account_id) \
                 .replace("{blobId}", blob_id) \
                 .replace("{name}", "message.eml") \
                 .replace("{type}", "application/octet-stream")
        if url.startswith("/"):
            url = self.base + url
        status, data = None, None
        try:
            status, data = self._request("GET", url)
        except JmapError:
            status = None
        if status != 200:
            # Fall back to the canonical path on our own base: the
            # session template may carry a public host name that is
            # not reachable from the scanner's vantage point.
            url = (f"{self.base}/jmap/download/{account_id}/{blob_id}"
                   "/message.eml")
            status, data = self._request("GET", url)
        if status != 200:
            raise JmapError(f"download HTTP {status}")
        return data

    def upload(self, account_id, raw, ctype="application/octet-stream"):
        url = f"{self.base}/jmap/upload/{account_id}/"
        status, data = self._request("POST", url, raw, ctype)
        if status != 201:
            raise JmapError(f"upload HTTP {status}: {data[:200]!r}")
        return json.loads(data)["blobId"]


# ---------------------------------------------------------------------------
# clamd client (INSTREAM over TCP)
# ---------------------------------------------------------------------------

class ClamdError(Exception):
    pass


def clamd_instream(host, port, data, timeout=120, chunk=65536):
    """Returns (verdict, name): verdict in {"clean","found","error"}."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"zINSTREAM\x00")
            for i in range(0, len(data), chunk):
                part = data[i:i + chunk]
                s.sendall(len(part).to_bytes(4, "big") + part)
            s.sendall(b"\x00\x00\x00\x00")
            resp = b""
            while True:
                block = s.recv(4096)
                if not block:
                    break
                resp += block
    except OSError as e:
        raise ClamdError(f"clamd unreachable: {e}")
    text = resp.decode("utf-8", "replace").strip("\x00").strip()
    # Forms: "stream: OK" | "stream: <name> FOUND" | "stream: <...> ERROR"
    if text.endswith("OK"):
        return "clean", ""
    if "FOUND" in text:
        name = text.split(":", 1)[1].strip()
        if name.endswith("FOUND"):
            name = name[:-len("FOUND")].strip()
        return "found", name
    raise ClamdError(f"clamd response: {text!r}")


def classify_found(name):
    """Map a clamd FOUND name to 'virus' or 'incomplete'.

    The scanner-side clamd runs with AlertEncrypted / AlertExceedsMax,
    so content it could not fully inspect comes back as a heuristic
    alert instead of OK (p0-determinations-r2 section 3)."""
    if "Encrypted" in name or "Limits.Exceeded" in name:
        return "incomplete"
    return "virus"


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS messages("
            " account TEXT, email_id TEXT, message_id TEXT, subject TEXT,"
            " received_at TEXT, first_seen REAL, status TEXT,"
            " detail TEXT, attempts INTEGER DEFAULT 0, updated_at REAL,"
            " PRIMARY KEY(account, email_id))")
        self.db.commit()
        self._lock = threading.Lock()

    def known_ids(self, account):
        with self._lock:
            return {r[0] for r in self.db.execute(
                "SELECT email_id FROM messages WHERE account=?",
                (account,))}

    def count_status(self, account, status):
        with self._lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE account=? AND status=?",
                (account, status)).fetchone()[0]

    def total_rows(self, account):
        with self._lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE account=?",
                (account,)).fetchone()[0]

    def upsert(self, account, email_id, message_id, subject, received_at,
               status, detail=""):
        with self._lock:
            self.db.execute(
                "INSERT INTO messages(account,email_id,message_id,subject,"
                "received_at,first_seen,status,detail,attempts,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,0,?)"
                " ON CONFLICT(account,email_id) DO UPDATE SET"
                " message_id=excluded.message_id, subject=excluded.subject,"
                " received_at=excluded.received_at,"
                " status=excluded.status, detail=excluded.detail,"
                " updated_at=excluded.updated_at",
                (account, email_id, message_id, subject, received_at,
                 time.time(), status, detail, time.time()))
            self.db.commit()

    def set_status(self, account, email_id, status, detail="",
                   bump_attempt=False):
        with self._lock:
            self.db.execute(
                "UPDATE messages SET status=?, detail=?, updated_at=?"
                + (", attempts=attempts+1" if bump_attempt else "")
                + " WHERE account=? AND email_id=?",
                (status, detail, time.time(), account, email_id))
            self.db.commit()

    def queue(self, account):
        """Work queue rows: deferred first (oldest first, priority
        rescan), then pending (newest first)."""
        with self._lock:
            deferred = self.db.execute(
                "SELECT email_id,message_id,subject,received_at,attempts"
                " FROM messages WHERE account=? AND status=?"
                " ORDER BY received_at ASC",
                (account, STATUS_DEFERRED)).fetchall()
            pending = self.db.execute(
                "SELECT email_id,message_id,subject,received_at,attempts"
                " FROM messages WHERE account=? AND status=?"
                " ORDER BY received_at DESC",
                (account, STATUS_PENDING)).fetchall()
            retry = self.db.execute(
                "SELECT email_id,message_id,subject,received_at,attempts"
                " FROM messages WHERE account=? AND status=?"
                " AND attempts<3 ORDER BY received_at DESC",
                (account, STATUS_ERROR)).fetchall()
        return deferred, pending, retry

    def queue_stats(self, account):
        # GPT 全审 M5-47：未决状态必须全入监控——此前只计
        # pending+deferred，error（含重试耗尽）从积压计数与最老
        # 未扫年龄里消失，扫描器故障时会报出「积压为空」的假象。
        with self._lock:
            n, oldest = self.db.execute(
                "SELECT COUNT(*), MIN(received_at) FROM messages"
                " WHERE account=? AND status IN (?,?,?)",
                (account, STATUS_PENDING, STATUS_DEFERRED,
                 STATUS_ERROR)).fetchone()
        return n or 0, oldest


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------

class Scanner:
    def __init__(self, cfg):
        self.cfg = cfg
        self.state_dir = cfg["state_dir"]
        os.makedirs(self.state_dir, exist_ok=True)
        self.log = Logger(cfg.get("log_file", ""))
        self.ledger = Ledger(os.path.join(self.state_dir, "ledger.sqlite3"))
        self.limit = int(cfg.get("attachment_limit_bytes", 26214400))
        self.quarantine_name = cfg.get("quarantine_mailbox", "Quarantine")
        self._notifier = None

    # -- shared AV state (published by the ClamAV watchdog) -------------
    def av_state(self):
        path = self.cfg.get("av_state_file", "")
        max_age = float(self.cfg.get("av_state_max_age_s", 600))
        if not path or not os.path.exists(path):
            return {"sig_status": "unknown", "reason": "no av-state file"}
        try:
            st = json.load(open(path))
        except (OSError, ValueError) as e:
            return {"sig_status": "unknown", "reason": f"av-state: {e}"}
        hb = st.get("watchdog_heartbeat") or 0
        if time.time() - hb > max_age:
            return {"sig_status": "unknown",
                    "reason": "watchdog heartbeat stale"}
        return st

    # -- JMAP helpers ----------------------------------------------------
    def mailboxes(self, client, account_id):
        resp = client.call([["Mailbox/get", {"accountId": account_id}, "0"]])
        return resp[0][1]["list"]

    def ensure_quarantine(self, client, account_id):
        for mb in self.mailboxes(client, account_id):
            if mb["name"] == self.quarantine_name and not mb.get("parentId"):
                return mb["id"]
        resp = client.call([["Mailbox/set", {
            "accountId": account_id,
            "create": {"q": {"name": self.quarantine_name}}}, "0"]])
        created = resp[0][1].get("created", {})
        if "q" not in created:
            raise JmapError(f"quarantine create failed: {resp}")
        return created["q"]["id"]

    def query_all_ids(self, client, account_id):
        ids, position = [], 0
        while True:
            resp = client.call([["Email/query", {
                "accountId": account_id, "filter": {},
                "sort": [{"property": "receivedAt", "isAscending": False}],
                "position": position, "limit": 1000,
                "calculateTotal": True}, "0"]])
            args = resp[0][1]
            page = args["ids"]
            ids.extend(page)
            position += len(page)
            total = args.get("total")
            if not page or len(page) < 1000:
                return ids
            if total is not None and position >= total:
                return ids

    def get_props(self, client, account_id, ids):
        out = {}
        props = ["id", "blobId", "messageId", "subject", "receivedAt",
                 "mailboxIds", "keywords", "attachments", "size"]
        for i in range(0, len(ids), 200):
            resp = client.call([["Email/get", {
                "accountId": account_id, "ids": ids[i:i + 200],
                "properties": props}, "0"]])
            for msg in resp[0][1]["list"]:
                out[msg["id"]] = msg
        return out

    # -- notification ----------------------------------------------------
    def notifier_client(self):
        if self._notifier is None:
            n = self.cfg["notifier"]
            pw = n.get("password") or os.environ.get(
                n.get("password_env", ""), "")
            self._notifier = JmapClient(
                self.cfg["jmap_base"], n["email"], pw,
                self.cfg.get("jmap_tls_verify", True))
        return self._notifier

    def notify(self, account_email, kind, subject, detail):
        client = self.notifier_client()
        acct = client.account_id()
        resp = client.call([["Identity/get", {"accountId": acct}, "0"]])
        identity_id = resp[0][1]["list"][0]["id"]
        resp = client.call([["Mailbox/get", {"accountId": acct}, "0"]])
        drafts = next(mb["id"] for mb in resp[0][1]["list"]
                      if mb.get("role") == "drafts")
        titles = {
            "virus": "[SuzuMail] Virus quarantined / ウイルスを隔離しました",
            "oversize": "[SuzuMail] Attachment limit exceeded / "
                        "添付合計超過のため隔離しました",
            "incomplete": "[SuzuMail] Mail could not be fully scanned / "
                          "メールを完全にはスキャンできませんでした",
        }
        body = (
            "This is an automatic notice from the SuzuMail storage "
            "scanner.\n\n"
            f"Action: {kind}\n"
            f"Original subject: {subject}\n"
            f"Detail: {detail}\n\n"
            "The original message headers were not modified.\n")
        resp = client.call([["Email/set", {
            "accountId": acct,
            "create": {"n": {
                "mailboxIds": {drafts: True},
                "keywords": {"$draft": True},
                "from": [{"email": client.email}],
                "to": [{"email": account_email}],
                "subject": titles[kind],
                "textBody": [{"partId": "b", "type": "text/plain"}],
                "bodyValues": {"b": {"value": body}},
            }}}, "0"]])
        created = resp[0][1].get("created", {})
        if "n" not in created:
            raise JmapError(f"notify create failed: {resp}")
        email_id = created["n"]["id"]
        resp = client.call([["EmailSubmission/set", {
            "accountId": acct,
            "create": {"s": {
                "emailId": email_id, "identityId": identity_id,
                "envelope": {
                    "mailFrom": {"email": client.email},
                    "rcptTo": [{"email": account_email}]}}}}, "0"]],
            using=USING)
        if "s" not in resp[0][1].get("created", {}):
            raise JmapError(f"notify submit failed: {resp}")

    def _email_set_verified(self, client, account_id, email_id, update):
        """Email/set 且必须有权威确认（GPT 全审 M5-45）。

        此前三处隔离/打标调用只看 HTTP 200 就把台账记成成功：
        JMAP 方法级 error 或 notUpdated 都能让一封已确认的病毒信
        留在原邮箱而台账显示「已隔离」。现在应答必须同时满足：
        方法名不是 error、目标邮件出现在 updated 中、不在
        notUpdated 中——否则抛 JmapError，由周期循环把该行记为
        error 并重试，绝不记假成功。"""
        resp = client.call([["Email/set", {
            "accountId": account_id,
            "update": {email_id: update}}, "0"]])
        name = resp[0][0] if resp and resp[0] else None
        result = resp[0][1] if resp and len(resp[0]) > 1 else None
        if name == "error" or not isinstance(result, dict):
            raise JmapError(f"Email/set method error: {resp!r}")
        not_updated = result.get("notUpdated") or {}
        if email_id in not_updated:
            raise JmapError(
                f"Email/set notUpdated for {email_id}: "
                f"{not_updated[email_id]!r}")
        if email_id not in (result.get("updated") or {}):
            raise JmapError(
                f"Email/set did not confirm update of {email_id}: {resp!r}")

    # -- per-message processing ------------------------------------------
    def process(self, client, account_id, quarantine_id, account_email,
                row):
        email_id, _mid, _subj, _rcvd, _att = row
        props = self.get_props(client, account_id, [email_id]).get(email_id)
        if props is None:      # vanished between query and get
            self.ledger.set_status(account_email, email_id, STATUS_CLEAN,
                                   "vanished before scan")
            return
        subject = props.get("subject") or ""
        attach_total = sum(a.get("size", 0)
                           for a in props.get("attachments") or [])
        raw = client.download(account_id, props["blobId"])
        verdict, name = clamd_instream(
            self.cfg["clamd"]["host"], int(self.cfg["clamd"]["port"]), raw,
            timeout=float(self.cfg["clamd"].get("timeout_s", 120)))
        if verdict == "found" and classify_found(name) == "virus":
            self._email_set_verified(client, account_id, email_id, {
                "mailboxIds": {quarantine_id: True},
                f"keywords/{KEYWORD_VIRUS}": True})
            self.ledger.set_status(account_email, email_id,
                                   STATUS_QUARANTINED, f"virus: {name}")
            self.notify(account_email, "virus", subject,
                        f"ClamAV signature: {name}. The message was moved "
                        f"to the {self.quarantine_name} mailbox.")
            self.log.alert("virus_quarantined", account=account_email,
                           email_id=email_id, signature=name,
                           subject=subject)
            return
        if attach_total > self.limit:
            self._email_set_verified(client, account_id, email_id, {
                "mailboxIds": {quarantine_id: True},
                f"keywords/{KEYWORD_OVERSIZE}": True})
            self.ledger.set_status(
                account_email, email_id, STATUS_QUARANTINED,
                f"attachments {attach_total} > {self.limit}")
            self.notify(account_email, "oversize", subject,
                        f"Attachments total {attach_total} bytes, over "
                        f"the {self.limit}-byte limit. The message was "
                        f"moved to the {self.quarantine_name} mailbox.")
            self.log.alert("oversize_quarantined", account=account_email,
                           email_id=email_id, attach_total=attach_total,
                           subject=subject)
            return
        if verdict == "found":   # incomplete-scan alert verdict
            self._email_set_verified(client, account_id, email_id, {
                f"keywords/{KEYWORD_INCOMPLETE}": True})
            self.ledger.set_status(account_email, email_id,
                                   STATUS_INCOMPLETE, f"alert: {name}")
            self.notify(account_email, "incomplete", subject,
                        f"ClamAV could not fully inspect this message "
                        f"({name}). It was left in place and marked "
                        f"'{KEYWORD_INCOMPLETE}'.")
            self.log.alert("incomplete_scan", account=account_email,
                           email_id=email_id, reason=name, subject=subject)
            return
        self.ledger.set_status(account_email, email_id, STATUS_CLEAN,
                               f"attachments {attach_total} bytes")

    # -- one cycle ---------------------------------------------------------
    def run_cycle(self):
        cfg = self.cfg
        av = self.av_state()
        sig_status = av.get("sig_status", "unknown")
        status = {"ts": now_iso(), "sig_status": sig_status,
                  "accounts": {}, "alerts": []}
        if sig_status != "fresh":
            msg = (f"AV state is '{sig_status}' "
                   f"({av.get('reason', av.get('detail', ''))}); stored "
                   "mail is deferred, not counted as scanned")
            status["alerts"].append(msg)
            self.log.alert("av_state_not_fresh", detail=msg)
        for acct_cfg in cfg["accounts"]:
            email_addr = acct_cfg["email"]
            pw = acct_cfg.get("password") or os.environ.get(
                acct_cfg.get("password_env", ""), "")
            client = JmapClient(cfg["jmap_base"], email_addr, pw,
                                cfg.get("jmap_tls_verify", True))
            try:
                account_id = client.account_id()
                qid = self.ensure_quarantine(client, account_id)
                self._cycle_account(client, account_id, qid, email_addr,
                                    sig_status, status)
            except Exception as e:
                self.log.alert("account_cycle_failed", account=email_addr,
                               error=f"{type(e).__name__}: {e}")
                status["accounts"][email_addr] = {"error": str(e)}
        with open(os.path.join(self.state_dir, "scanner-status.json"),
                  "w") as f:
            json.dump(status, f, ensure_ascii=False, indent=1)
        return status

    def _cycle_account(self, client, account_id, qid, email_addr,
                       sig_status, status):
        cfg = self.cfg
        ids = self.query_all_ids(client, account_id)
        known = self.ledger.known_ids(email_addr)
        new_ids = [i for i in ids if i not in known]
        bootstrap = self.ledger.total_rows(email_addr) == 0 and bool(ids)
        if new_ids and bootstrap:
            # Fast path: seed pre-existing mail by email id only.
            # Fetching properties for a whole pre-existing mailbox
            # would cost one request batch per 200 messages and add
            # nothing -- baseline mail predates the tool and is never
            # scanned. Message-IDs are recorded for every message the
            # tool actually processes (all post-bootstrap mail).
            for eid in new_ids:
                self.ledger.upsert(email_addr, eid, None, "", "",
                                   STATUS_BASELINE, "bootstrap seed")
            self.log.info("discovered", account=email_addr,
                          new=len(new_ids), bootstrap=True)
        elif new_ids:
            props = self.get_props(client, account_id, new_ids)
            for eid in new_ids:
                p = props.get(eid, {})
                self.ledger.upsert(
                    email_addr, eid,
                    (p.get("messageId") or [None])[0]
                    if isinstance(p.get("messageId"), list)
                    else p.get("messageId"),
                    p.get("subject") or "", p.get("receivedAt") or "",
                    STATUS_PENDING, "")
            self.log.info("discovered", account=email_addr,
                          new=len(new_ids), bootstrap=False)
        # Timeliness / backlog alerts, evaluated before processing.
        pending_n, oldest = self.ledger.queue_stats(email_addr)
        acct_status = {"pending": pending_n, "alerts": []}
        if pending_n > int(cfg.get("backlog_alert_count", 100)):
            a = f"backlog: {pending_n} unscanned messages for {email_addr}"
            acct_status["alerts"].append(a)
            status["alerts"].append(a)
            self.log.alert("backlog", account=email_addr, pending=pending_n)
        oldest_ts = parse_iso(oldest)
        if oldest_ts:
            age = time.time() - oldest_ts
            acct_status["oldest_pending_age_s"] = round(age)
            if age > float(cfg.get("oldest_violation_s", 900)):
                a = (f"scan timeliness violation: oldest unscanned "
                     f"message for {email_addr} is {round(age)}s old")
                acct_status["alerts"].append(a)
                status["alerts"].append(a)
                self.log.alert("timeliness_violation", account=email_addr,
                               age_s=round(age))
            elif age > float(cfg.get("oldest_warn_s", 600)):
                a = (f"oldest unscanned message for {email_addr} is "
                     f"{round(age)}s old")
                acct_status["alerts"].append(a)
                status["alerts"].append(a)
                self.log.alert("oldest_pending_warn", account=email_addr,
                               age_s=round(age))
        if sig_status != "fresh":
            # Register the whole queue as deferred; rescan has priority
            # once signatures recover. Nothing counts as scanned now.
            deferred, pending, _retry = self.ledger.queue(email_addr)
            for row in pending:
                self.ledger.set_status(email_addr, row[0], STATUS_DEFERRED,
                                       f"signatures {sig_status}")
            acct_status["deferred"] = len(deferred) + len(pending)
            status["accounts"][email_addr] = acct_status
            return
        deferred, pending, retry = self.ledger.queue(email_addr)
        work = [(r, True) for r in deferred] + \
               [(r, False) for r in pending] + [(r, False) for r in retry]
        work = work[:int(cfg.get("max_messages_per_cycle", 500))]
        acct_status["processing"] = len(work)
        acct_status["priority_rescan"] = len(deferred)
        workers = int(cfg.get("scan_workers", 2))

        def handle(item):
            row, _prio = item
            try:
                self.process(client, account_id, qid, email_addr, row)
            except ClamdError as e:
                self.ledger.set_status(email_addr, row[0], STATUS_ERROR,
                                       str(e), bump_attempt=True)
                self.log.alert("scan_error", account=email_addr,
                               email_id=row[0], error=str(e))
            except Exception as e:
                self.ledger.set_status(email_addr, row[0], STATUS_ERROR,
                                       f"{type(e).__name__}: {e}",
                                       bump_attempt=True)
                self.log.alert("process_error", account=email_addr,
                               email_id=row[0],
                               error=f"{type(e).__name__}: {e}")

        if workers > 1 and len(work) > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(handle, work))
        else:
            for item in work:
                handle(item)
        _n, _o = self.ledger.queue_stats(email_addr)
        acct_status["pending_after"] = _n
        status["accounts"][email_addr] = acct_status
        self.log.info("cycle_account_done", account=email_addr,
                      processed=len(work), pending_after=_n)


def load_config(path):
    cfg = json.load(open(path))
    cfg.setdefault("state_dir", "/var/lib/suzumail-scanner")
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true",
                    help="run a single cycle and exit")
    args = ap.parse_args()
    cfg = load_config(args.config)
    scanner = Scanner(cfg)
    interval = float(cfg.get("cycle_interval_s", 300))
    while True:
        t0 = time.time()
        try:
            scanner.run_cycle()
        except Exception as e:
            scanner.log.alert("cycle_failed",
                              error=f"{type(e).__name__}: {e}")
        if args.once:
            return
        time.sleep(max(1.0, interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
