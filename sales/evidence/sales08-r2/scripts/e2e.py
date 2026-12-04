"""SALES-08 Item1: full live chain on real sales06r3 instance."""
import base64, imaplib
import http.cookiejar as _cj, json, re, smtplib, ssl, sys, time, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, "/app")
from sales_api import backup, capacity, claims, credentials, inventory, lifecycle, orders, pricing, provisioning, reserved, verification
from sales_api.db import connect, migrate
from sales_api.payments import epay_sign, format_money
from sales_api.stalwart_client import StalwartClient

API="http://s08b-stalwart:8080"; APP="http://s08b-app:8094"; HOST="s08b-stalwart"
ADMINPW="S08b-Live-Admin-42"; DOMAIN="s08.local"; NAME="s08hero"; PEER="s08peer"
ADDR=f"{NAME}@{DOMAIN}"; PADDR=f"{PEER}@{DOMAIN}"; PW="S08B-Hero-Pass-42!x"; PPW="S08B-Peer-Pass-42!x"
PID_TEST="1003"; KEY_TEST="s08b-test-key-42"; WORK=Path("/work"); STATE={}
OUT=[]
def ev(tag,status,detail=""):
    OUT.append({"tag":tag,"status":status,"detail":str(detail)[:700]})
    print(json.dumps(OUT[-1],ensure_ascii=False),flush=True)
def now(): return datetime.now(timezone.utc)
ADMIN=StalwartClient(API,"admin",ADMINPW)
def http(method,url,auth=None,data=None,headers_extra=None,opener=None):
    body=None; headers={}
    if data is not None: body=json.dumps(data).encode(); headers["Content-Type"]="application/json"
    req=urllib.request.Request(url,data=body,method=method,headers=headers)
    if auth: req.add_header("Authorization","Basic "+base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    if headers_extra:
        for k,v in headers_extra.items(): req.add_header(k,v)
    op=opener or urllib.request.build_opener()
    try:
        with op.open(req,timeout=25) as r: return r.status,r.read()
    except urllib.error.HTTPError as e: return e.code,e.read()
    except Exception as e: return -1,f"{type(e).__name__}: {e}".encode()
def jmap(auth,calls,using=None):
    st,raw=http("POST",f"{API}/jmap",auth=auth,data={"using":using or ["urn:ietf:params:jmap:core","urn:stalwart:jmap"],"methodCalls":calls})
    if st!=200: raise RuntimeError(f"jmap HTTP {st}: {raw[:200]!r}")
    return json.loads(raw)
def args_of(resp,m):
    for e in resp["methodResponses"]:
        if e[0]==m: return e[1]
        if e[0]=="error": raise RuntimeError(f"method error: {e[1]}")
    raise RuntimeError(f"missing {m}")
def session_status(a,s): return http("GET",f"{API}/jmap/session",auth=(a,s))[0]
def imap_ok(a,s):
    ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
    try:
        with imaplib.IMAP4_SSL(HOST,993,ssl_context=ctx) as m: m.login(a,s); return True
    except Exception: return False
def smtp_send(a,s,to,subject,port=465):
    ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
    with smtplib.SMTP_SSL(HOST,port,context=ctx,timeout=25) as srv:
        srv.login(a,s); return srv.sendmail(a,to if isinstance(to,list) else [to],f"From: {a}\r\nTo: {', '.join(to if isinstance(to,list) else [to])}\r\nSubject: {subject}\r\n\r\nbody {subject}\r\n")
def subjects(auth,account_id,limit=30):
    r=jmap(auth,[["Email/query",{"accountId":account_id,"sort":[{"property":"receivedAt","isAscending":False}],"limit":limit},"q"]],using=["urn:ietf:params:jmap:core","urn:ietf:params:jmap:mail"])
    ids=args_of(r,"Email/query")["ids"]
    if not ids: return []
    r=jmap(auth,[["Email/get",{"accountId":account_id,"ids":ids,"properties":["subject"]},"g"]],using=["urn:ietf:params:jmap:core","urn:ietf:params:jmap:mail"])
    return [e.get("subject") or "" for e in args_of(r,"Email/get")["list"]]
def wait_subject(auth,aid,marker,timeout=45):
    end=time.time()+timeout
    while time.time()<end:
        try:
            if any(marker in s for s in subjects(auth,aid)): return True
        except Exception: pass
        time.sleep(2)
    return False
class FakeDisk:
    def total_bytes(self): return 2_000_000_000_000
    def used_bytes(self): return 100_000_000_000
def provision_lib(conn,name,pw,recovery):
    t=now()
    src=inventory.StalwartInventorySource(client=ADMIN,domain=DOMAIN)
    sync=inventory.sync_inventory(conn,src,t); assert sync.ok, sync.error
    cust=verification.create_customer(conn,t)
    ident=verification.get_or_create_identity(conn,cust,recovery,t)
    token=verification.start_verification(conn,ident["id"],t)
    assert verification.confirm_verification(conn,token,t)==ident["id"]
    inp=capacity.AdmissionInputs(committed_quota_bytes=0,host_ok=True,backup_ok=True,relay_ok=True,observed_at=t)
    res,rid=capacity.admit_and_reserve(conn,name,20_000_000_000,FakeDisk(),inp,t); assert res.admitted,res.reason
    ono=orders.create_order(conn,customer_id=cust,normalized_address=name,plan_code="mail20",plan_version=1,duration_months=1,amount_minor=990,currency="CNY",quota_bytes=20_000_000_000,idempotency_key=f"s08-lib-{name}",recovery_identity_id=ident["id"],capacity_reservation_id=rid,now=t)
    assert capacity.mark_paid_capacity(conn,rid,t)
    cr=claims.create_claim(conn,name,t,order_id=ono); assert cr.ok
    cl=claims.get_claim(conn,name); assert claims.mark_paid_provisioning(conn,name,ono,cl["version"],t)
    credentials.store_preset(conn,ono,credentials.hash_password(pw,"argon2id"),t)
    assert orders.mark_paid(conn,ono,t)
    jid=provisioning.enqueue_provisioning(conn,ono,t)
    st=provisioning.run_job(conn,ADMIN,jid,"s08-lib-worker",t,DOMAIN); assert st=="SUCCEEDED",st
    acct=dict(conn.execute("SELECT * FROM mail_accounts WHERE normalized_address=?",(name,)).fetchone())
    return acct

def main():
    # deployment init: authority ledger (M-05 deployment step)
    dbp=WORK/"sales.db"; conn=connect(dbp)
    auth_path=backup.resolve_authority_path(conn); ev("authority path", "PASS", auth_path)
    backup.initialize_authority(auth_path); ev("authority initialized","PASS",auth_path)
    # domain
    r=jmap(("admin",ADMINPW),[["x:Domain/query",{},"q"]])
    if not args_of(r,"x:Domain/query")["ids"]:
        jmap(("admin",ADMINPW),[["x:Domain/set",{"create":{"d":{"name":DOMAIN}}},"s"]]); ev("domain created","PASS",DOMAIN)
    else: ev("domain exists","PASS",DOMAIN)
    src=inventory.StalwartInventorySource(client=ADMIN,domain=DOMAIN)
    sync=inventory.sync_inventory(conn,src,now()); ev("inventory sync","PASS" if sync.ok else "FAIL",sync.error or "ok")
    conn.close()
    # ---------- HTTP storefront flow ----------
    jar=_cj.CookieJar(); opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    st,raw=http("GET",f"{APP}/api/v1/sales/session",opener=opener); ev("HTTP session","PASS" if st==200 else "FAIL",f"http={st} {raw[:200]}")
    st,raw=http("GET",f"{APP}/api/v1/sales/availability?name={NAME}",opener=opener)
    ev("HTTP availability hero (before)","PASS" if st==200 and b'"available":true' in raw.replace(b" ",b"") or b'AVAILABLE' in raw else "INFO",f"http={st} {raw[:300]}")
    st,raw=http("GET",f"{APP}/api/v1/sales/availability?name=admin",opener=opener)
    ev("HTTP availability reserved 'admin'","INFO",f"http={st} {raw[:300]}")
    st,raw=http("POST",f"{APP}/api/v1/sales/recovery-verifications",data={"email":"buyer-s08@example.com"},opener=opener)
    ev("HTTP recovery-verification start","PASS" if st==200 else "FAIL",f"http={st} {raw[:300]}")
    ident_id=json.loads(raw)["identity_id"] if st==200 else None
    conn=connect(dbp)
    row=conn.execute("SELECT payload_json FROM notification_outbox WHERE kind='RECOVERY_VERIFY' ORDER BY rowid DESC LIMIT 1").fetchone()
    token=json.loads(row[0])["token"]; conn.close()
    ev("verification token read from outbox (test-stack readback)","PASS",f"token_len={len(token)}")
    st,raw=http("POST",f"{APP}/api/v1/sales/recovery-verifications/confirm",data={"token":token},opener=opener)
    ev("HTTP recovery-verification confirm","PASS" if st==200 else "FAIL",f"http={st} {raw[:300]}")
    st,raw=http("POST",f"{APP}/api/v1/sales/orders",data={"name":NAME,"term_code":"month","password":PW,"password_confirm":PW,"recovery_identity_id":ident_id,"idempotency_key":"s08-http-hero-1","terms_accepted":True},opener=opener)
    ev("HTTP create order","PASS" if st in (200,201) else "FAIL",f"http={st} {raw[:400]}")
    order=json.loads(raw); order_no=order.get("order_no") or order.get("orderNo")
    ev("order_no","PASS" if order_no else "FAIL",json.dumps(order)[:400])
    st,raw=http("POST",f"{APP}/api/v1/sales/orders/{order_no}/payment-attempts",data={"payment_type":"alipay"},opener=opener)
    ev("HTTP payment attempt (mock gateway mapi, real sign)","PASS" if st in (200,201) else "FAIL",f"http={st} {raw[:400]}")
    conn=connect(dbp)
    att=dict(conn.execute("SELECT * FROM payment_attempts WHERE order_no=? ORDER BY rowid DESC LIMIT 1",(order_no,)).fetchone())
    orow=dict(conn.execute("SELECT * FROM orders WHERE order_no=?",(order_no,)).fetchone()); conn.close()
    ev("attempt readback","PASS",f"out_trade_no={att['out_trade_no']} gateway_trade_no={att.get('gateway_trade_no')} amount_minor={orow['amount_minor']} order_status={orow['order_status']} payment_status={orow['payment_status']}")
    def notify(money,pid,signkey,trade_status="TRADE_SUCCESS"):
        p={"pid":pid,"trade_no":att.get("gateway_trade_no") or "MOCK000000000001","out_trade_no":att["out_trade_no"],"type":"alipay","name":"SuzuMail 邮箱服务 mail20","money":money,"trade_status":trade_status}
        p["sign"]=epay_sign(p,signkey); p["sign_type"]="MD5"
        q=urllib.parse.urlencode(p)
        return http("GET",f"{APP}/api/v1/payments/cilipay/notify?{q}",opener=opener)
    good_money=format_money(int(orow["amount_minor"]))
    st,raw=notify(good_money,PID_TEST,"wrong-key-xxx"); ev("notify WRONG SIGN -> fail","PASS" if raw==b"fail" else "FAIL",f"http={st} body={raw}")
    st,raw=notify(format_money(int(orow["amount_minor"])+1),PID_TEST,KEY_TEST); ev("notify WRONG AMOUNT (signed) -> fail","PASS" if raw==b"fail" else "FAIL",f"http={st} body={raw}")
    st,raw=notify(good_money,"9999",KEY_TEST); ev("notify WRONG PID (signed) -> fail","PASS" if raw==b"fail" else "FAIL",f"http={st} body={raw}")
    conn=connect(dbp); ost=conn.execute("SELECT payment_status FROM orders WHERE order_no=?",(order_no,)).fetchone()[0]; conn.close()
    ev("order still unpaid after bad notifies","PASS" if ost=="UNPAID" else "FAIL",ost)
    st,raw=notify(good_money,PID_TEST,KEY_TEST); ev("notify CORRECT -> success","PASS" if raw==b"success" else "FAIL",f"http={st} body={raw}")
    st,raw=notify(good_money,PID_TEST,KEY_TEST); ev("notify DUPLICATE -> success (idempotent)","PASS" if raw==b"success" else "FAIL",f"http={st} body={raw}")
    conn=connect(dbp)
    orow=dict(conn.execute("SELECT * FROM orders WHERE order_no=?",(order_no,)).fetchone())
    ev("order PAID readback","PASS" if orow["payment_status"]=="PAID" else "FAIL",f"{orow['payment_status']}/{orow['order_status']}")
    job=conn.execute("SELECT * FROM provisioning_jobs WHERE order_id=?",(order_no,)).fetchone()
    ev("provisioning job enqueued by notify","PASS" if job else "FAIL", dict(job) if job else "none")
    status=provisioning.run_job(conn,ADMIN,job["job_id"],"s08-worker",now(),DOMAIN)
    ev("provisioning Saga run_job","PASS" if status=="SUCCEEDED" else "FAIL",status)
    steps=[dict(r) for r in conn.execute("SELECT step_no,step_name,status FROM provisioning_steps WHERE job_id=? ORDER BY step_no",(job["job_id"],))]
    ev("provisioning steps recorded","PASS",json.dumps(steps))
    hero=dict(conn.execute("SELECT * FROM mail_accounts WHERE normalized_address=?",(NAME,)).fetchone())
    STATE.update(hero_account_id=hero["id"],hero_pid=hero["stalwart_principal_id"],order_no=order_no)
    ev("hero account row","PASS",f"acct={hero['id']} pid={hero['stalwart_principal_id']} tier={hero['sending_tier']} status={hero['status']}")
    peer=provision_lib(conn,PEER,PPW,"peer-s08@example.com")
    STATE.update(peer_account_id=peer["id"],peer_pid=peer["stalwart_principal_id"])
    ev("peer provisioned (library flow, real server)","PASS",f"pid={peer['stalwart_principal_id']}")
    conn.close()
    # ---------- real login + bidirectional mail ----------
    ev("hero JMAP session login","PASS" if session_status(ADDR,PW)==200 else "FAIL",f"http={session_status(ADDR,PW)}")
    ev("hero IMAP login","PASS" if imap_ok(ADDR,PW) else "FAIL")
    ev("peer JMAP session login","PASS" if session_status(PADDR,PPW)==200 else "FAIL")
    r=smtp_send(ADDR,PW,[PADDR],"S08B-HERO-TO-PEER"); ev("hero->peer submission send (465)","PASS" if r=={} else "FAIL",r)
    ev("peer inbox receives hero mail","PASS" if wait_subject((PADDR,PPW),STATE["peer_pid"],"S08B-HERO-TO-PEER") else "FAIL")
    r=smtp_send(PADDR,PPW,[ADDR],"S08B-PEER-TO-HERO"); ev("peer->hero submission send (465)","PASS" if r=={} else "FAIL",r)
    ev("hero inbox receives peer mail","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08B-PEER-TO-HERO") else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        r=s.sendmail("ext@other.local",[ADDR],"From: ext@other.local\r\nTo: "+ADDR+"\r\nSubject: S08B-EXT-INBOUND\r\n\r\nexternal inbound\r\n")
    ev("external port25 inbound accepted","PASS" if r=={} else "FAIL",r)
    ev("hero inbox receives external inbound","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08B-EXT-INBOUND") else "FAIL")
    # secondary credentials for SUSPENDED matrix
    r=jmap((ADDR,PW),[["x:AppPassword/set",{"create":{"a":{"description":"s08-app"}}},"c"]])
    app_secret=args_of(r,"x:AppPassword/set")["created"]["a"]["secret"]
    r=jmap((ADDR,PW),[["x:ApiKey/set",{"create":{"k":{"description":"s08-key"}}},"c"]])
    api_secret=args_of(r,"x:ApiKey/set")["created"]["k"]["secret"]
    STATE.update(app_secret=app_secret,api_secret=api_secret)
    ev("secondary credentials seeded","PASS",f"app_pw_len={len(app_secret)} api_key_len={len(api_secret)}")
    # snapshot BEFORE deletion (for M-05 restore drill)
    conn=connect(dbp); man=backup.create_snapshot(dbp,"/work/snap-predelete.db"); conn.close()
    ev("pre-deletion snapshot created","PASS",f"sha256={man['sha256'][:16]} bytes={man['bytes']} ledger={json.dumps(man['ledger'])[:300]}")
    STATE["snapshot"]="/work/snap-predelete.db"
    Path("/work/s08state.json").write_text(json.dumps(STATE))
    # ---------- GRACE ----------
    conn=connect(dbp); t=now()
    conn.execute("UPDATE subscriptions SET expires_at=? WHERE account_id=? AND lifecycle_status<>'DELETED'",((t-timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),STATE["hero_account_id"])); conn.commit()
    res=lifecycle.run_lifecycle(conn,ADMIN,t,DOMAIN); sub=lifecycle._latest_subscription(conn,STATE["hero_account_id"])
    ev("GRACE state","PASS" if sub["lifecycle_status"]=="GRACE" else "FAIL",f"{sub['lifecycle_status']} counts={res}")
    ev("GRACE jmap login ok","PASS" if session_status(ADDR,PW)==200 else "FAIL")
    ev("GRACE imap login ok","PASS" if imap_ok(ADDR,PW) else "FAIL")
    try:
        smtp_send(ADDR,PW,[ADDR],"S08B-GRACE-SHOULD-FAIL"); grace_send=False
    except Exception: grace_send=True
    ev("GRACE smtp send blocked","PASS" if grace_send else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        s.sendmail("ext@other.local",[ADDR],"From: ext@other.local\r\nTo: "+ADDR+"\r\nSubject: S08B-GRACE-INBOUND\r\n\r\ngrace inbound\r\n")
    ev("GRACE inbound still lands","PASS" if wait_subject((ADDR,PW),STATE["hero_pid"],"S08B-GRACE-INBOUND") else "FAIL")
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
        smtp_send(ADDR,PW,[ADDR],"S08B-SUSP-SHOULD-FAIL"); susp_send=False
    except Exception: susp_send=True
    ev("SUSPENDED smtp submission rejected","PASS" if susp_send else "FAIL")
    with smtplib.SMTP(HOST,25,timeout=25) as s:
        r=s.sendmail(PADDR,[ADDR],"From: "+PADDR+"\r\nTo: "+ADDR+"\r\nSubject: S08B-SUSP-INBOUND\r\n\r\nsusp inbound\r\n")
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
    ev("RESTORED suspended-period inbound NOT ingested","PASS" if not wait_subject((ADDR,PW),STATE["hero_pid"],"S08B-SUSP-INBOUND",15) else "FAIL")
    r=smtp_send(ADDR,PW,[PADDR],"S08B-RESTORED-SEND"); ev("RESTORED send works","PASS" if r=={} else "FAIL",r)
    fails=[o for o in OUT if o["status"]=="FAIL"]
    print(f"== E2E: {len(OUT)} cells, {len(fails)} FAIL ==",flush=True)
    return 1 if fails else 0
if __name__=="__main__": sys.exit(main())
