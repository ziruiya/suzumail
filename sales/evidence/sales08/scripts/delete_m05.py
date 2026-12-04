"""SALES-08 Item1 tail (deletion) + Item3 first half (remote purge proof)."""
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0,"/app")
from sales_api import lifecycle
from sales_api.db import connect
from e2e import ev, OUT, ADMIN, DOMAIN, ADDR, PW, session_status, imap_ok
STATE=json.loads(Path("/work/s08state.json").read_text())
def now(): return datetime.now(timezone.utc)
def main():
    conn=connect("/work/sales.db"); acct_id=STATE["hero_account_id"]; pid=STATE["hero_pid"]
    t=now()
    conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",((t-timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ"),acct_id)); conn.commit()
    res=lifecycle.run_lifecycle(conn,ADMIN,t,DOMAIN)
    sub=lifecycle._latest_subscription(conn,acct_id)
    ev("DELETION_PENDING state","PASS" if sub["lifecycle_status"]=="DELETION_PENDING" else "FAIL",f"{sub['lifecycle_status']} counts={res}")
    cases=lifecycle.list_deletion_cases(conn)
    case=[c for c in cases if c["account_id"]==acct_id]
    ev("deletion case created","PASS" if case else "FAIL",json.dumps([dict(c) for c in case])[:500])
    case_id=case[0]["id"]
    ok=lifecycle.approve_deletion(conn,case_id,"s08-operator",now())
    ev("deletion approved","PASS" if ok else "FAIL",case_id)
    result=lifecycle.execute_deletion(conn,ADMIN,case_id,now(),executor="s08-operator")
    ev("execute_deletion","PASS" if result.get("ok") else "FAIL",json.dumps(result))
    if not result.get("ok"):
        st=lifecycle.settle_deletion(conn,ADMIN,case_id,now())
        ev("settle_deletion","PASS" if st.get("ok") else "FAIL",json.dumps(st))
    acct=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(acct_id,)).fetchone())
    ev("sales account DELETED","PASS" if acct["status"]=="DELETED" else "FAIL",acct["status"])
    tomb=[dict(r) for r in conn.execute("SELECT * FROM tombstones WHERE former_account_id=?",(acct_id,))]
    ev("tombstone with purge proof","PASS" if tomb and tomb[0]["purged_at"] and tomb[0]["purge_verified_at"] else "FAIL",json.dumps(tomb)[:500])
    from sales_api import backup as bk
    auth=bk.load_authoritative_deletions(bk.resolve_authority_path(conn))
    ev("authority ledger contains hero","PASS" if any(r["account_id"]==acct_id for r in auth) else "FAIL",f"records={len(auth)}")
    conn.close()
    # ---- remote purge proof (Item 3) ----
    remote=ADMIN.get_account(pid)
    ev("REMOTE admin get_account(deleted pid) -> None","PASS" if remote is None else "FAIL",str(remote)[:200])
    ev("REMOTE jmap login rejected","PASS" if session_status(ADDR,PW) in (401,403) else "FAIL",f"http={session_status(ADDR,PW)}")
    ev("REMOTE imap login rejected","PASS" if not imap_ok(ADDR,PW) else "FAIL")
    listed=ADMIN.list_accounts()
    ev("REMOTE account list excludes hero","PASS" if all(a.get("id")!=pid for a in listed) else "FAIL",f"total_accounts={len(listed)}")
    peer_remote=ADMIN.get_account(STATE["peer_pid"])
    ev("survivor peer still present remotely","PASS" if peer_remote else "FAIL")
    fails=[o for o in OUT if o["status"]=="FAIL"]
    print(f"== DELETE/M05-remote: {len(OUT)} cells, {len(fails)} FAIL ==",flush=True)
    return 1 if fails else 0
if __name__=="__main__": sys.exit(main())
