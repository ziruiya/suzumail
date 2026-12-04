"""SALES-08 regression line: in-process integration evidence (s08b).

Covers: projection staleness gate, kill -9 worker lease recovery,
sales-DB backup/restore consistency, capacity disk-threshold refusal,
internal (non-commercial) account lifecycle immunity.
Writes JSON result to argv[1].
"""
import json, os, signal, sqlite3, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKEND = "/work"
sys.path.insert(0, BACKEND)
sys.path.insert(0, BACKEND + "/tests")

from sales_api import (availability, backup, capacity, claims, inventory,
                       lifecycle, pricing, provisioning, reserved)
from sales_api.db import connect, migrate
from conftest import NOW, fresh_empty_sync
from jmap_emulator import JmapEmulator, make_client
from test_provisioning import make_paid_order, FakeDisk, make_inputs

RESULTS = {}

def record(name, ok, **kw):
    RESULTS[name] = {"ok": bool(ok), **kw}
    print(("PASS " if ok else "FAIL ") + name, kw, flush=True)

def fresh_db(path):
    conn = connect(path)
    migrate(conn)
    pricing.seed_pricing(conn)
    reserved.seed_reserved(conn, NOW)
    capacity.seed_plan(conn)
    capacity.seed_capacity_config(conn)
    capacity.set_config(conn, "sales_enabled", "true")
    return conn

tmp = Path("/tmp/s08b-inproc"); tmp.mkdir(exist_ok=True)

# ---------- T1: projection staleness gate (120s) ----------
conn = fresh_db(tmp / "t1.db")
fresh_empty_sync(conn, NOW)
fresh_state = availability.check_availability(conn, "freshname08", NOW)
conn.execute(
    "UPDATE inventory_sync_state SET last_successful_sync_at=? WHERE id=1",
    ((NOW - timedelta(seconds=300)).isoformat(),))
conn.commit()
stale_state = availability.check_availability(conn, "freshname08", NOW)
claim_res = claims.create_claim(conn, "freshname08", NOW, phase="PRE_CHECKOUT", checkout_session_id="s08b-sess")
record("projection_staleness_gate",
       fresh_state == availability.AVAILABLE and stale_state == availability.UNKNOWN_STALE,
       fresh_state=fresh_state, stale_state=stale_state,
       claim_under_stale_ok=claim_res.ok, claim_under_stale_reason=claim_res.reason)
conn.close()

# ---------- T2: kill -9 worker lease recovery ----------
db2 = tmp / "t2.db"
conn = fresh_db(db2)
fx = make_paid_order(conn, address="kill9buyer")
conn.close()
child_code = (
    "import sys; sys.path.insert(0,'/work'); sys.path.insert(0,'/work/tests');"
    "from sales_api.db import connect; from sales_api import provisioning;"
    "from conftest import NOW;"
    f"c=connect('{db2}');"
    f"ep=provisioning._claim_job(c, '{fx['job_id']}', 's08b-dead-worker', NOW);"
    "print('CLAIMED', ep, flush=True);"
    "import time; time.sleep(600)"
)
proc = subprocess.Popen([sys.executable, "-c", child_code],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
line = proc.stdout.readline()
print("child:", line.strip(), flush=True)
assert "CLAIMED" in line, line
proc.send_signal(signal.SIGKILL)
proc.wait()
conn = connect(db2)
job = provisioning.get_job(conn, fx["job_id"])
mid = {"status": job["job_status"], "lease_owner": job["lease_owner"]}
emu = JmapEmulator(); client = make_client(emu)
later = NOW + timedelta(seconds=provisioning.LEASE_SECONDS + 60)
results = provisioning.run_due_jobs(conn, client, "s08b-recovery", later, domain="p0.local")
job2 = provisioning.get_job(conn, fx["job_id"])
n_accounts = conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"]
n_subs = conn.execute("SELECT COUNT(*) c FROM subscriptions").fetchone()["c"]
n_ent = conn.execute("SELECT COUNT(*) c FROM entitlement_ledger").fetchone()["c"]
# rerun must not duplicate
results2 = provisioning.run_due_jobs(conn, client, "s08b-recovery", later, domain="p0.local")
n_accounts2 = conn.execute("SELECT COUNT(*) c FROM mail_accounts").fetchone()["c"]
record("kill9_lease_recovery",
       job["job_status"] == "RUNNING" and job2["job_status"] == "SUCCEEDED"
       and len(emu.accounts) == 1 and n_accounts == 1 and n_subs == 1
       and n_ent == 1 and n_accounts2 == 1,
       after_kill=mid, recovered_status=job2["job_status"],
       emu_accounts=len(emu.accounts), mail_accounts=n_accounts,
       subscriptions=n_subs, entitlement_rows=n_ent,
       rerun_results=str(results2))
conn.close()

# ---------- T3: sales DB backup / restore consistency ----------
db3 = tmp / "t3.db"
conn = fresh_db(db3)
fx3 = make_paid_order(conn, address="backupbuyer")
conn.close()
snap = tmp / "t3-snap.db"
manifest = backup.create_snapshot(str(db3), snap)
ok_verify_file = backup.verify_snapshot_file(snap)
backup.initialize_authority(tmp / "deletion-authority.db")
restored = backup.connect(str(snap))
try:
    res = backup.verify_restore(restored, manifest["ledger"])
    counts = {}
    for t in ("orders", "payment_events", "subscriptions", "recovery_identities", "mail_accounts"):
        try:
            counts[t] = restored.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        except Exception as e:
            counts[t] = f"ERR {e}"
finally:
    restored.close()
record("backup_restore_consistency", bool(ok_verify_file) and bool(res["ok"]) and res["resurrections"] == [],
       verify_snapshot_file=ok_verify_file, verify_restore_ok=res["ok"],
       resurrections=res["resurrections"], restored_counts=counts,
       ledger_orders=manifest["ledger"].get("orders"))

# ---------- T4: capacity disk threshold refusal ----------
conn = fresh_db(tmp / "t4.db")
fresh_empty_sync(conn, NOW)
class FullDisk:
    def total_bytes(self): return 100_000_000_000
    def used_bytes(self): return 99_999_999_999
r_full = capacity.admit_and_reserve(conn, "diskfull08", 20_000_000_000, FullDisk(), make_inputs(NOW), NOW)
r_ok = capacity.admit_and_reserve(conn, "diskok08", 20_000_000_000, FakeDisk(), make_inputs(NOW), NOW)
record("capacity_disk_threshold", (not r_full[0].admitted) and r_ok[0].admitted,
       full_disk_admitted=r_full[0].admitted, full_disk_reason=r_full[0].reason,
       ok_disk_admitted=r_ok[0].admitted)
conn.close()

# ---------- T5: internal account lifecycle immunity ----------
conn = fresh_db(tmp / "t5.db")
fresh_empty_sync(conn, NOW)
old = NOW - timedelta(days=400)
from sales_api.db import utc_iso
from sales_api import orders as orders_mod, verification, sending_tier
emu5 = JmapEmulator()
pid5 = emu5.add_account("admin", "b")
cust5 = verification.create_customer(conn, NOW)
ident5 = verification.get_or_create_identity(conn, cust5, "admin@example.com", NOW)
order5 = orders_mod.create_order(
    conn, customer_id=cust5, normalized_address="admin", plan_code="mail20",
    plan_version=1, duration_months=1, amount_minor=990, currency="CNY",
    quota_bytes=1000, idempotency_key="s08b-internal",
    recovery_identity_id=ident5["id"], now=NOW)
conn.execute(
    "INSERT INTO mail_accounts (id, normalized_address, stalwart_principal_id,"
    " customer_id, order_id, recovery_identity_id, quota_bytes, ownership_epoch,"
    " sending_tier, status, created_at, updated_at, tier_entered_at, account_kind)"
    " VALUES ('acct-internal','admin',?, ?, ?, ?, 1000, 1, 'L1', 'ACTIVE', ?, ?, ?, 'INTERNAL')",
    (pid5, cust5, order5, ident5["id"], utc_iso(old), utc_iso(old), utc_iso(old)))
conn.commit()
tier_outcome = sending_tier.evaluate_account(conn, "acct-internal", NOW)
counts = lifecycle.run_lifecycle(conn, make_client(emu5), NOW, domain="p0.local")
row = conn.execute("SELECT status, sending_tier FROM mail_accounts WHERE id='acct-internal'").fetchone()
record("internal_account_immune", row["status"] == "ACTIVE" and row["sending_tier"] == "L1",
       status_after=row["status"], tier_after=row["sending_tier"],
       tier_evaluate=tier_outcome,
       lifecycle_counts={k: v for k, v in counts.items() if k != "tier"})
conn.close()

Path(sys.argv[1]).write_text(json.dumps(RESULTS, ensure_ascii=False, indent=1, default=str))
print("WROTE", sys.argv[1], flush=True)
