#!/usr/bin/env python3
"""Check an IP against major DNS blocklists (for the SuzuMail patrol cron).

Exit codes: 0 = clean, 1 = listed somewhere, 2 = could not determine.
Queries go to public resolvers (1.1.1.1, then 8.8.8.8) via dig when present,
else fall back to the system resolver. Answers in 127.255.255.0/24 are
provider error codes (e.g. Spamhaus refusing open-resolver queries), NOT
listings, and are reported as indeterminate for that list.
"""
import subprocess
import sys

LISTS = [
    "zen.spamhaus.org",
    "bl.spamcop.net",
    "b.barracudacentral.org",
    "dnsbl-1.uceprotect.net",
    "bl.mailspike.net",
]
RESOLVERS = ["1.1.1.1", "8.8.8.8"]


def query(name):
    for resolver in RESOLVERS:
        try:
            out = subprocess.run(
                ["dig", "+short", "+time=3", "+tries=1", f"@{resolver}", name, "A"],
                capture_output=True, text=True, timeout=10,
            )
            answers = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
            if answers:
                return answers
        except (FileNotFoundError, subprocess.TimeoutExpired):
            break  # no dig -> system resolver fallback below
    try:
        import socket
        return [socket.gethostbyname(name)]
    except Exception:
        return []


def main():
    quiet = "--quiet" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit("usage: blacklist_check.py <ipv4> [--quiet]")
    ip = args[0]
    parts = ip.split(".")
    if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        sys.exit(f"not an IPv4 address: {ip}")
    reversed_ip = ".".join(reversed(parts))

    listed, unknown = [], []
    for lst in LISTS:
        answers = query(f"{reversed_ip}.{lst}")
        hits = [a for a in answers if a.startswith("127.") and not a.startswith("127.255.255.")]
        errors = [a for a in answers if a.startswith("127.255.255.")]
        if hits:
            listed.append((lst, hits))
            print(f"LISTED  {lst}: {', '.join(hits)}")
        elif errors:
            unknown.append(lst)
            if not quiet:
                print(f"UNKNOWN {lst}: provider error answer {', '.join(errors)}")
        else:
            if not quiet:
                print(f"clean   {lst}")
    if listed:
        print(f"RESULT: {ip} is listed on {len(listed)} list(s)")
        return 1
    if unknown and len(unknown) == len(LISTS):
        print(f"RESULT: could not determine status for {ip}")
        return 2
    if not quiet:
        print(f"RESULT: {ip} clean on all reachable lists")
    return 0


if __name__ == "__main__":
    sys.exit(main())
