"""Verbose distributed sender: logs EVERY send outcome with a
timestamp to stdout (one line per send), for ledger reconciliation."""
import smtplib
import ssl
import sys
import time

HOST = "s08c-stalwart"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

user, pw, count, tag = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
pace = float(sys.argv[5]) if len(sys.argv) > 5 else 0.15
for i in range(count):
    t0 = time.time()
    try:
        with smtplib.SMTP_SSL(HOST, 465, context=CTX, timeout=30) as s:
            s.login(user, pw)
            refused = s.sendmail(user, [f"{tag}{i}@ext.test"],
                                 f"From: {user}\r\nSubject: {tag}-{i}\r\n\r\nx\r\n")
        print(f"{tag}-{i} t={t0:.2f} OK refused={bool(refused)}", flush=True)
    except smtplib.SMTPResponseException as e:
        print(f"{tag}-{i} t={t0:.2f} SMTP {e.smtp_code}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"{tag}-{i} t={t0:.2f} EXC {type(e).__name__}", flush=True)
    if pace:
        time.sleep(pace)
print("SENDER DONE", flush=True)
