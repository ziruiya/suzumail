import json, sys, urllib.request, urllib.error, base64, ssl, smtplib, time
BASE_HTTP="http://stamp-cand:8080"
BASE_HTTPS="https://stamp-cand:443"
pw=open("/work/pw.txt").read().strip()
auth="Basic "+base64.b64encode(f"admin:{pw}".encode()).decode()
ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
def req(method,url,data=None,use_https=False,raw=None):
    u=(BASE_HTTPS if use_https else BASE_HTTP)+url
    body=raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    r=urllib.request.Request(u,data=body,method=method)
    r.add_header("Authorization",auth)
    if body: r.add_header("Content-Type","application/json")
    try:
        with urllib.request.urlopen(r,timeout=20,context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8","replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8","replace")
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"
def jmap(calls,use_https=False):
    st,body=req("POST","/jmap",{"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap"],"methodCalls":calls},use_https=use_https)
    return st,body
mode=sys.argv[1]
if mode=="wait":
    for i in range(45):
        st,body=req("GET","/.well-known/jmap")
        if st==200: print("READY",st); sys.exit(0)
        time.sleep(2)
    print("NOT_READY last=",st,body[:200]); sys.exit(1)
elif mode=="readback":
    st,body=req("GET","/.well-known/jmap"); print("WELLKNOWN",st,body[:600])
    st,body=jmap([["x:Account/query",{"filter":None,"limit":200},"q"]])
    print("ACCOUNT_QUERY",st,body[:400])
    ids=[]
    try: ids=json.loads(body)["methodResponses"][0][1]["ids"]
    except Exception: pass
    print("ACCOUNT_IDS",ids)
    if ids:
        st,body=jmap([["x:Account/get",{"ids":ids},"g"]])
        print("ACCOUNT_GET",st,body[:3000])
    st,body=jmap([["x:Domain/query",{"filter":None,"limit":50},"q"]])
    print("DOMAIN_QUERY",st,body[:400])
    try:
        dids=json.loads(body)["methodResponses"][0][1]["ids"]
        if dids:
            st,body=jmap([["x:Domain/get",{"ids":dids},"g"]])
            print("DOMAIN_GET",st,body[:1500])
    except Exception as e: print("DOMAIN_GET_ERR",e)
elif mode=="smtpwrite":
    marker=sys.argv[2]
    msg=f"From: stamp-probe@external.example\r\nTo: admin@nopei.com\r\nSubject: {marker}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nstamp compatibility write test {marker}\r\n"
    try:
        s=smtplib.SMTP("stamp-cand",25,timeout=20)
        print("BANNER",s.ehlo("probe.local")[0])
        res=s.sendmail("stamp-probe@external.example",["admin@nopei.com"],msg)
        print("SENDMAIL_RESULT",res)
        s.quit()
    except Exception as e:
        print("SMTP_FAIL",type(e).__name__,e)
elif mode=="findmail":
    marker=sys.argv[2]
    st,body=jmap([["Mailbox/query",{"filter":{"role":"inbox"},"limit":10},"mq"]],use_https=True)
    print("MAILBOX_QUERY_HTTPS",st,body[:300])
    st,body=jmap([["Email/query",{"filter":{"subject":marker},"limit":5},"eq"]],use_https=True)
    print("EMAIL_QUERY",st,body[:800])
