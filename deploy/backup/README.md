# SuzuMail backup lifecycle (M-18 frozen contract)

Implements SPEC v0.3 §3 as corrected by spec-diff-r2/r3. The
previous implementation equated "RPO ≤ 6h" with "cron every 6h"
and kept 28 full tar snapshots; GPT's P2 review (P2-03-R1) found
both in breach. This document is the corrected lifecycle.

## Concepts

- **Recovery point** = a restic snapshot of the stopped tree
  (stop-write window: gate close → stop → snapshot → restart →
  gate open). Every snapshot is complete and independently
  restorable; restic's dedup is a storage property, not a
  dependency chain.
- **Landed** = the snapshot is in the repository. The repository
  is OFFSITE by construction (UMIDORI, over the private link):
  production sets
  `RESTIC_REPOSITORY=sftp:suzumail-backup@<umidori-link-ip>:/srv/suzumail-restic`
  and `RESTIC_PASSWORD_FILE` (mode 600). Repository contents are
  encrypted by restic; the mail host holds no archive copy.
- **Qualified** = landed AND integrity-checked AND ours AND
  the qualification itself persisted offsite. A snapshot counts
  as a recovery point only when (a) it carries the tags
  `suzumail` + `instance-<instance-id>` (the id is persisted in
  `state/instance-id` on first use), (b) the run's `restic
  check` has PASSED, (c) that pass is recorded in
  `state/verified-points.json` (`lib/restic-points.sh`), and
  (d) the registration is OFFSITE_QUALIFIED: the registry entry
  has been persisted offsite in a registry snapshot. A passed
  check alone makes the entry LOCAL_VERIFIED, which does NOT
  count — if the offsite registry sync fails, the backup run
  fails visibly and the point stays invisible to RPO and to
  `restore.sh latest` until a successful sync promotes it
  (RUNBOOK §2). The registration happens after the check, never
  before: a snapshot whose check failed exists in the
  repository but is invisible to RPO and to `restore.sh latest`.
- **RPO** is measured, never scheduled: `backup.sh check` reads
  the newest QUALIFIED point (registry ∩ repository ∩ tags),
  compares its age with 21600s, writes
  `state/backup/backup-status.json`, and on breach appends to
  `state/backup/rpo-violations.log` and exits 2.

## Cadence derivation (start period ≠ RPO)

Measured on the P0 test stack (25.4GB / 100k messages): one full
stop-write cycle takes ~3 minutes end to end, restic write to the
offsite repository included at LAN/link speed. Budgeting a
pessimistic 30 minutes per attempt (slow link, retries) and one
full failed attempt before a successful retry, a **2-hour start
period** bounds the newest-point age at ≈ 2h + 0.5h ≪ 6h with
>2× margin. If the link or host degrades beyond the budget, the
check — not the schedule — detects it and records a violation.

```cron
7 */2 * * *   cd /srv/suzumail/deploy && ./backup/backup.sh run --type incremental >> backup.log 2>&1
30 2 * * *    cd /srv/suzumail/deploy && ./backup/backup.sh run --type daily >> backup.log 2>&1
*/30 * * * *  cd /srv/suzumail/deploy && ./backup/backup.sh check >> backup.log 2>&1
```

The daily run is at 02:30 to stay clear of the 04:00 blob-purge
window (SPEC: daily full backup avoids the purge window). The
daily run on the 1st of the month is additionally tagged
`monthly`. Daily runs verify with `restic check
--read-data-subset 5%`; incremental runs run a metadata `check`.
A full `restic check --read-data` belongs to the quarterly
restore drill (RUNBOOK §2).

## Retention & capacity

`restic forget --keep-within 48h --keep-daily 30 --keep-monthly 3
--prune` after every successful run: all points for 48h (the
2-hour increments), daily points for 30 days, monthly points for
3 months — the frozen retention, verbatim.

Capacity: the old layout needed 28 × 25.4GB ≈ 711GB of full tars
at the reference scale — more than the 200GB host. With dedup,
the repository holds one copy of each unique chunk: at the
reference scale the second snapshot of an unchanged tree adds
≈0, and daily churn at personal scale (1–5 accounts) is orders of
magnitude below the data set. `backup.sh check` also compares
repository size with `BACKUP_BUDGET_BYTES` (default 80 GiB for
the 200GB host class — the rest is mail data, system and upgrade
headroom) and reports `repo_budget_ok: false` + exit 3 when over.

## Failure semantics

backup / upgrade share the ops lock (`lib/ops.sh`) and refuse
to run concurrently against the same data directory; an
unresolved upgrade scene additionally blocks backup entirely
(the upgrade-in-progress marker, exit 76 — RUNBOOK §3). Any
abnormal exit of `backup.sh run` — command failure under
`set -e`, the ERR trap, or the `BACKUP_FAIL_AT` drill hook —
runs one recovery path. Recovery responsibility is registered
BEFORE the side effect (`gate_attempted` / `stop_attempted`
are set before the gate call / compose stop, not after they
succeed), and cleanup is driven by actual state: services are
brought back up idempotently (including a partially-stopped
set) and the gate is reopened whenever a hold is in force.
Drill stages: `gate`, `gate-probe` (milter stop succeeds, the
verification probe fails — the partial-success case),
`stop`, `stop-partial` (first service stops, then compose
errors), `snapshot`, `check`, `restart`, `forget`.

While the gate is closed, the gate hold (authoritative on the
scan host — see RUNBOOK §0) tells the ClamAV watchdog not to
restart the milter; the watchdog keeps monitoring and reports
`condition: gate_hold`.

## Restore

See `../restore/restore.sh` — restores a snapshot id (or
`latest`) into a forced-empty target, on an outbound-isolated
scratch network, with the extended verification suite.
