# SuzuMail storage-entry periodic scanner

The realtime milter chain (ClamAV milter + attachment-limit milter)
only sees the SMTP family. Mail that enters through the **storage
entry points** — IMAP APPEND, JMAP drafts, Email/import — never
passes a milter. This tool closes that gap asynchronously, under the
frozen contract (SPEC v0.3; `p0-determinations-r3.md` §1/§3/§4,
`p0-determinations-r2.md` §3). The attachment-total rule for storage
entries shares this same tool and the same 5-minute cycle.

## What it does, every cycle (default 300 s)

1. Reads the shared AV state published by the
   [ClamAV watchdog](../clamav-watchdog/) (`av-state.json`). If
   signatures are not fresh — stale >72h, watchdog dead, state file
   missing — newly stored mail is **registered as deferred, never
   counted as scanned**, and is rescanned with priority once
   signatures recover.
2. Discovers messages not yet in its ledger across all mailboxes of
   each configured account (JMAP). New arrivals go to the work queue,
   newest first; deferred messages are processed before them.
3. For each queued message, in bounded parallel (`scan_workers`,
   default 2; per-message clamd timeout 120 s; at most
   `max_messages_per_cycle`, default 500):
   - streams the raw message to the scanner-side clamd (INSTREAM);
   - sums the decoded attachment sizes from the server's own JMAP
     attachment accounting — the same attachment list the realtime
     milter counting rule was reconciled against in P1.
4. Verdicts:
   | Verdict | Action |
   |---|---|
   | virus signature hit | move to the account's `Quarantine` mailbox, keyword `virusdetected`, notification mail to the account |
   | attachment total > 25 MiB (26,214,400 B) | same quarantine handling, keyword `oversizeattachments`, notification |
   | incomplete scan (clamd heuristic alert: encrypted archive / exceeds limits) | keyword `incompletescan`, notification; the message stays in place; original headers are never modified |
   | clean | ledger entry only |
5. Timeliness/backlog accounting (r3 §3), evaluated before
   processing and published in `scanner-status.json`:
   pending > 100 → alert; oldest unscanned > 10 min → warning;
   > 15 min → **scan timeliness violation** recorded + alerted.
   The 15 minutes are a service target under normal operation, not
   an absolute bound under failure/backlog.

## Ledger & bootstrap

State lives in `<state_dir>/ledger.sqlite3`, keyed by
(account, JMAP email id) with the Message-ID recorded for every
message the tool processes. Restarts never rescan the full mailbox.
The first cycle for an account with an empty ledger seeds
pre-existing mail as `baseline` by email id only (it predates the
tool — in production the tool starts with the server); only mail
stored afterwards enters the scan queue. All server calls retry
with backoff on HTTP 429 (the server rate-limits its HTTP API).

## Scanner-side clamd

Scanning uses a **separate clamd instance with its own config**
(`clamd-scan.conf`): `AlertEncrypted yes` + `AlertExceedsMax yes`, so
content that cannot be fully inspected returns a heuristic alert
instead of a silent OK. Its limits are sized so a maximal legitimate
message is always fully scanned. The instance shares the signature
database with the milter clamd (freshclam stays with the main
ClamAV deployment) and is referenced by the same watchdog state:
scanner and watchdog must agree on the signature source.

## Configuration

See `config.example.json`. Per-account credentials are required
because JMAP is per-account; prefer `password_env` indirection over
inline passwords and keep the config file at mode 600. The
`notifier` account is a dedicated service account whose identity
sends the notification mails (virus / oversize / incomplete).

Alerts are structured JSON log lines plus
`<state_dir>/scanner-status.json`. Production alert routing
(mail/webhook) is a deployment-stage wrapper that tails those two
channels; the tool itself sends mail only for per-message
notifications to the affected account.

## Running

```sh
python3 storage_scanner.py --config /etc/suzumail/storage-scanner.json
python3 storage_scanner.py --config ... --once   # single cycle
python3 selftest.py                              # fake JMAP + clamd
```

Container form: `Dockerfile` + `docker-compose.snippet.yml` (includes
the scanner-side clamd sidecar).

Stdlib only; no Stalwart code is modified.
