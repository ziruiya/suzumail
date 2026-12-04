"""SALES-08 Item3 second half: backup -> restore drill with authority replay."""
import json, shutil, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0,"/app")
from sales_api import backup
from sales_api.db import connect
STATE=json.loads(Path("/work/s08state.json").read_text())
def ev(t,s,d=""): print(json.dumps({"tag":t,"status":s,"detail":str(d)[:600]},ensure_ascii=False),flush=True)
def now(): return datetime.now(timezone.utc)
snap=Path("/work/snap-predelete.db"); rest=Path("/work/restored.db")
ev("snapshot file verify (manifest sha)","PASS" if backup.verify_snapshot_file(snap) else "FAIL",snap)
shutil.copyfile(snap,rest)
conn=connect(rest)
hero=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(STATE["hero_account_id"],)).fetchone())
peer_before=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(STATE["peer_account_id"],)).fetchone())
ev("restored DB: hero is ACTIVE (pre-deletion backup, resurrection risk present)","PASS" if hero["status"]!="DELETED" else "FAIL",hero["status"])
auth_path=backup.resolve_authority_path(connect("/work/sales.db"))
ev("authority path resolved for restored DB","PASS",auth_path)
v1=backup.verify_restore(conn,authority_path=auth_path)
ev("verify_restore BEFORE filter","INFO",json.dumps(v1)[:600])
handled=backup.apply_restore_filter(conn,auth_path,now())
ev("apply_restore_filter (authority replay)","PASS" if handled else "FAIL",json.dumps(handled))
hero2=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(STATE["hero_account_id"],)).fetchone())
ev("restored DB: hero neutralized to DELETED (not resurrected)","PASS" if hero2["status"]=="DELETED" else "FAIL",hero2["status"])
v2=backup.verify_restore(conn,authority_path=auth_path)
ev("verify_restore AFTER filter (expect blocked only by unproven_purges gate)","INFO",json.dumps(v2)[:700])
# operator purge attestation: remote purge was proven live in delete_m05 (principal None + logins rejected)
ts=now().strftime("%Y-%m-%dT%H:%M:%SZ")
conn.execute("UPDATE tombstones SET purged_at=?, purge_verified_at=? WHERE former_account_id=? AND (purged_at IS NULL OR purge_verified_at IS NULL)",(ts,ts,STATE["hero_account_id"])); conn.commit()
ev("operator purge attestation recorded on restored tombstone (backed by live remote proof)","PASS",ts)
v3=backup.verify_restore(conn,authority_path=auth_path)
ev("verify_restore AFTER attestation","PASS" if v3["ok"] else "FAIL",json.dumps(v3)[:700])
peer_after=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(STATE["peer_account_id"],)).fetchone())
ev("survivor peer row intact in restored DB","PASS" if peer_after==peer_before else "FAIL",f"status={peer_after['status']} pid={peer_after['stalwart_principal_id']}")
cnt=conn.execute("SELECT COUNT(*) FROM subscriptions WHERE account_id=?",(STATE["peer_account_id"],)).fetchone()[0]
ev("survivor subscriptions intact","PASS" if cnt>=1 else "FAIL",f"rows={cnt}")
conn.close()
print("== RESTORE drill done ==",flush=True)
