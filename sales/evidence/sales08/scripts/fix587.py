import sys, json, time, socket, ssl, smtplib
sys.path.insert(0,"/app"); sys.path.insert(0,"/work/scripts")
import httpx
def raw(calls):
    r=httpx.post("http://s08a-stalwart:8080/jmap",json={"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap"],"methodCalls":calls},auth=("admin","S08a-Live-Admin-42"),timeout=20)
    return r.status_code, r.text[:1500]
print("query listeners:", raw([["x:NetworkListener/query",{},"q"]]), flush=True)
st,txt=raw([["x:NetworkListener/query",{},"q"]])
try:
    ids=json.loads(txt)["methodResponses"][0][1]["ids"]
    print("get listeners:", raw([["x:NetworkListener/get",{"ids":ids},"g"]]), flush=True)
except Exception as e: print("parse ids err", e, flush=True)
# create submission listener on 587, STARTTLS (useTls true, implicitTls false)
create={"name":"submission","protocol":"smtp","bind":{"[::]:587":True},"useTls":True,"implicitTls":False}
print("create 587 listener:", raw([["x:NetworkListener/set",{"create":{"n":create}},"s"]]), flush=True)
time.sleep(3)
# probe again
s=socket.create_connection(("s08a-stalwart",587),timeout=10); f=s.makefile("rb")
print("banner:", f.readline(), flush=True)
s.sendall(b"EHLO probe.local\r\n"); resp=b""
while True:
    line=f.readline(); resp+=line
    if line[3:4]==b" ": break
print("ehlo:", resp.decode(errors="replace").replace("\r\n"," | "), flush=True)
s.sendall(b"STARTTLS\r\n"); print("starttls resp:", f.readline(), flush=True)
ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
ss=ctx.wrap_socket(s,server_hostname="mail.s08.local")
print("TLS after STARTTLS:", ss.version(), ss.cipher(), flush=True)
ss.sendall(b"EHLO probe.local\r\n"); print("ehlo tls:", ss.recv(2048)[:400], flush=True)
# full authenticated submission over 587

# authenticated submission over 587 STARTTLS: peer -> hero
import json as _j
from pathlib import Path as _P
st=_j.loads(_P("/work/s08state.json").read_text())
ctx2=ssl.create_default_context(); ctx2.check_hostname=False; ctx2.verify_mode=ssl.CERT_NONE
srv=smtplib.SMTP("s08a-stalwart",587,timeout=25)
print("587 connect banner code:", srv.connect("s08a-stalwart",587), flush=True)
print("starttls:", srv.starttls(context=ctx2), flush=True)
print("login:", srv.login("s08peer@s08.local","S08-Peer-Pass-42!x"), flush=True)
print("sendmail:", srv.sendmail("s08peer@s08.local",["s08hero@s08.local"],"From: s08peer@s08.local\r\nTo: s08hero@s08.local\r\nSubject: S08-587-FIXED-SEND\r\n\r\nvia 587 starttls\r\n"), flush=True)
srv.quit()
