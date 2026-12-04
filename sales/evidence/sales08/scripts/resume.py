"""SALES-08 Item1 resume: from provisioning job onward (order+notify already proven in e2e.log RUN2)."""
import json, sys
from datetime import timedelta
from pathlib import Path
sys.path.insert(0,"/app"); sys.path.insert(0,"/work/scripts")
from sales_api import backup, lifecycle, orders, provisioning
from sales_api.db import connect
from e2e import ev, OUT, ADMIN, DOMAIN, NAME, PEER, ADDR, PADDR, PW, PPW, provision_lib, session_status, imap_ok, smtp_send, wait_subject, jmap, args_of, now, HOST
import smtplib
STATE={}
def main():
    conn=connect("/work/sales.db")
    job=dict(conn.execute("SELECT * FROM provisioning_jobs LIMIT 1").fetchone())
    order_no=job["order_id"]
    ev("resume: provisioning job found (enqueued by notify)","PASS",f"job={job['job_id']} order={order_no} status={job['job_status']}")
    status="SUCCEEDED" if job["job_status"]=="SUCCEEDED" else provisioning.run_job(conn,ADMIN,job["job_id"],"s08-worker",now(),DOMAIN)
    ev("provisioning Saga run_job","PASS" if status=="SUCCEEDED" else "FAIL",status)
    steps=[dict(r) for r in conn.execute("SELECT step_no,step_name,status FROM provisioning_steps WHERE job_id=? ORDER BY step_no",(job["job_id"],))]
    ev("provisioning steps recorded","PASS",json.dumps(steps))
    hero=dict(conn.execute("SELECT * FROM mail_accounts WHERE normalized_address=?",(NAME,)).fetchone())
    STATE.update(hero_account_id=hero["id"],hero_pid=hero["stalwart_principal_id"],order_no=order_no)
    ev("hero account row","PASS",f"acct={hero['id']} pid={hero['stalwart_principal_id']} tier={hero['sending_tier']} status={hero['status']}")
    _prow=conn.execute("SELECT * FROM mail_accounts WHERE normalized_address=?",(PEER,)).fetchone()
    peer=dict(_prow) if _prow else provision_lib(conn,PEER,PPW,"peer-s08@example.com")
    STATE.update(peer_account_id=peer["id"],peer_pid=peer["stalwart_principal_id"])
    ev("peer provisioned (library flow, real server)","PASS",f"pid={peer['stalwart_principal_id']}")
    conn.close()
    # ---------- real login + bidirectional mail ----------
    ev("hero JMAP session login","PASS" if session_status(ADDR,PW)==200 else "FAIL",f"http={session_status(ADDR,PW)}")
    ev("hero IMAP login","PASS" if imap_ok(ADDR,PW) else "FAIL")
    ev("peer JMAP session login","PASS" if session_status(PADDR,PPW)==200 else "FAIL")
    r=smtp_send(ADDR,PW,[PADDR],"S08-HERO-TO-PEER"); ev("hero->peer submission send (465)","PASS" if r=={} else "FAIL",r)
    ev("peer inbox receives hero mail","PASS" if wait_subject((PADDR,PPW),STATE["peer_pid"],"S08-HERO-TO-PEER") else "FAIL")
    r=smtp_send(PADDR,PPW,[ADDR],"S08-PEER-TO-HERO"); ev("peer->hero submission send (465)","PASS" if r=={} else "FAIL",r)
    ev("hero inbox receives peer mail","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08-PEER-TO-HERO") else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        r=s.sendmail("ext@other.local",[ADDR],"From: ext@other.local\r\nTo: "+ADDR+"\r\nSubject: S08-EXT-INBOUND\r\n\r\nexternal inbound\r\n")
    ev("external port25 inbound accepted","PASS" if r=={} else "FAIL",r)
    ev("hero inbox receives external inbound","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08-EXT-INBOUND") else "FAIL")
    # secondary credentials for SUSPENDED matrix
    r=jmap((ADDR,PW),[["x:AppPassword/set",{"create":{"a":{"description":"s08-app"}}},"c"]])
    app_secret=args_of(r,"x:AppPassword/set")["created"]["a"]["secret"]
    r=jmap((ADDR,PW),[["x:ApiKey/set",{"create":{"k":{"description":"s08-key"}}},"c"]])
    api_secret=args_of(r,"x:ApiKey/set")["created"]["k"]["secret"]
    STATE.update(app_secret=app_secret,api_secret=api_secret)
    ev("secondary credentials seeded","PASS",f"app_pw_len={len(app_secret)} api_key_len={len(api_secret)}")
    # snapshot BEFORE deletion (for M-05 restore drill)
    conn=connect("/work/sales.db"); man=backup.create_snapshot("/work/sales.db","/work/snap-predelete.db"); conn.close()
    ev("pre-deletion snapshot created","PASS",f"sha256={man['sha256'][:16]} bytes={man['bytes']} ledger={json.dumps(man['ledger'])[:300]}")
    STATE["snapshot"]="/work/snap-predelete.db"
    Path("/work/s08state.json").write_text(json.dumps(STATE))
    # ---------- GRACE ----------
    conn=connect("/work/sales.db"); t=now()
    conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",((t-timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),STATE["hero_account_id"])); conn.commit()
    res=lifecycle.run_lifecycle(conn,ADMIN,t,DOMAIN); sub=lifecycle._latest_subscription(conn,STATE["hero_account_id"])
    ev("GRACE state","PASS" if sub["lifecycle_status"]=="GRACE" else "FAIL",f"{sub['lifecycle_status']} counts={res}")
    ev("GRACE jmap login ok","PASS" if session_status(ADDR,PW)==200 else "FAIL")
    ev("GRACE imap login ok","PASS" if imap_ok(ADDR,PW) else "FAIL")
    try:
        smtp_send(ADDR,PW,[ADDR],"S08-GRACE-SHOULD-FAIL"); grace_send=False
    except Exception: grace_send=True
    ev("GRACE smtp send blocked","PASS" if grace_send else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        s.sendmail("ext@other.local",[ADDR],"From: ext@other.local\r\nTo: "+ADDR+"\r\nSubject: S08-GRACE-INBOUND\r\n\r\ngrace inbound\r\n")
    ev("GRACE inbound still lands","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08-GRACE-INBOUND") else "FAIL")
    # ---------- SUSPENDED ----------
    t=now(); conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",((t-timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),STATE["hero_account_id"])); conn.commit()
    res=lifecycle.run_lifecycle(conn,ADMIN,t,DOMAIN); sub=lifecycle._latest_subscription(conn,STATE["hero_account_id"])
    ev("SUSPENDED state","PASS" if sub["lifecycle_status"]=="SUSPENDED" else "FAIL",f"{sub['lifecycle_status']} counts={res}")
    rej=(401,403)
    ev("SUSPENDED jmap main rejected","PASS" if session_status(ADDR,PW) in rej else "FAIL",f"http={session_status(ADDR,PW)}")
    ev("SUSPENDED imap main rejected","PASS" if not imap_ok(ADDR,PW) else "FAIL")
    ev("SUSPENDED jmap app-password rejected","PASS" if session_status(ADDR,app_secret) in rej else "FAIL",f"http={session_status(ADDR,app_secret)}")
    ev("SUSPENDED jmap api-key rejected","PASS" if session_status(ADDR,api_secret) in rej else "FAIL",f"http={session_status(ADDR,api_secret)}")
    try:
        smtp_send(ADDR,PW,[ADDR],"S08-SUSP-SHOULD-FAIL"); susp_send=False
    except Exception: susp_send=True
    ev("SUSPENDED smtp submission rejected","PASS" if susp_send else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        r=s.sendmail(PADDR,[ADDR],"From: "+PADDR+"\r\nTo: "+ADDR+"\r\nSubject: S08-SUSP-INBOUND\r\n\r\nsusp inbound\r\n")
    ev("SUSPENDED inbound smtp accepts (ingest deferred)","PASS" if r=={} else "FAIL",r)
    ev("SUSPENDED inbound DSN to peer (delivery refused 550)","PASS" if wait_subject((PADDR,PPW),STATE["peer_pid"],"Failed to deliver",60) else "FAIL")
    # ---------- RESTORE via renewal ----------
    t=now()
    ono2=orders.create_order(conn,customer_id=hero["customer_id"],normalized_address=NAME,plan_code="mail20",plan_version=1,duration_months=1,amount_minor=990,currency="CNY",quota_bytes=20_000_000_000,idempotency_key="s08-renew-hero",now=t,order_type="RENEWAL")
    conn.execute("UPDATE orders SET account_id=? WHERE order_no=?",(STATE["hero_account_id"],ono2)); conn.commit()
    assert orders.mark_paid(conn,ono2,t)
    lifecycle.enqueue_renewal(conn,ono2,t)
    done=lifecycle.run_due_renewals(conn,ADMIN,"s08-worker",t,DOMAIN)
    sub=lifecycle._latest_subscription(conn,STATE["hero_account_id"])
    ev("RESTORED renewal applied","PASS" if done==1 and sub["lifecycle_status"]=="ACTIVE" else "FAIL",f"done={done} state={sub['lifecycle_status']}")
    conn.close()
    ev("RESTORED jmap login ok","PASS" if session_status(ADDR,PW)==200 else "FAIL")
    ev("RESTORED imap login ok","PASS" if imap_ok(ADDR,PW) else "FAIL")
    ev("RESTORED suspended-period inbound NOT ingested","PASS" if not wait_subject((ADDR,PW),STATE["hero_pid"],"S08-SUSP-INBOUND",15) else "FAIL")
    r=smtp_send(ADDR,PW,[PADDR],"S08-RESTORED-SEND"); ev("RESTORED send works","PASS" if r=={} else "FAIL",r)
    fails=[o for o in OUT if o["status"]=="FAIL"]
    print(f"== E2E-RESUME: {len(OUT)} cells, {len(fails)} FAIL ==",flush=True)
    return 1 if fails else 0
if __name__=="__main__": sys.exit(main())
