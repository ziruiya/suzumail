import json, sys, urllib.request, urllib.error, base64, ssl
BASE_HTTPS="https://stamp-cand:443"
BASE_HTTP="http://stamp-cand:8080"
pw=open("/work/pw.txt").read().strip()
auth="Basic "+base64.b64encode(f"admin:{pw}".encode()).decode()
ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
def jmap(calls,use_https=True):
    u=(BASE_HTTPS if use_https else BASE_HTTP)+"/jmap"
    data=json.dumps({"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap","urn:ietf:params:jmap:mail"],"methodCalls":calls}).encode()
    r=urllib.request.Request(u,data=data,method="POST")
    r.add_header("Authorization",auth); r.add_header("Content-Type","application/json")
    try:
        with urllib.request.urlopen(r,timeout=25,context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8","replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8","replace")
mode=sys.argv[1]
if mode=="importwrite":
    marker=sys.argv[2]
    st,body=jmap([["Mailbox/query",{"accountId":"b","filter":{"role":"inbox"},"limit":5},"mq"]])
    print("INBOX_QUERY",st,body[:300])
    mbid=json.loads(body)["methodResponses"][0][1]["ids"][0]
    raw=("From: stamp-probe@external.example\r\nTo: admin@nopei.com\r\nSubject: "+marker+"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nstamp import write "+marker+"\r\n").encode()
    r=urllib.request.Request(BASE_HTTPS+"/jmap/upload/b/",data=raw,method="POST")
    r.add_header("Authorization",auth); r.add_header("Content-Type","message/rfc822")
    with urllib.request.urlopen(r,timeout=25,context=ctx) as resp:
        up=json.loads(resp.read().decode())
    print("UPLOAD_OK blobId=",up.get("blobId"),"size=",up.get("size"))
    st,body=jmap([["Email/import",{"accountId":"b","emails":{"c1":{"blobId":up["blobId"],"mailboxIds":{mbid:True},"keywords":{"$seen":True}}}},"imp"]])
    print("IMPORT",st,body[:500])
elif mode=="findmail2":
    marker=sys.argv[2]
    st,body=jmap([["Email/query",{"accountId":"b","filter":{"subject":marker},"limit":5},"eq"]])
    print("EMAIL_QUERY",st,body[:600])
    try:
        eids=json.loads(body)["methodResponses"][0][1]["ids"]
        if eids:
            st,body=jmap([["Email/get",{"accountId":"b","ids":eids,"properties":["subject","receivedAt","mailboxIds"]},"eg"]])
            print("EMAIL_GET",st,body[:800])
    except Exception as e: print("FIND_ERR",e)
elif mode=="queueprobe":
    for m in ("x:Queue/query","x:QueueMessage/query"):
        st,body=jmap([[m,{"limit":5},"qq"]],use_https=False)
        print("QUEUE_TRY",m,st,body[:220])
