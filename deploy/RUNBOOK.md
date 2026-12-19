# SuzuMail operations runbook

> **2026-12-11 form change (user order): the antivirus stack has been
> removed entirely.** Current form: single-host (mail host only), NO
> ClamAV, no scan host, no storage scanner. Everything below that
> describes the dual-host scope, the ClamAV watchdog, av-state, the
> scan stack, or AV-milter gate operations is HISTORICAL. The backup
> write gate now isolates the attachment-limit milter instead
> (lib/gate.sh local transport + lib/gate-ctl-docker.sh).
> Evidence: research/av-removal-20261211.md (line workspace).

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
| `restore.sh` (scratch only) | — | needs no lock; there is NO automated production restore (§2) |

The **gate hold** is authoritative **on the scan host**
(`state/av/gate-hold.json` in the scan host's state dir): the
mail host sets and clears it remotely through gate.sh's ssh
transport (forced-command `gate-ctl.sh` on the scan host); the
copy under the mail host's own `state/av/` is a mirror for
observability. It tells the ClamAV watchdog: the milter stop is
deliberate (a stop-write window) — monitor and report
`condition: gate_hold`, but do not restart or kill the milter.
The watchdog NEVER touches upgrade isolation (it has no
nft access), and isolation is never released by any automatic
process: only upgrade.sh after a verified commit or rollback.

The watchdog's `av-state.json` reaches the mail host as a
**replica**: `host-mail/av-state-sync.sh` (timer, 60s) pulls it
over the link into the mail host's `state/av/av-state.json`,
which is what the storage scanner reads. A replica whose
heartbeat is older than 600s reads as `unknown` and the scanner
defers — a dead link can never masquerade as a healthy scanner.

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
**qualified** recovery point; RTO ≤ 4h from fault declaration
to verified service. A snapshot becomes qualified only when
ALL of these hold: it carries this product's and this
instance's tags (`suzumail`, `instance-<id>`), its restic
integrity check has PASSED, that pass is recorded in
`state/verified-points.json`, AND the registration itself is
persisted offsite. The registration has two states:
**LOCAL_VERIFIED** (check passed, recorded locally — counts
for NOTHING) and **OFFSITE_QUALIFIED** (the registry entry has
landed offsite in a registry snapshot in its qualified state —
the only state RPO and `restore.sh latest` recognise). A
snapshot that merely landed in the repository — check failed,
check never ran, foreign instance, or its qualification never
made it offsite — counts for nothing: not for RPO, not for
`restore.sh latest`. Points are restic snapshots of the
stop-write window, stored encrypted in the repository on the
scan host. Cadence and derivation: `backup/README.md`
(increments every 2h, daily 02:30 — clear of the 04:00
blob-purge window — check every 30 min; retention: 48h all
points, daily 30 days, monthly 3 months).

The registry itself is independently persisted offsite. A data
snapshot contains the registry as it was BEFORE that snapshot
was verified — the registration happens after its check — so
the registry and the instance id are ALSO pushed, at every
registration and at the instance id's creation, as a dedicated
registry snapshot stream (tags `suzumail` + `registry`) holding
just the instance id and the verified-points registry.
The sync commits in a strict order: the promoted registry —
pending entries stamped OFFSITE_QUALIFIED — is built in a
staging copy and pushed offsite FIRST; only after that push
succeeds is the staging copy atomically installed as the local
registry. A failed sync, even a process killed mid-push,
therefore leaves the local registry untouched and the entries
LOCAL_VERIFIED — local state can never claim a qualification
that is not yet durable offsite. Entries written before the
`offsite` flag existed carry no flag and count as
LOCAL_VERIFIED until the first successful sync stamps them
explicitly (the automatic promotion below does this). Sync
health is in `state/registry-sync.json`. **While a sync failure is
unresolved (`ok: false`), the affected snapshots do not
advance RPO**: `backup.sh check` keeps measuring from the
newest OFFSITE_QUALIFIED point, and if that point ages past
6h the check exits 2 like any other RPO breach — a pending
registration is never silently counted to make the number
look healthy. The registration's own backup run also fails
visibly (nonzero exit, `last_run_result: failed`) when its
sync fails. Promotion is automatic once the repository is
reachable again: `backup.sh check` and `restore.sh` attempt
it before resolving any point, and the next registration's
sync promotes everything pending. To promote by hand, run
`backup.sh check` — no separate tool exists. Investigate the
repository path when `ok: false` persists; do not ignore it.
A host with no local registry recovers both files
from the newest registry snapshot automatically the first time
anything resolves a point (`backup.sh check`, `restore.sh`),
and `ops_instance_id` fetches BEFORE it would ever generate an
id: a fresh id on a rebuilt host would filter out every prior
point, so generating one is the last resort, never the default.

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
- **Local `state/` lost (host disk failure, rebuilt host)**:
  do NOT hand-create `state/instance-id` or an empty
  verified-points registry, and do not let a first `backup.sh
  run` be the thing that touches the repository — it would
  resolve points against an empty registry and report NONE.
  Procedure: install the deploy root, set `RESTIC_REPOSITORY`
  and the password file, then run `backup.sh check` (or any
  `restore.sh` invocation): the registry auto-fetches from the
  newest registry snapshot, restoring the ORIGINAL instance id
  and the full qualification registry. Verify afterwards that
  `state/instance-id` equals the id in `restic snapshots --tag
  registry` and that `backup.sh check` names the expected
  newest qualified point. An id conflict (the offsite registry
  belongs to a different instance) refuses the fetch — that is
  a stop-and-think signal, not an error to force past with
  `POINTS_REGISTRY_FORCE=1` unless this host is genuinely that
  instance's successor.

Restore drill / real restore:

1. Pick the snapshot id (`restic snapshots`); RTO clock starts
   at invocation (drills: at fault injection). Prefer
   `restore.sh latest`, which resolves the newest QUALIFIED
   point. An explicit id that is not qualified is refused
   (exit 7); `--allow-unverified` overrides with a printed
   warning — an operator decision, never a default.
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
4. Production recovery is a MANUAL incident procedure — there
   is deliberately no automated production restore
   (`--into-production` was removed; the flag now refuses with
   exit 64). Steps: (a) declare the incident and start the RTO
   clock; (b) establish write isolation (gate hold, or nft
   isolation via lib/isolation.sh) so nothing new is accepted;
   (c) stop the stack and VERIFY it stopped — a failed stop
   aborts the procedure, never proceeds; (d) move the whole
   live tree aside wholesale (never overlay a restore onto it);
   (e) restore the chosen qualified point to scratch with this
   script and run the full verification suite; (f) switch the
   verified tree into place by hand and start the stack;
   (g) reconcile incrementally: mail that arrived after the
   snapshot is NOT in it — account for it from the set-aside
   tree before reopening; (h) reopen writes only after the
   verification passes against the live ports.

## 3. Upgrade

`upgrade/upgrade.sh run` with `TARGET_IMAGE=<candidate>@sha256:…`
and `OPS_PUBLIC_ADDRS=<mail host public IP>`. Frozen flow
(M-19, reworked): precheck → **nft isolation on + verified**
(external probe blocked, local probe OK) → stop → restic
snapshot → trial on the new image (override) → isolated
verification with test accounts only, isolation re-verified →
**commit**: the new image is persisted into the source the
production compose actually reads — `.env`'s `CANDIDATE_IMAGE`
when the compose injects `${CANDIDATE_IMAGE}` (the production
form), the compose image line only in the legacy literal form —
a plain `docker compose up` proves the baseline carries it,
then isolation is released — that release is the commit
point.

- Failure before the commit point: automatic whole-directory
  rollback (failed tree moved to `.upgrade/<run>/failed-tree/`,
  snapshot restored into empty directories), old version verified
  locally, then isolation released and the external probe
  re-checked. Exit 3. This happens ONLY through the unified
  rollback gate (next bullet): if the gate refuses, the run
  exits 5 as a manual incident instead and nothing is restored.
- **Abnormal exit** (kill, host failure): the run is marked
  `aborted-isolation-held` and isolation stays ON — deliberately:
  nothing may be admitted until a human-chosen end state exists.
  A persistent marker (`state/upgrade-in-progress.json`) also
  stays set: while it exists, backup/upgrade/restore all refuse
  to enter the scene (exit 76) — the flock dying with the
  process does NOT reopen the scene. Finish with
  `upgrade.sh recover <run-id>` after checking
  `upgrade.sh status`.
- **Every automatic rollback passes ONE hard gate.** The
  in-run pre-commit failure path and `recover` alike call the
  same eligibility gate (`auto_rollback_gate`); there is no
  automatic path around it. The gate requires ALL of: the nft
  table present; the `boot_id` recorded at isolation time equal
  to the host's current boot_id; the nonce recorded at
  isolation time equal to the generation embedded in the LIVE
  nft rules themselves (each activation stamps an `szgen-…`
  comment into the ruleset — the state JSON is only a mirror,
  so a table deleted and re-created, even inside one boot,
  fails); the run not committed; and NO isolation break
  recorded for the run (any failed isolation verification is
  persisted in the run state and in
  `state/isolation-breaks.jsonl` at the moment it is observed —
  a seen break cannot be un-seen by later healthy probes). In
  particular, an isolation loss detected DURING the run's
  verification phase no longer rolls back: it refuses. Any
  gate failure REFUSES the rollback (exit 5), marks the run
  `manual-incident-required`, and touches nothing: while
  isolation was down the stack may have accepted mail that a
  snapshot restore would destroy (M-19). Manual path:
  re-establish isolation and prove it, reconcile every message
  accepted since the snapshot, then attest with
  `RECOVER_MANUAL_CONFIRM=<run-id> upgrade.sh recover <run-id>
  --manual-reconciled` (the attestation is recorded in the run
  state). Recover on a committed run refuses as well (exit 4) —
  it is never a bypass around the post-commit rollback ban.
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
- `condition: gate_hold_unreadable` → the hold file on the
  scan host exists but cannot be parsed. The watchdog treats
  it as a hold in force (it will not restart or kill the
  milter) until a human resolves it: inspect the file, fix or
  remove it deliberately, note it in the ops log. Never script
  around it — an unreadable hold is a state-uncertainty event,
  not a parsing inconvenience.
- Mail host's scanner deferring while the scan host looks
  healthy → check the replica path: `state/av/av-state-sync.json`
  on the mail host (`last_result`). The sync timer
  (`suzumail-av-state-sync.timer`, 60s) pulls the watchdog's
  state over the link; a stale replica (> 600s heartbeat age)
  reads `unknown` and the scanner defers by design. Fix the
  link or the sync unit; do not copy state files by hand as a
  routine.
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
| `state/verified-points.json` | backup.sh (after a passed restic check) | qualified snapshot ids + check kind + time | The qualification registry: RPO and `restore.sh latest` count ONLY ids listed here (§2) |
| `state/upgrade-in-progress.json` | upgrade.sh run/recover | run id + phase | Present = an upgrade scene is unresolved; all ops tools refuse entry (exit 76) until recover resolves it (§3) |
| `state/av/av-state-sync.json` (mail host) | av-state-sync.sh | `last_result`, `last_success_at` | `last_result != ok` or stale success → the scanner's replica is aging out; §6 replica procedure |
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
