#!/usr/bin/env python3
"""Apply the SuzuMail frozen settings manifest (settings-manifest.json)
to a Stalwart instance through its management JMAP API (x:* objects).

Idempotent: reads every object first, patches only differing fields,
then reads back and reports. Default mode is --dry-run (report only).

Milters and throttles are matched by stable identity (milter: port;
throttle: key composition), not by object id, so the same manifest
works on the P0 test stack and on production.

Listener policy is REPORT-ONLY here: production minimal-open (no POP3,
no plaintext IMAP, no Exchange/EAS) is realized by the port set in
docker-compose.yml and by listener provisioning at install time; this
script lists the listeners it finds so drift is visible.

Environment:
  STALWART_MGMT_URL    (default http://127.0.0.1:19080)
  STALWART_ADMIN_AUTH  "user:password" for the admin account
                       (default: recovery admin via env on test stack)
Usage: apply-settings.py [--apply] [--manifest PATH]
"""
import base64, http.client, json, os, sys, urllib.parse

BASE = urllib.parse.urlparse(os.environ.get("STALWART_MGMT_URL", "http://127.0.0.1:19080"))
AUTH_RAW = os.environ.get("STALWART_ADMIN_AUTH", "admin:P0-Recovery-2026x")
AUTH = "Basic " + base64.b64encode(AUTH_RAW.encode()).decode()
ACCT = os.environ.get("STALWART_ADMIN_ACCOUNT", "d333333")
USING = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]

def call(methods):
    conn = http.client.HTTPConnection(BASE.hostname, BASE.port, timeout=60)
    body = json.dumps({"using": USING, "methodCalls": methods}).encode()
    conn.request("POST", "/jmap", body,
                 {"Authorization": AUTH, "Content-Type": "application/json"})
    r = conn.getresponse(); data = r.read(); conn.close()
    if r.status != 200:
        raise RuntimeError(f"HTTP {r.status}: {data[:300]}")
    return json.loads(data)["methodResponses"]

def get(t, ids):
    return call([[f"{t}/get", {"accountId": ACCT, "ids": ids}, "0"]])[0][1]["list"]

def query_ids(t):
    mr = call([[f"{t}/query", {"accountId": ACCT}, "0"]])[0][1]
    return mr.get("ids", [])

def patch(t, oid, fields):
    # GPT 全审 M5-64：方法级 error 应答与 notUpdated 同等对待，且
    # 目标对象必须出现在 updated 中才算写入成功——只查
    # notUpdated 时，error 应答会被静默当作成功。
    resp = call([[f"{t}/set", {"accountId": ACCT, "update": {oid: fields}}, "0"]])[0]
    if resp[0] == "error":
        raise RuntimeError(f"{t}/{oid} method error: {resp[1]}")
    mr = resp[1]
    if mr.get("notUpdated"):
        raise RuntimeError(f"{t}/{oid} notUpdated: {mr['notUpdated']}")
    if oid not in (mr.get("updated") or {}):
        raise RuntimeError(f"{t}/{oid} not confirmed in updated: {mr}")

def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}/{k}" if prefix else k
        if isinstance(v, dict) and v and set(v.keys()) not in ({"count", "period"},):
            out.update(flatten(v, key))
        else:
            out[key] = v
    return out

def evaluate(manifest):
    """Read current state and diff against the manifest.

    Returns (ok, changes, missing, plan): plan entries are
    (type, object_id, patch_fields) ready for patch(); missing
    entries name mandatory objects (milters/throttles) that do not
    exist at all — a patch cannot create them, so their presence is
    a hard failure for --apply (GPT 全审 M5-63)."""
    changes, ok, missing, plan = [], [], [], []

    # --- singletons ------------------------------------------------------
    for t, fields in manifest["singletons"].items():
        want = flatten({k: v for k, v in fields.items() if not k.startswith("_")})
        cur = get(t, ["singleton"])[0]
        flat_cur = flatten({k: v for k, v in cur.items() if k != "id"})
        diff = {}
        for path, val in want.items():
            if flat_cur.get(path) != val:
                diff[path] = val
        if diff:
            changes.append((t, "singleton", diff))
            # Build a /set patch: plain fields directly; "a/b/c"
            # paths by deep-setting into a copy of the current
            # top-level value (whole-field replace).
            patch_fields = {}
            for path, val in diff.items():
                parts = path.split("/")
                if len(parts) == 1:
                    patch_fields[path] = val
                else:
                    top = parts[0]
                    if top not in patch_fields:
                        patch_fields[top] = json.loads(json.dumps(cur[top]))
                    node = patch_fields[top]
                    for p in parts[1:-1]:
                        node = node[p]
                    node[parts[-1]] = val
            plan.append((t, "singleton", patch_fields))
        else:
            ok.append(t)

    # --- milters (match by port) ------------------------------------------
    milter_ids = query_ids("x:MtaMilter")
    milters = get("x:MtaMilter", milter_ids) if milter_ids else []
    for spec in manifest["milters"]["match_by_host"]:
        target = next((m for m in milters if m["port"] == spec["port"]), None)
        if target is None:
            changes.append(("x:MtaMilter", f"port {spec['port']}", "MISSING OBJECT"))
            missing.append(("x:MtaMilter", f"port {spec['port']}"))
            continue
        diff = {k: v for k, v in spec.items()
                if k not in ("host",) and target.get(k) != v}
        if diff:
            changes.append(("x:MtaMilter", target["id"], diff))
            plan.append(("x:MtaMilter", target["id"], diff))
        else:
            ok.append(f"x:MtaMilter:{spec['port']}")

    # --- throttles (match by key composition) ------------------------------
    th_ids = query_ids("x:MtaInboundThrottle")
    throttles = get("x:MtaInboundThrottle", th_ids) if th_ids else []
    for spec in manifest["throttles"]["match_by_key"]:
        target = next((x for x in throttles if x.get("key") == spec["key"]), None)
        if target is None:
            changes.append(("x:MtaInboundThrottle", str(spec["key"]), "MISSING OBJECT"))
            missing.append(("x:MtaInboundThrottle", str(spec["key"])))
            continue
        if target.get("rate") != spec["rate"]:
            changes.append(("x:MtaInboundThrottle", target["id"], {"rate": spec["rate"]}))
            plan.append(("x:MtaInboundThrottle", target["id"], {"rate": spec["rate"]}))
        else:
            ok.append(f"x:MtaInboundThrottle:{sorted(spec['key'])}")
    return ok, changes, missing, plan


def main():
    apply = "--apply" in sys.argv
    mpath = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "settings-manifest.json")
    if "--manifest" in sys.argv:
        mpath = sys.argv[sys.argv.index("--manifest") + 1]
    manifest = json.load(open(mpath))

    ok, changes, missing, plan = evaluate(manifest)

    if apply:
        for t, oid, fields in plan:
            patch(t, oid, fields)
        # GPT 全审 M5-64：写入后必须有权威读回——重新全量评估，
        # 仍有差异或强制对象缺失即失败退出，绝不报成功。
        ok2, changes2, missing2, _plan2 = evaluate(manifest)
        print(f"post-apply conforming: {len(ok2)} -> {ok2}")
        if changes2:
            print("post-apply STILL NON-CONFORMING:")
            for c in changes2:
                print("  ", c)
        if missing:
            print(f"mandatory objects MISSING (cannot be created by patch): {missing}")
        if changes2 or missing or missing2:
            print("APPLY INCOMPLETE — not reporting success")
            return 4
        print("APPLY VERIFIED: manifest fully conforming on readback")
        changes = []

    # --- listeners (report only) -------------------------------------------
    try:
        l_ids = query_ids("x:NetworkListener")
        listeners = get("x:NetworkListener", l_ids) if l_ids else []
        lrep = [(l.get("protocol"), l.get("bind")) for l in listeners]
    except Exception as e:
        lrep = f"unavailable: {e}"

    print(f"mode: {'APPLY' if apply else 'DRY-RUN'}")
    print(f"conforming: {len(ok)} -> {ok}")
    if changes:
        print("changes needed:")
        for c in changes:
            print("  ", c)
    else:
        print("changes needed: none")
    print("listeners (report only):", lrep)
    return 0 if not changes else 3

if __name__ == "__main__":
    sys.exit(main())
