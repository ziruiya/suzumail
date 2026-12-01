#!/usr/bin/env python3
"""Isolated verification for upgrade.sh (p0-determinations-draft.md §1
step 4): runs ONLY against test accounts / test mail, never production
traffic. Checks:
  1. JMAP session for the primary test account;
  2. a marker mail submitted by the secondary account is delivered to
     the primary account and readable in full;
  3. the marker mail is then destroyed in both accounts (the upgrade
     snapshot predates it; on commit the data dir must not carry drill
     residue, on rollback it is discarded anyway).
Prints a JSON verdict; exit 0 = PASS.

Environment (defaults target the UMIDORI P0 test stack):
  VERIFY_HTTP_HOST/PORT   JMAP http endpoint (127.0.0.1 / 19080)
  VERIFY_SMTP_HOST/PORT   submission endpoint (container IP / 465)
  VERIFY_USER1_EMAIL/PW   primary test account
  VERIFY_USER2_EMAIL/PW   secondary test account
  UPGRADE_FAIL_AT=verify  drill hook: force a FAIL verdict
"""
import base64, http.client, imaplib, json, os, smtplib, ssl, sys, time

H = os.environ.get("VERIFY_HTTP_HOST", "127.0.0.1")
HP = int(os.environ.get("VERIFY_HTTP_PORT", "19080"))
SH = os.environ.get("VERIFY_SMTP_HOST", "10.252.0.2")
SP = int(os.environ.get("VERIFY_SMTP_PORT", "465"))
U1 = (os.environ.get("VERIFY_USER1_EMAIL", "loadtest@p0.local"),
      os.environ.get("VERIFY_USER1_PW", "P0-LoadTest-2026x"))
U2 = (os.environ.get("VERIFY_USER2_EMAIL", "aux@p0.local"),
      os.environ.get("VERIFY_USER2_PW", "P0-Aux-2026x"))
USING = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail",
         "urn:ietf:params:jmap:submission"]

def basic(u):
    return "Basic " + base64.b64encode(f"{u[0]}:{u[1]}".encode()).decode()

def jmap(u, methods):
    c = http.client.HTTPConnection(H, HP, timeout=60)
    body = json.dumps({"using": USING, "methodCalls": methods}).encode()
    c.request("POST", "/jmap", body,
              {"Authorization": basic(u), "Content-Type": "application/json"})
    r = c.getresponse(); data = r.read(); c.close()
    if r.status != 200:
        raise RuntimeError(f"JMAP HTTP {r.status}")
    return json.loads(data)["methodResponses"]

def session_acct(u):
    c = http.client.HTTPConnection(H, HP, timeout=30)
    c.request("GET", "/jmap/session", None, {"Authorization": basic(u)})
    r = c.getresponse(); data = r.read(); c.close()
    if r.status != 200:
        raise RuntimeError(f"session HTTP {r.status}")
    return list(json.loads(data)["accounts"].keys())[0]

def main():
    verdict = {"checks": {}, "pass": False}
    if os.environ.get("UPGRADE_FAIL_AT") == "verify":
        verdict["checks"]["forced_failure"] = "UPGRADE_FAIL_AT=verify (drill hook)"
        print(json.dumps(verdict)); return 1
    marker = f"upgrade-verify-{int(time.time())}"
    try:
        a1 = session_acct(U1); a2 = session_acct(U2)
        verdict["checks"]["session"] = "ok"
        msg = (f"From: {U2[0]}\r\nTo: {U1[0]}\r\n"
               f"Subject: [suzumail-upgrade-verify] {marker}\r\n\r\n{marker}\r\n")
        ctx = ssl._create_unverified_context()
        with smtplib.SMTP_SSL(SH, SP, context=ctx, timeout=30) as s:
            s.login(*U2); s.sendmail(U2[0], [U1[0]], msg.encode())
        verdict["checks"]["submit"] = "ok"
        found = None
        for _ in range(24):
            mr = jmap(U1, [["Email/query", {"accountId": a1,
                        "filter": {"subject": marker}}, "0"]])[0][1]
            if mr["ids"]:
                found = mr["ids"][0]; break
            time.sleep(5)
        if not found:
            raise RuntimeError("marker mail not delivered within 120s")
        mr = jmap(U1, [["Email/get", {"accountId": a1, "ids": [found],
                    "properties": ["subject", "textBody", "bodyValues"],
                    "fetchTextBodyValues": True}, "0"]])[0][1]
        body = mr["list"][0]["bodyValues"]
        if marker not in json.dumps(body):
            raise RuntimeError("marker mail body mismatch")
        verdict["checks"]["deliver_and_read"] = "ok"
        jmap(U1, [["Email/set", {"accountId": a1, "destroy": [found]}, "0"]])
        mr = jmap(U2, [["Email/query", {"accountId": a2,
                    "filter": {"subject": marker}}, "0"]])[0][1]
        if mr["ids"]:
            jmap(U2, [["Email/set", {"accountId": a2, "destroy": mr["ids"]}, "0"]])
        verdict["checks"]["cleanup"] = "ok"
        verdict["pass"] = True
        print(json.dumps(verdict)); return 0
    except Exception as e:
        verdict["checks"]["error"] = f"{type(e).__name__}: {e}"
        print(json.dumps(verdict)); return 1

if __name__ == "__main__":
    sys.exit(main())
