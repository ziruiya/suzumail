"""SALES-08 Item4: 587 submission handshake reproduction/root-cause."""
import socket, ssl, sys, time
HOST="s08a-stalwart"
def ev(t,s,d=""): print(f"[{s}] {t} :: {d}",flush=True)
def raw_probe():
    s=socket.create_connection((HOST,587),timeout=15)
    f=s.makefile("rb")
    ev("587 banner","INFO",f.readline().decode(errors="replace").strip())
    s.sendall(b"EHLO probe.local\r\n")
    resp=b""
    while True:
        line=f.readline(); resp+=line
        if line[3:4]==b" ": break
    ev("587 EHLO response","INFO",resp.decode(errors="replace").replace("\r\n"," | "))
    s.sendall(b"STARTTLS\r\n")
    line=f.readline().decode(errors="replace").strip()
    ev("587 STARTTLS response","INFO",line)
    if line.startswith("220"):
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
        try:
            ss=ctx.wrap_socket(s,server_hostname="mail.s08.local")
            ev("587 TLS handshake after STARTTLS","PASS",f"version={ss.version()} cipher={ss.cipher()}")
            ss.sendall(b"EHLO probe.local\r\n")
            ev("587 EHLO over TLS","INFO",ss.recv(1024).decode(errors="replace")[:300])
            ss.sendall(b"QUIT\r\n"); time.sleep(0.3)
        except Exception as e:
            ev("587 TLS handshake after STARTTLS","FAIL",f"{type(e).__name__}: {e}")
    s.close()
def openssl_hint():
    ev("note","INFO","compare: 465 implicit TLS and 993/443 use server cert directly; probe those banners")
    for port in (465,993):
        try:
            ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
            with socket.create_connection((HOST,port),timeout=10) as raw:
                with ctx.wrap_socket(raw,server_hostname="mail.s08.local") as ss:
                    ev(f"{port} implicit TLS handshake","PASS",f"version={ss.version()}")
        except Exception as e:
            ev(f"{port} implicit TLS handshake","FAIL",f"{type(e).__name__}: {e}")
if __name__=="__main__":
    try: raw_probe()
    except Exception as e: ev("587 raw probe","FAIL",f"{type(e).__name__}: {e}")
    openssl_hint()
