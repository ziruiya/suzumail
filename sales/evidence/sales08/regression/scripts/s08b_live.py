"""SALES-08 regression line: live HTTP evidence against test_stack (s08b).

Scenarios: payment failure chain, concurrent duplicate notify x20,
forged notify (bad sign / wrong amount / wrong pid / zero amount),
featured preclaim concurrency x20, pressure test (availability + orders).
Writes JSON result to argv[1]; raw HTTP traces printed to stdout.
"""
import json, sqlite3, statistics, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:18094"
DB = "/evidence/sales08/regression/live-stack/sales.db"
MAILBOX = Path("/evidence/sales08/regression/live-stack/mailbox.jsonl")
PID, KEY = "2001", "test-key-sales04"
sys.path.insert(0, "/work")
from sales_api.payments import epay_sign, format_money  # noqa: E402

RESULTS = {}
CURRENT_MAILBOX = MAILBOX

def record(name, ok, **kw):
    RESULTS[name] = {"ok": bool(ok), **kw}
    print(("PASS " if ok else "FAIL ") + name, kw, flush=True)

def db(sql, args=()):
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()

def mailbox_token(email):
    for _ in range(30):
        if CURRENT_MAILBOX.exists():
            for line in CURRENT_MAILBOX.read_text().splitlines():
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("to") == email and rec.get("payload", {}).get("token"):
                    return rec["payload"]["token"]
        time.sleep(0.5)
    raise RuntimeError(f"no token for {email}")

def purchase(client, name, email, idem):
    r = client.post("/api/v1/sales/recovery-verifications", json={"email": email})
    assert r.status_code == 200, r.text
    identity_id = r.json()["identity_id"]
    token = mailbox_token(email)
    r = client.post("/api/v1/sales/recovery-verifications/confirm", json={"token": token})
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/sales/orders", json={
        "name": name, "term_code": "month", "password": "Str0ng!Passw0rd",
        "password_confirm": "Str0ng!Passw0rd",
        "recovery_identity_id": identity_id, "idempotency_key": idem,
        "terms_accepted": True})
    assert r.status_code == 200, r.text
    return r.json()

def make_attempt(client, order_no):
    r = client.post(f"/api/v1/sales/orders/{order_no}/payment-attempts",
                    json={"payment_type": "alipay"})
    assert r.status_code == 200, r.text
    return r.json()

def notify_params(order_no, trade_no, money_minor, pid=PID, sign_key=KEY, money_override=None):
    p = {"pid": pid, "trade_no": trade_no, "out_trade_no": order_no,
         "type": "alipay", "name": "mail", "money": money_override or format_money(money_minor),
         "trade_status": "TRADE_SUCCESS"}
    p["sign"] = epay_sign(p, sign_key)
    p["sign_type"] = "MD5"
    return p

def order_row(order_no):
    rows = db("SELECT * FROM orders WHERE order_no=?", (order_no,))
    return rows[0] if rows else None

def counts_for(order_no):
    return {
        "applied_events": db("SELECT COUNT(*) c FROM payment_events WHERE order_no=? AND disposition='APPLIED'", (order_no,))[0]["c"] if _has("payment_events", "disposition") else None,
        "jobs": len(db("SELECT * FROM provisioning_jobs WHERE order_id=?", (order_no,))),
        "accounts": len(db("SELECT * FROM mail_accounts WHERE order_id=?", (order_no,))),
    }

def _has(table, col):
    c = sqlite3.connect(DB)
    try:
        return col in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    finally:
        c.close()

# ---------------- A: payment failure chain ----------------
cl = httpx.Client(base_url=BASE, follow_redirects=False, timeout=30)
o = purchase(cl, "s08bfail", "fail08@example.com", "idem-fail08")
order_no = o.get("order_no") or o.get("order", {}).get("order_no")
att = make_attempt(cl, order_no)
target = att["pay_target"]
r = cl.post(target + "/fail", follow_redirects=False)
time.sleep(2)
row = order_row(order_no)
cnt = counts_for(order_no)
record("payfail_cashier_fail", row["order_status"] != "PAID" and cnt["jobs"] == 0 and cnt["accounts"] == 0,
       order_status=row["order_status"], fulfillment=row["fulfillment_status"], **cnt)

# ---------------- B: concurrent duplicate notify x20 ----------------
cl2 = httpx.Client(base_url=BASE, follow_redirects=False, timeout=30)
o2 = purchase(cl2, "s08bdup", "dup08@example.com", "idem-dup08")
order2 = o2.get("order_no") or o2.get("order", {}).get("order_no")
att2 = make_attempt(cl2, order2)
row2 = order_row(order2)
params = notify_params(att2.get("out_trade_no") or order2, "T-S08B-DUP-1", row2["amount_minor"])
# notify handler keys on out_trade_no = attempt out_trade_no; resolve from DB
att_rows = db("SELECT * FROM payment_attempts WHERE order_no=?", (order2,))
params["out_trade_no"] = att_rows[0]["out_trade_no"]
# trade_no must equal the mapi-registered gateway trade number (contract)
params["trade_no"] = att_rows[0]["gateway_trade_no"]
params["sign"] = epay_sign({k: v for k, v in params.items() if k not in ("sign", "sign_type")}, KEY)

def fire_notify(_):
    with httpx.Client(base_url=BASE, timeout=30) as c:
        r = c.get("/api/v1/payments/cilipay/notify", params=params)
        return (r.status_code, r.text)

# debug: single fire first, dump server-side disposition
single = fire_notify(0)
ev = db("SELECT disposition, rejection_reason, amount_minor, pid, out_trade_no FROM payment_events WHERE out_trade_no=? ORDER BY created_at DESC LIMIT 3", (params["out_trade_no"],))
print("DEBUG single notify:", single, "events:", ev, "attempt:", att_rows, "params:", params, flush=True)
with ThreadPoolExecutor(max_workers=20) as ex:
    res = list(ex.map(fire_notify, range(20)))
ok_res = sum(1 for s, t in res if s == 200 and t == "success") + (1 if single[1] == "success" else 0)
total_fired = 21
time.sleep(4)  # let stack worker provision
cnt2 = counts_for(order2)
row2b = order_row(order2)
record("duplicate_notify_concurrent_20", ok_res == total_fired and cnt2["jobs"] == 1 and cnt2["accounts"] == 1,
       success_responses=ok_res, total_fired=total_fired, single_debug=single, responses_sample=res[:3], order_status=row2b["order_status"], **cnt2)

# ---------------- C: forged notify ----------------
cl3 = httpx.Client(base_url=BASE, follow_redirects=False, timeout=30)
o3 = purchase(cl3, "s08bforge", "forge08@example.com", "idem-forge08")
order3 = o3.get("order_no") or o3.get("order", {}).get("order_no")
att3 = make_attempt(cl3, order3)
row3 = order_row(order3)
att3_rows = db("SELECT * FROM payment_attempts WHERE order_no=?", (order3,))
otn3 = att3_rows[0]["out_trade_no"]
gt3 = att3_rows[0]["gateway_trade_no"]
cases = {}
p = notify_params(otn3, gt3, row3["amount_minor"]); p["sign"] = "f" * 32; cases["bad_sign"] = p
cases["wrong_amount"] = notify_params(otn3, gt3, row3["amount_minor"], money_override=format_money(row3["amount_minor"] + 100))
cases["wrong_pid"] = notify_params(otn3, gt3, row3["amount_minor"], pid="9999")
cases["zero_amount"] = notify_params(otn3, gt3, row3["amount_minor"], money_override="0.00")
outs = {}
for name, pp in cases.items():
    r = cl3.get("/api/v1/payments/cilipay/notify", params=pp)
    outs[name] = (r.status_code, r.text)
time.sleep(1)
cnt3 = counts_for(order3)
row3b = order_row(order3)
record("forged_notify_rejected", all(t == "fail" for _, t in outs.values()) and cnt3["jobs"] == 0 and cnt3["accounts"] == 0 and row3b["order_status"] != "PAID",
       responses=outs, order_status=row3b["order_status"], **cnt3)

# ---------------- E: featured preclaim concurrency x20 on 888 ----------------
def preclaim(_):
    with httpx.Client(base_url=BASE, follow_redirects=False, timeout=30) as c:
        r = c.post("/api/v1/sales/preclaims", json={"name": "888"})
        return r.status_code

with ThreadPoolExecutor(max_workers=20) as ex:
    codes = list(ex.map(preclaim, range(20)))
wins = sum(1 for c in codes if c == 200)
claims888 = db("SELECT COUNT(*) c FROM address_claims WHERE normalized_address='888' AND claim_status='ACTIVE'")
record("featured_preclaim_concurrency_20", wins == 1 and claims888[0]["c"] == 1,
       status_codes=codes, winners=wins, active_claims=claims888[0]["c"])

# ---------------- Pressure ----------------
from sales_api.risk import LIMIT_DEFAULTS  # noqa: E402
c = sqlite3.connect(DB)
for k in LIMIT_DEFAULTS:
    c.execute("INSERT OR REPLACE INTO capacity_config (key, value) VALUES (?, '1000000')", (k,))
c.commit(); c.close()

def pct95(xs):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(len(xs) * 0.95))]

def load_availability(n=300, conc=30):
    lats, errs = [], 0
    def one(i):
        t0 = time.perf_counter()
        with httpx.Client(base_url=BASE, timeout=30) as cc:
            r = cc.get("/api/v1/sales/availability", params={"name": f"press{i % 40}"})
        return (time.perf_counter() - t0, r.status_code)
    with ThreadPoolExecutor(max_workers=conc) as ex:
        for dt, sc in ex.map(one, range(n)):
            lats.append(dt)
            if sc != 200: errs += 1
    dur = max(lats) if lats else 0
    wall = None
    return {"requests": n, "concurrency": conc, "errors": errs,
            "p95_s": round(pct95(lats), 4), "mean_s": round(statistics.mean(lats), 4)}

t0 = time.perf_counter()
avail = load_availability()
wall = time.perf_counter() - t0
avail["wall_s"] = round(wall, 2); avail["throughput_rps"] = round(avail["requests"] / wall, 1)

# order creation pressure on a FRESH stack (committed-quota admission on
# stack1 is already near its 200GB fake-disk ceiling after earlier scenarios)
import subprocess as _sp
BASE2 = "http://127.0.0.1:18095"
DB2 = "/evidence/sales08/regression/live-stack2/sales.db"
CURRENT_MAILBOX = Path("/evidence/sales08/regression/live-stack2/mailbox.jsonl")
log2 = open("/tmp/test_stack2.log", "w")
proc2 = _sp.Popen([sys.executable, "/sales/tools/test_stack.py", "--work-dir",
                   "/evidence/sales08/regression/live-stack2", "--port", "18095",
                   "--frontend-dir", "/nonexistent"], stdout=log2, stderr=_sp.STDOUT)
for _ in range(60):
    if CURRENT_MAILBOX.parent.exists() and Path("/tmp/test_stack2.log").read_text(errors="ignore").find("READY") >= 0:
        break
    time.sleep(1)
c = sqlite3.connect(DB2)
for k in LIMIT_DEFAULTS:
    c.execute("INSERT OR REPLACE INTO capacity_config (key, value) VALUES (?, '1000000')", (k,))
c.commit(); c.close()

def create_order(i):
    t0 = time.perf_counter()
    try:
        with httpx.Client(base_url=BASE2, follow_redirects=False, timeout=60) as cc:
            purchase(cc, f"s08bpress{i}", f"press{i}@example.com", f"idem-press{i}")
        return (time.perf_counter() - t0, True)
    except Exception as e:
        return (time.perf_counter() - t0, f"{type(e).__name__}: {e}")

with ThreadPoolExecutor(max_workers=6) as ex:
    ores = list(ex.map(create_order, range(6)))
ok_orders = sum(1 for _, ok in ores if ok is True)
proc2.terminate()
record("pressure", avail["errors"] == 0 and ok_orders == 6,
       availability=avail, orders={"attempted": 6, "concurrency": 6, "succeeded": ok_orders,
       "p95_s": round(pct95([d for d, _ in ores]), 2),
       "failures": [str(o) for _, o in ores if o is not True][:4]},
       note="stack1 order pressure hit CAPACITY admission at ~9 committed orders x20GB vs 200GB fake disk (gate working); clean order pressure measured on fresh stack2")

Path(sys.argv[1]).write_text(json.dumps(RESULTS, ensure_ascii=False, indent=1, default=str))
print("WROTE", sys.argv[1], flush=True)
