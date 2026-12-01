#!/usr/bin/env python3
"""SuzuMail SMTP DATA-stage probe.

Connects to an SMTP server, runs EHLO/MAIL/RCPT/DATA with a tiny message
and prints the reply code of the DATA-completion stage (or of the first
rejected stage). Exit code 0 when the final code matches --expect,
1 otherwise, 2 on connection/protocol errors.

A successful (250) probe stores one small message in the probe
recipient's mailbox; its Subject carries the marker "[suzumail-probe]"
plus a timestamp so operations can find and expunge it (see RUNBOOK).

Usage:
  probe_smtp.py --host 127.0.0.1 --port 25 --rcpt probe@nopei.com \
      --expect 451 [--subject-tag gate-check]
"""
import argparse, smtplib, sys, time

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=25)
    ap.add_argument("--rcpt", required=True)
    ap.add_argument("--sender", default="probe@suzumail.local")
    ap.add_argument("--expect", type=int, required=True)
    ap.add_argument("--subject-tag", default="probe")
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    msg = (f"From: {args.sender}\r\nTo: {args.rcpt}\r\n"
           f"Subject: [suzumail-probe] {args.subject_tag} {stamp}\r\n\r\nprobe\r\n")
    code = None
    try:
        with smtplib.SMTP(args.host, args.port, timeout=30) as s:
            # Stalwart rejects EHLO names that are not FQDNs
            # (550 5.5.0 Invalid EHLO domain) — use one, and check it.
            code, _ = s.ehlo("probe.suzumail.local")
            if code >= 400:
                print(f"PROBE_CODE {code} expect={args.expect} (EHLO stage)")
                return 0 if code == args.expect else 1
            code, _ = s.mail(args.sender)
            if code < 400:
                code, _ = s.rcpt(args.rcpt)
            if code < 400:
                code, _ = s.data(msg.encode())
    except smtplib.SMTPResponseException as e:
        code = e.smtp_code
    except Exception as e:  # connection refused, timeout, ...
        print(f"PROBE_ERROR {type(e).__name__}: {e}")
        return 2
    print(f"PROBE_CODE {code} expect={args.expect}")
    return 0 if code == args.expect else 1

if __name__ == "__main__":
    sys.exit(main())
