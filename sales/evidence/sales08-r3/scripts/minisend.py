"""Distributed quota sender: runs in its own container (own source
IP -- the server tarpits a single hammering source). Sends COUNT
single-recipient messages for one account, pacing connections,
and prints one JSON tally line: ok / quota (SMTP 452|552) /
transport (everything else)."""
import json
import smtplib
import ssl
import sys
import time

HOST = "s08c-stalwart"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def main():
    user, pw, count, tag = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
    pace = float(sys.argv[5]) if len(sys.argv) > 5 else 0.15
    tally = {"ok": 0, "quota": 0, "transport": 0}
    for i in range(count):
        try:
            with smtplib.SMTP_SSL(HOST, 465, context=CTX, timeout=30) as s:
                s.login(user, pw)
                s.sendmail(user, [f"{tag}{i}@ext.test"],
                           f"From: {user}\r\nSubject: {tag}-{i}\r\n\r\nx\r\n")
            tally["ok"] += 1
        except smtplib.SMTPResponseException as e:
            if e.smtp_code in (452, 552):
                tally["quota"] += 1
            else:
                tally["transport"] += 1
        except Exception:  # noqa: BLE001
            tally["transport"] += 1
        if pace:
            time.sleep(pace)
    print(json.dumps(tally), flush=True)


if __name__ == "__main__":
    main()
