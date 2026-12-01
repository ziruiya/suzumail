# SuzuMail operations runbook

Scope: the dual-host production deployment (mail host +
scan host/UMIDORI + private link, see `README.md` in this
directory). All procedures were drilled on the UMIDORI test bench
(the dual-host set in simulation form; backup/restore against the
P0 test stack) before being written here.

## 0. Who may touch what (mutual exclusion)

Three tools operate on the mail host's data directory. They share
the **ops lock** (`state/ops.lock`, lib/ops.sh) and refuse to run
concurrently — a refused run names the current holder; never
force it, wait or investigate the holder instead.

| Tool | Holds lock as | Also coordinates with |
|---|---|---|
| `backup.sh run` | backup | sets the **gate hold** while its window is open |
| `upgrade.sh run/recover` | upgrade | holds **nft isolation**; the gate/milter is not part of upgrade isolation |
| `restore.sh --into-production` | restore | incident procedure only; scratch restores need no lock |

The **gate hold** (`state/av/gate-hold.json` on the scan host's
state dir, written via gate.sh) tells the ClamAV watchdog: the
milter stop is deliberate (a stop-write window) — monitor and
report `condition: gate_hold`, but do not restart or kill the
milter. The watchdog NEVER touches upgrade isolation (it has no
nft access), and isolation is never released by any automatic
process: only upgrade.sh after a verified commit or rollback.

## 1. Daily inspection （日常巡检）

| Check | Where | Healthy |
|---|---|---|
| Mail stack up | mail host `docker compose ps` | all services Up; proxy answering 443 |
| Scan stack up | scan host `docker compose ps` | clamav + clamav-scan Up |
| Link | mail host: milter/clamd reachability over wg | both answer; a silent link shows up as inbound 451s (fail-closed working as designed — fix the link, never bypass the milter) |
| Watchdog state | scan host `state/av/av-state.json` | `sig_status: fresh`, heartbeat < 60s old, `milter_blocked_by_watchdog: false`, `gate_hold: null` outside backup windows |
| Scanner state | mail host `state/scanner/scanner-status.json` | last cycle < 10 min ago, `pending: 0` (or draining), no `timeliness_violation` |
| Backup freshness / RPO | mail host `state/backup/backup-status.json` | `rpo_ok: true`, newest point age well under 21600s, `repo_budget_ok: true`; any line in `rpo-violations.log` is an incident (§2) |
| Isolation | mail host `state/isolation.json` + `nft list table inet suzumail_ops` | `isolated: false` and no table outside an upgrade window |
| Disk (mail host) | host | below the 70% first protection threshold (SPEC: 70/80/90/95% escalating actions) |
| Blacklist | `patrol/blacklist_check.py` exit code | 0 (cron runs it; exit 1 = listed, act same day) |
| Queue | admin UI / management API | no growing outbound backlog; deferrals explained by §5/§6 events |

## 2. Backup & restore

Lifecycle contract (M-18): RPO ≤ 6h measured from the newest
complete, restorable, **offsite-landed** point; RTO ≤ 4h from
fault declaration to verified service. Points are restic
snapshots of the stop-write window, stored encrypted in the
repository on the scan host. Cadence and derivation:
`backup/README.md` (increments every 2h, daily 02:30 — clear of
the 04:00 blob-purge window — check every 30 min; retention:
48h all points, daily 30 days, monthly 3 months).

Normal operation needs no hands. The exceptions:

- **`backup.sh check` exits 2 / a violation is logged**: the
  newest landed point is older than 6h. Treat as an incident:
  read `backup.log` for the failed runs (link down? repository
  unreachable? disk?), fix the cause, run `backup.sh run` manually
  and confirm `rpo_ok: true` returns. The violation line stays in
  the log — it is the audit trail, not an error to erase.
- **`repo_budget_ok: false`**: repository over its host budget.
  Check for a data explosion or a stuck prune; `restic stats`
  shows the truth. Do not raise the budget silently — the budget
  is what keeps the 200GB-class host honest.
- **A run was refused (ops lock)**: another ops tool is active.
  Identify it from the refusal message; never delete the lock
  file by hand while its holder may be alive (the lock is
  fd-based and releases itself when the holder exits).

Restore drill / real restore:

1. Pick the snapshot id (`restic snapshots`); RTO clock starts
   at invocation (drills: at fault injection).
2. Scratch first, always: `restore/restore.sh <id> /srv/suzumail-scratch`.
   The target must be empty (the script refuses otherwise and
   refuses anything inside the live deploy root); the scratch
   network is `internal: true` — the restored queue physically
   cannot deliver anything.
3. The script runs the verification suite
   (`restore/verify_restore.py`): mailbox counts + Message-ID
   hashes, sampled messages byte-for-byte, an attachment payload
   hash, account password auth, contacts and calendar counts,
   settings readback, DKIM/TLS object counts. All must PASS;
   the script's printed RTO is the drill number.
4. Production cutover is an incident procedure, not a drill step:
   it uses `--into-production` (ops lock, live tree moved aside
   wholesale — never overlaid), then the same verification
   against the live ports before reopening. Mail that arrived
   after the snapshot is NOT in it; reconcile before reopening.

## 3. Upgrade

`upgrade/upgrade.sh run` with `TARGET_IMAGE=<candidate>@sha256:…`
and `OPS_PUBLIC_ADDRS=<mail host public IP>`. Frozen flow
(M-19, reworked): precheck → **nft isolation on + verified**
(external probe blocked, local probe OK) → stop → restic
snapshot → trial on the new image (override) → isolated
verification with test accounts only, isolation re-verified →
**commit**: the new image is written into `docker-compose.yml`
itself, a plain `docker compose up` proves the baseline carries
it, then isolation is released — that release is the commit
point.

- Failure before the commit point: automatic whole-directory
  rollback (failed tree moved to `.upgrade/<run>/failed-tree/`,
  snapshot restored into empty directories), old version verified
  locally, then isolation released and the external probe
  re-checked. Exit 3.
- **Abnormal exit** (kill, host failure): the run is marked
  `aborted-isolation-held` and isolation stays ON — deliberately:
  nothing may be admitted until a human-chosen end state exists.
  Finish with `upgrade.sh recover <run-id>` (performs the
  rollback) after checking `upgrade.sh status`.
- After the commit point, `upgrade.sh rollback` REFUSES — by
  design. Post-commit problems: forward-fix; a restore is only
  allowed via the incident procedure (fresh isolation +
  incremental reconciliation of mail accepted since the commit
  point).
- Record run id, snapshot id, isolation and commit times from
  `.upgrade/<run>/state.json` in the ops log.

## 4. Admin emergency recovery (M-16, amended contract)

Contract change approved by the owner on 2026-12-01: Stalwart's
TOTP has no user recovery codes; the formal recovery path is this
admin procedure (live-tested in P0 batch 9). Note the related
product fact: once TOTP is on, Bulwark's own security settings
page is unavailable for that account — all credential surgery
happens in the admin surface.

Scenario: a user lost their TOTP device and cannot sign in.

1. Confirm the requester is the account owner through an
   out-of-band channel you already trust. This procedure bypasses
   the second factor; identity proofing is the whole security
   of it.
2. Open the management surface via SSH tunnel (localhost:8080)
   with the admin account. If the admin account itself is the
   locked one, restart the stalwart service once with
   `STALWART_RECOVERY_ADMIN` set in `.env` (recovery admin), use
   it, then remove the variable and restart again.
3. In the admin account view, open the locked account's
   credentials: replace the account's credential set — set a new
   temporary password and REMOVE the TOTP credential.
4. Also revoke the account's app passwords and active sessions
   in the same sitting if device loss (not just TOTP loss) is
   suspected.
5. Hand the temporary password to the user out-of-band; watch
   them sign in, set their own password, and re-enrol TOTP.
6. Log: date/time, account, who approved, what was replaced
   (never log the temporary password itself).

## 5. Scan timeliness violations （扫描时效违规）

口径 (p0-determinations-r3.md §三）: oldest unscanned > 10 min =
warn, > 15 min = severe + recorded as a scan-timeliness
violation. The 15-minute figure is a target under normal
operation, not a guaranteed bound during faults.

1. Read `state/scanner/scanner-status.json` (`pending`,
   `oldest_pending_age_s`, `alerts`) and the scanner log.
2. Usual causes: scanner container down (restart it); the scan
   engine unreachable — link down or clamav-scan down on the
   scan host (fix there, §6); JMAP 429 throttling during a burst
   (the scanner backs off; a large import drains over several
   cycles — check `pending` is shrinking); host overload.
3. While violations persist, storage-entry mail (IMAP APPEND /
   drafts / imports) is registered unscanned and will be
   rescanned first when service recovers; MTA-path mail is
   unaffected (realtime milter). Do not "fix" a backlog by
   marking entries scanned.

## 6. AV unavailable: stale signatures, scanner down, link down

All three present identically at the mail host — inbound SMTP
tempfails 451 — because the design has exactly one failure mode
for "cannot scan": refuse temporarily. Senders retry; nothing
is lost; **the 451 state is the correct state — never bypass it
by disabling the AV milter object or setting
tempFailOnError=false.**

Disambiguate from the scan host side:

- `av-state.json` says `sig_status: stale` → signatures older
  than 72h. The watchdog has already stopped the milter. Force
  a freshclam run in the clamav container; if the DB cannot
  update (network), wait — the tempfail persists correctly.
- `condition: clamd_down` / watchdog state missing → check the
  watchdog service and the dead-man timer on the scan host.
  Dead-man semantics: heartbeat missing > 180s = AV state
  unknown = milter stopped, state rewritten `watchdog_dead`,
  exit code 3. Restart the watchdog; it auto-resets the milter
  once signatures are fresh and clamd answers PING.
- `av-state.json` fresh and healthy but the mail host still
  451s → the link: check WireGuard (`wg show`), routes, and
  that the scan services bind the link address. Also check for
  a leftover **gate hold** (`gate_hold` in av-state.json): a
  backup/restore window that died abnormally leaves the hold
  file; its holder's recovery path normally clears it — if the
  holder is confirmed dead and no ops tool is running, remove
  `gate-hold.json` manually and note it in the ops log.
- Signature age and thresholds: `sig_age_s` in av-state.json,
  threshold 259200s (72h).

## 7. authBan false positives （误封处置）

Frozen values: `authBanRate {10 failures / 1h}` per source IP,
`authBanPeriod 1200s` (explicit — never leave it null, null
means permanent). The ban is per source IP: the account itself
is never locked, and the same account from a clean IP signs in
immediately.

1. Confirm from the admin surface: `x:BlockedIp` entries with
   `reason=authFailure` show the banned IP and `expiresAt`.
2. If the user is behind a shared/NAT address and locked out by
   someone else's failures: they can sign in from any other
   network immediately (e.g. phone on mobile data) — that is the
   first-line answer; the ban expires by itself within 20
   minutes.
3. To clear manually: delete the `x:BlockedIp` entry via the
   management API, and note it in the ops log (repeated manual
   clears for the same IP mean the threshold is wrong for that
   environment — raise it in the manifest, not by habit).

## 8. Alert state files (interfaces)

Behavior column = what the value MEANS operationally; consumers
must alert on the behavior, not on file mtimes alone.

| File | Writer | Key fields | Behavior / consumer action |
|---|---|---|---|
| `state/av/av-state.json` (scan host) | ClamAV watchdog | `sig_status`, `sig_age_s`, `clamd_ok`, `milter_running`, `milter_blocked_by_watchdog`, `gate_hold`, `condition`, heartbeat | `stale`/`clamd_down`/`watchdog_dead` → §6. `gate_hold != null` outside a backup window → §6 leftover-hold procedure. Storage scanner defers while not fresh |
| `state/scanner/scanner-status.json` | storage scanner | `pending`, `oldest_pending_age_s`, `alerts[]` | `oldest_pending_age_s > 900` → §5 violation handling |
| `state/backup/backup-status.json` | backup.sh run/check | `newest_point_at`, `newest_point_age_s`, `rpo_ok`, `repo_bytes`, `repo_budget_ok`, `last_run_result` | `rpo_ok=false` → §2 incident. `last_run_result=failed` twice in a row → investigate before the RPO incident arrives |
| `state/backup/rpo-violations.log` | backup.sh check | append-only violation lines | Any line = an RPO breach happened; reviewed at drill time, never truncated silently |
| `state/isolation.json` + nft table `inet suzumail_ops` | upgrade.sh / lib/isolation.sh | `isolated`, `by`, `since` | `isolated=true` outside an active upgrade run → a run aborted; §3 recover procedure |
| `state/ops.lock.json` | lib/ops.sh | holder tool/pid/since | Explains an ops-lock refusal (§0); a holder pid that no longer exists means the lock is already free (fd semantics) |
| `backup.log` / `upgrade.log` | backup.sh / upgrade.sh (via gate/isolation libs) | gate close/open and isolation events with probe results | Audit trail for windows and commit points |
| `.upgrade/<run>/state.json` | upgrade.sh | phase history, snapshot id, committed_at | `upgrade.sh status`; incident review |
| restic repository (scan host) | backup.sh / upgrade.sh | snapshots with tags (`incremental`/`daily`/`monthly`/`upgrade-pre`) | `restic snapshots` is the recovery-point truth; `backup-status.json` is its monitored summary |

Production alert routing wraps these files (a watcher that
ships `alerts[]`, `rpo_ok=false`, stale heartbeats, held
isolation and `FAILED` runs to the operator's channel); the
files above are the stable interface — routing is
deployment-specific and intentionally not baked into the tools.
