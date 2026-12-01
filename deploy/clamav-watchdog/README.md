# SuzuMail ClamAV watchdog

Watches the ClamAV deployment that serves the realtime milter chain
and enforces the frozen fail-closed semantics
(`p0-determinations-r2.md` §4, `p0-determinations-r3.md` §4). It
runs **on the ClamAV host** (for SuzuMail's route-two topology: the
UMIDORI host that runs the remote ClamAV for the mail server).

## Behaviour

Every cycle (default 60 s) the watchdog checks:

- **signature age** — newest mtime among the clamd database files
  (`daily`/`main`, `.cld`/`.cvd`); stale means **> 72 h**;
- **clamd health** — `clamdscan --ping`;
- **milter presence** — `clamav-milter` process.

State transitions:

| Condition | Action |
|---|---|
| signatures stale, or clamd down, or signature state unknown | make the milter unavailable (kill `clamav-milter`) + ALERT. The SMTP family then hits the milter chain's existing OnFail Defer path and senders receive a 4xx temporary failure. The 72 h forced deferral is never relaxed. |
| condition clears | restart `clamav-milter` automatically (auto-reset) + ALERT |
| watchdog itself dead | **dead-man's switch**: an independent checker (`--deadman-check`, run every minute by the companion systemd timer / cron) finds the heartbeat missing or stale (> `deadman_threshold_s`, default 180 s), treats the AV state as unknown = unavailable, blocks the milter and alerts. A dead watchdog must never leave a stale database looking valid. |

## Shared state (interface to the storage scanner)

Each cycle publishes `<state_dir>/av-state.json`:

```json
{"updated_at": "...", "watchdog_heartbeat": 1764540000.0,
 "sig_epoch": 1764539000, "sig_age_s": 1000, "sig_status": "fresh",
 "clamd_ok": true, "milter_running": true,
 "milter_blocked_by_watchdog": false, "condition": "ok", "alerts": []}
```

and refreshes `<state_dir>/watchdog-heartbeat`. The
[storage scanner](../storage-scanner/) reads `av-state.json`: while
signatures are stale it registers stored mail as deferred (never as
scanned) and rescans it with priority after recovery; a stale
heartbeat makes it treat the state as unknown and defer as well.

Alerts are structured JSON log lines plus the state file; routing
them to mail/webhook is a deployment-stage wrapper around those
channels.

## Adapters & configuration

See `config.example.json`. `mode: "docker"` controls a containerised
ClamAV with `docker exec` (the test-stack / UMIDORI shape);
`mode: "local"` runs the same probes against a host-installed
ClamAV, with configurable stop/start commands (e.g. `systemctl`).

`sig_override_file`: if a file at this path exists, its content (a
unix epoch) replaces the measured signature epoch. This is an
operations/testing hook for simulating signature expiry without
touching the real database; remove the file to return to the
measured value.

## Running

```sh
python3 clamav_watchdog.py --config /etc/suzumail/clamav-watchdog.json
python3 clamav_watchdog.py --config ... --once
python3 clamav_watchdog.py --config ... --deadman-check   # exit 0 alive / 3 triggered
python3 selftest.py                                       # fake system adapter
```

systemd units: `suzumail-clamav-watchdog.service` (daemon) and
`suzumail-clamav-deadman.{service,timer}` (dead-man's switch).

Stdlib only; no Stalwart code is modified.
