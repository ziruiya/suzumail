"""SALES-08 Item2 / D3 hard gate: does sales sending_tier drive real Stalwart limits?"""
import hashlib, json, smtplib, ssl, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0,"/app"); sys.path.insert(0,"/work/scripts")
from sales_api import sending_tier
from sales_api.db import connect
from sales_api.stalwart_client import StalwartClient
from e2e import provision_lib, ev, OUT, ADMIN, DOMAIN, HOST
API="http://s08a-stalwart:8080"
STATE=json.loads(Path("/work/s08state.json").read_text())
PEER="s08peer"; PADDR=f"{PEER}@{DOMAIN}"; PPW="S08-Peer-Pass-42!x"; HERO="s08hero"; HADDR=f"{HERO}@{DOMAIN}"
EVD=Path("/evidence/live/02-tier"); EVD.mkdir(parents=True,exist_ok=True)
def now(): return datetime.now(timezone.utc)
def send_multi(recipients,subject):
    ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
    try:
        with smtplib.SMTP_SSL(HOST,465,context=ctx,timeout=25) as s:
            s.login(PADDR,PPW)
            refused=s.sendmail(PADDR,recipients,f"From: {PADDR}\r\nTo: {', '.join(recipients)}\r\nSubject: {subject}\r\n\r\nx\r\n")
        return ("ACCEPTED_ALL" if not refused else f"PARTIAL refused={refused}")
    except smtplib.SMTPRecipientsRefused as e: return f"ALL_REFUSED {e.recipients}"
    except Exception as e: return f"ERROR {type(e).__name__}: {e}"
def send_one(i):
    ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
    try:
        with smtplib.SMTP_SSL(HOST,465,context=ctx,timeout=20) as s:
            s.login(PADDR,PPW)
            r=s.sendmail(PADDR,[HADDR],f"From: {PADDR}\r\nTo: {HADDR}\r\nSubject: S08-TIER-COUNT-{i}\r\n\r\nx\r\n")
        return r=={}
    except Exception as e:
        print(f"send_one {i} ERROR {type(e).__name__}: {e}",flush=True); return False
def main():
    conn=connect("/work/sales.db")
    peer=dict(conn.execute("SELECT * FROM mail_accounts WHERE normalized_address=?",(PEER,)).fetchone())
    ev("peer sales tier at start","PASS",f"tier={peer['sending_tier']} created_at={peer['created_at']} status={peer['status']}")
    ev("TIERS table (sales code)","PASS",json.dumps(sending_tier.TIERS))
    remote_before=ADMIN.get_account(STATE["peer_pid"])
    (EVD/"peer-account-before.json").write_text(json.dumps(remote_before,indent=1,ensure_ascii=False))
    keys=[k for k in json.dumps(remote_before).lower().split('"') if any(w in k for w in ("limit","rate","quota","throttle"))]
    ev("remote account limit-related keys","INFO",f"keys={sorted(set(keys))}")
    ev("remote account disk quota","INFO",f"quota={ADMIN.disk_quota_of(remote_before)}")
    # provision 19 extra real local recipients
    rcpts=[HADDR,PADDR]
    for i in range(1,20):
        nm=f"s08t{i:02d}"
        try:
            provision_lib(conn,nm,"S08-T-Pass-42!xx",f"t{i:02d}@example.com"); rcpts.append(f"{nm}@{DOMAIN}")
        except Exception as e:
            ev(f"provision {nm}","FAIL",f"{type(e).__name__}: {e}")
    ev("extra recipients provisioned","PASS",f"total_recipients={len(rcpts)}")
    conn.close()
    r=send_multi(rcpts,"S08-TIER-PERMSG-21")
    ev("L1 per-message 21 recipients (limit=20) result","INFO",r)
    ok=sum(1 for i in range(1,52) if send_one(i))
    ev("L1 counting: 51 individual sends attempted (daily limit=50, hourly=20)", "PASS" if ok==51 else "INFO", f"accepted={ok}/51")
    # promotion L1 -> L2 by ageing the sales row 8 days, then evaluate
    conn=connect("/work/sales.db")
    created=(now()-timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE mail_accounts SET created_at=? WHERE id=?",(created,STATE["peer_account_id"])); conn.commit()
    outcome=sending_tier.evaluate_account(conn,STATE["peer_account_id"],now())
    peer2=dict(conn.execute("SELECT * FROM mail_accounts WHERE id=?",(STATE["peer_account_id"],)).fetchone())
    ev("tier promotion evaluate","PASS" if peer2["sending_tier"]=="L2" else "FAIL",f"outcome={outcome} tier={peer2['sending_tier']}")
    conn.close()
    remote_after=ADMIN.get_account(STATE["peer_pid"])
    (EVD/"peer-account-after-promotion.json").write_text(json.dumps(remote_after,indent=1,ensure_ascii=False))
    hb=hashlib.sha256(json.dumps(remote_before,sort_keys=True).encode()).hexdigest()
    ha=hashlib.sha256(json.dumps(remote_after,sort_keys=True).encode()).hexdigest()
    ev("remote account object before vs after promotion","INFO",f"sha_before={hb[:16]} sha_after={ha[:16]} identical={hb==ha}")
    r=send_multi(rcpts,"S08-TIER-PERMSG-21-AFTER-L2")
    ev("after L2 promotion: 21-recipient message result","INFO",r)
    ok2=sum(1 for i in range(52,62) if send_one(i))
    ev("after L2 promotion: 10 more sends","INFO",f"accepted={ok2}/10 (cumulative today would be 61 > L1 daily 50, < L2 daily 200)")
    fails=[o for o in OUT if o["status"]=="FAIL"]
    print(f"== TIER probe done: {len(OUT)} cells, {len(fails)} FAIL (verdict in SUMMARY) ==",flush=True)
    return 0
if __name__=="__main__": sys.exit(main())
