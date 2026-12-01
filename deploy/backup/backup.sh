#!/usr/bin/env bash
# SuzuMail backup — 定版 (frozen-spec production form, P2 rework).
#
# Lifecycle contract (SPEC v0.3 section 3, M-18, as corrected in
# spec-diff-r2/r3 — this is the contract GPT's P2 review found the
# previous tar implementation in breach of):
#
#   RPO <= 6h, computed from the newest QUALIFIED recovery point
#   (lib/restic-points.sh: integrity-checked via restic check,
#   tagged for THIS instance, recorded in the verified-points
#   registry AND that registration persisted offsite —
#   OFFSITE_QUALIFIED, not merely LOCAL_VERIFIED — still present
#   in the repository) — not from a cron
#   schedule, and never from a snapshot whose check has not passed
#   (GPT P2 review round 2, P2-03-R1-R1: an unchecked snapshot
#   used to count toward RPO). The start period is derived from
#   the measured cycle time with margin (see backup/README.md):
#   full stop-write cycle at the 25GB reference scale measured
#   ~3 min, so increments start every 2h; even a failed run plus
#   one retry keeps the newest qualified point far inside 6h.
#   `backup.sh check` measures the ACTUAL newest-qualified-point
#   age and records a violation when it exceeds 6h — the schedule
#   is never the evidence.
#
#   Every run produces a complete, independently restorable,
#   consistent recovery point (stop-write window, below). Daily
#   runs are tagged `daily` (the daily consistent full backup;
#   avoid the 04:00 blob-purge window — cron at 02:30, README);
#   the daily run on the 1st is additionally tagged `monthly`.
#
#   Retention (restic forget, applied after every successful run):
#   keep everything 48h, daily points 30 days, monthly points
#   3 months. Storage is restic's content-defined dedup + encryption:
#   unchanged blobs/SST files are stored once, so 30 daily points
#   cost roughly one data set plus daily churn — the previous
#   28-full-tar layout (~711GB at the 25GB reference scale) is gone.
#   A capacity guard (BACKUP_BUDGET_BYTES) reports in the status
#   file when the repository outgrows its host budget.
#
#   Offsite: the restic repository itself lives offsite (UMIDORI,
#   reached over the private link via sftp in production —
#   RESTIC_REPOSITORY=sftp:...). A snapshot only counts once it is
#   in the repository, i.e. landed AND encrypted. Local host keeps
#   no second copy of the archive.
#
# Consistency mechanism (unchanged frozen determination,
# p0-determinations-draft.md section 1 — "明确停写窗口"):
#   1. close the write gate (SMTP DATA -> genuine 451 via the AV
#      milter stop; see lib/gate.sh), set the gate hold so the
#      watchdog does not fight the window;
#   2. stop the services -> stopped-state tree is consistent by
#      construction (RocksDB + blob store at rest);
#   3. restic backup of data / config / keys (blob store is
#      co-located inside stalwart/data with the filesystem store);
#   4. restart, reopen the gate, verify by SMTP probe;
#   5. integrity: restic check (metadata every run; read-data
#      subset on daily runs), then retention.
#
# Failure semantics: ANY abnormal exit — set -e command failure,
# ERR trap, explicit fail() — runs the same recovery: attempt
# service restart + gate reopen if this run attempted them, record
# the failed run in the status file, release the ops lock.
# Recovery responsibility is registered BEFORE each side effect
# and the cleanup reads ACTUAL state (services up? gate hold in
# force?), so partial successes — milter stopped but probe failed,
# one service stopped then compose errored — are recovered too
# (P2-03-R1-R1 item B). There is no path that leaves services
# stopped or the gate closed silently. BACKUP_FAIL_AT=<stage> is
# a drill hook that forces a failure at a named stage so the
# recovery path itself is testable (stages: gate, gate-probe,
# stop, stop-partial, snapshot, check, restart, forget).
#
# Mutual exclusion: backup / upgrade / production restore share the
# ops lock (lib/ops.sh) — they never touch the data directory
# concurrently.
#
# Usage:
#   ./backup.sh run [--type incremental|daily]   (default: auto —
#                       daily when BACKUP_TYPE=daily or first run
#                       after 02:00 local, else incremental)
#   ./backup.sh check   RPO/capacity monitor; writes
#                       state/backup/backup-status.json; exit 2 and
#                       a violation record when RPO is breached
# Environment:
#   SUZUMAIL_HOME        deploy root (default: parent of deploy/)
#   RESTIC_REPOSITORY    offsite repository (required for run)
#   RESTIC_PASSWORD_FILE file with the repository password (600)
#   SERVICES             compose services to stop
#                        (default: "stalwart bulwark storage-scanner")
#   DRAIN_SECONDS        gate-close -> stop grace (default: 10)
#   BACKUP_BUDGET_BYTES  repository size budget for this host
#                        (default: 80 GiB on the 200GB host class)
#   GATE_PROBE=0         skip SMTP probes (NOT recommended)
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
export SUZUMAIL_HOME
cd "$SUZUMAIL_HOME"
SERVICES="${SERVICES:-stalwart bulwark storage-scanner}"
DRAIN_SECONDS="${DRAIN_SECONDS:-10}"
RPO_LIMIT_S="${RPO_LIMIT_S:-21600}"
BACKUP_BUDGET_BYTES="${BACKUP_BUDGET_BYTES:-85899345920}"
STATUS_DIR="$SUZUMAIL_HOME/state/backup"
STATUS_FILE="$STATUS_DIR/backup-status.json"
VIOLATIONS_FILE="$STATUS_DIR/rpo-violations.log"
export GATE_LOG="${GATE_LOG:-$SUZUMAIL_HOME/backup.log}"
# shellcheck source=../lib/ops.sh
source "$SCRIPT_DIR/../lib/ops.sh"
# shellcheck source=../lib/gate.sh
source "$SCRIPT_DIR/../lib/gate.sh"
# shellcheck source=../lib/restic-points.sh
source "$SCRIPT_DIR/../lib/restic-points.sh"

restic_cmd() {
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$SUZUMAIL_HOME/.restic-password}" \
    restic -r "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY not set}" "$@"
}

write_status() {
  # $1 = JSON object with run/check facts; merged with live repo facts
  mkdir -p "$STATUS_DIR"
  python3 - "$STATUS_FILE" "$1" <<'PYEOF'
import json, sys
path, facts = sys.argv[1], json.loads(sys.argv[2])
try: st = json.load(open(path))
except Exception: st = {}
st.update(facts)
json.dump(st, open(path, "w"), indent=1)
PYEOF
}

cmd_check() {
  mkdir -p "$STATUS_DIR"
  local newest newest_epoch newest_id now age ok repo_bytes budget_ok
  # Self-healing first: a registration left LOCAL_VERIFIED by a
  # failed registry sync is promoted to OFFSITE_QUALIFIED as
  # soon as the repository is reachable again — BEFORE RPO is
  # judged, so a recovered sync takes effect in this very check
  # (P2-03-R1-R1-R1-R1). A failed attempt stays visible via
  # state/registry-sync.json + stderr, and RPO below simply does
  # not advance — the `|| true` guards only this monitor's exit
  # semantics, never the fact.
  points_registry_promote_pending || true
  # RPO is measured from the newest QUALIFIED point only
  # (lib/restic-points.sh): integrity-checked, this instance's,
  # still in the repository. An unchecked or foreign snapshot is
  # invisible here by construction (P2-03-R1-R1).
  local qp
  qp="$(newest_qualified_point)"
  if [ -n "$qp" ]; then
    newest_epoch="${qp%% *}"
    newest_id="${qp#* }"
    newest="$(date -d "@$newest_epoch" +%Y-%m-%dT%H:%M:%S%z)"
  else
    newest=""; newest_epoch=""; newest_id=""
    age=-1
  fi
  now="$(date +%s)"
  [ -n "$newest_epoch" ] && age=$(( now - newest_epoch ))
  ok=true
  { [ "$age" -ge 0 ] && [ "$age" -le "$RPO_LIMIT_S" ]; } || ok=false
  repo_bytes="$(restic_cmd stats --mode raw-data --json 2>/dev/null \
    | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["total_size"])
except Exception: print(-1)')"
  budget_ok=true
  { [ "$repo_bytes" -ge 0 ] && [ "$repo_bytes" -le "$BACKUP_BUDGET_BYTES" ]; } \
    || budget_ok=false
  write_status "{\"checked_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\", \"newest_point_at\": \"$newest\", \"newest_point_id\": \"$newest_id\", \"newest_point_age_s\": $age, \"rpo_limit_s\": $RPO_LIMIT_S, \"rpo_ok\": $ok, \"repo_bytes\": $repo_bytes, \"repo_budget_bytes\": $BACKUP_BUDGET_BYTES, \"repo_budget_ok\": $budget_ok}"
  echo "[backup-check] newest QUALIFIED point: ${newest:-NONE} (age ${age}s, limit ${RPO_LIMIT_S}s) rpo_ok=$ok repo=${repo_bytes}B budget_ok=$budget_ok"
  if [ "$ok" != "true" ]; then
    echo "$(date +%Y-%m-%dT%H:%M:%S%z) RPO VIOLATION: newest landed recovery point age=${age}s exceeds ${RPO_LIMIT_S}s" \
      >> "$VIOLATIONS_FILE"
    write_status "{\"last_violation_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\"}"
    echo "[backup-check] violation recorded in $VIOLATIONS_FILE" >&2
    exit 2
  fi
  [ "$budget_ok" = "true" ] || { echo "[backup-check] WARNING: repository over budget" >&2; exit 3; }
}

# ---------------------------------------------------------------------------
cmd_run() {
  local btype="${BACKUP_TYPE:-auto}"
  [ "${1:-}" = "--type" ] && btype="${2:-auto}"
  if [ "$btype" = "auto" ]; then
    if [ "$(date +%H)" -ge 2 ] && [ ! -f "$STATUS_DIR/.daily-done-$(date +%F)" ]; then
      btype=daily
    else
      btype=incremental
    fi
  fi
  ops_lock_acquire backup
  mkdir -p "$STATUS_DIR"

  local gate_closed=0 stopped=0 snap_id=""
  # Recovery responsibility is registered BEFORE the side effect
  # it covers (GPT P2 review round 2, P2-03-R1-R1 item B): the old
  # code set gate_closed/stopped only AFTER the gate/stop call had
  # fully succeeded, so a PARTIAL success (milter stopped but the
  # probe failed; one service stopped and compose then errored)
  # left the flags at 0 and the abnormal-exit cleanup skipped the
  # very recovery that was needed. Cleanup below is therefore
  # driven by ACTUAL state (services not Up, gate hold in force),
  # with the attempted-flags only deciding whether to look.
  local gate_attempted=0 stop_attempted=0
  on_exit() {
    local rc=$?
    if [ $rc -ne 0 ]; then
      echo "[backup] abnormal exit (rc=$rc): recovering services/gate" >&2
      write_status "{\"last_run_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\", \"last_run_type\": \"$btype\", \"last_run_result\": \"failed\", \"last_run_snapshot\": \"$snap_id\"}" || true
      if [ "$stop_attempted" = "1" ] || [ "$gate_attempted" = "1" ]; then
        # Idempotent: brings up whatever is not running, including
        # a partially-stopped set.
        docker compose up -d $SERVICES >/dev/null 2>&1 || true
        sleep 5
      fi
      if [ "$gate_attempted" = "1" ] && gate_hold_active; then
        # A hold in force means the milter may be stopped on our
        # behalf: reopen the gate (starts the milter, clears the
        # hold local + remote, probes for 250).
        GATE_HOLDER=backup gate_tempfail_off >/dev/null 2>&1 || true
      fi
    fi
    ops_lock_release || true
    exit $rc
  }
  trap on_exit EXIT
  trap 'echo "[backup] ERR at line $LINENO" >&2' ERR
  maybe_fail() { [ "${BACKUP_FAIL_AT:-}" = "$1" ] && { echo "[backup] injected failure at stage: $1" >&2; return 1; }; return 0; }

  echo "[backup] run starting (type=$btype) in $SUZUMAIL_HOME"
  restic_cmd snapshots >/dev/null 2>&1 \
    || restic_cmd init >/dev/null \
    || { echo "[backup] repository unreachable and init failed" >&2; exit 1; }

  # --- 1. close the write gate -------------------------------------
  GATE_CLOSED_AT="$(date +%Y-%m-%dT%H:%M:%S%z)"
  gate_attempted=1
  if [ "${BACKUP_FAIL_AT:-}" = "gate-probe" ]; then
    # Drill: the milter stop SUCCEEDS but the verification probe
    # fails (partial success, overall failure — P2-03-R1-R1 B).
    GATE_FAIL_MODE=probe GATE_HOLDER=backup gate_tempfail_on || exit 1
  elif [ "${GATE_PROBE:-1}" = "1" ]; then
    GATE_HOLDER=backup gate_tempfail_on || exit 1
  else
    gate_log "backup: gate probes disabled by GATE_PROBE=0 (unverified gate)"
    GATE_HOLDER=backup gate_hold_set backup "probes disabled" || true
  fi
  gate_closed=1
  maybe_fail gate || exit 1
  echo "[backup] gate closed at $GATE_CLOSED_AT; draining ${DRAIN_SECONDS}s"
  sleep "$DRAIN_SECONDS"

  # --- 2. stop services ---------------------------------------------
  stop_attempted=1
  if [ "${BACKUP_FAIL_AT:-}" = "stop-partial" ]; then
    # Drill: the first service stops, then compose errors out
    # (partial success, overall failure — P2-03-R1-R1 B).
    docker compose stop ${SERVICES%% *} >/dev/null 2>&1 || true
    echo "[backup] injected failure at stage: stop-partial (only ${SERVICES%% *} stopped)" >&2
    exit 1
  fi
  docker compose stop $SERVICES || exit 1
  stopped=1
  maybe_fail stop || exit 1

  # --- 3. restic snapshot of the stopped tree ------------------------
  local tags=(--tag suzumail --tag "$btype" --tag "instance-$(ops_instance_id)")
  [ "$btype" = "daily" ] && [ "$(date +%d)" = "01" ] && tags+=(--tag monthly)
  local paths=(stalwart/data stalwart/etc docker-compose.yml)
  [ -d bulwark/data ] && paths+=(bulwark/data)
  [ -f storage-scanner.json ] && paths+=(storage-scanner.json)
  [ -f clamav/clamav-milter.conf ] && paths+=(clamav/clamav-milter.conf)
  [ -d state ] && paths+=(state)
  [ -d keys ] && paths+=(keys)
  [ -f .env ] && paths+=(.env)
  snap_id="$(restic_cmd backup "${tags[@]}" \
      --exclude '**/state/backup' --exclude '**/state/ops.lock*' \
      --json "${paths[@]}" \
    | python3 -c 'import json,sys
for line in sys.stdin:
    try:
        m = json.loads(line)
    except Exception:
        continue
    if m.get("message_type") == "summary":
        print(m["snapshot_id"]); break
')" || exit 1
  [ -n "$snap_id" ] || { echo "[backup] restic returned no snapshot id" >&2; exit 1; }
  maybe_fail snapshot || exit 1
  echo "[backup] snapshot landed offsite: $snap_id (type=$btype)"

  # --- 4. restart + reopen gate --------------------------------------
  docker compose up -d $SERVICES || exit 1
  stopped=0
  for i in $(seq 1 24); do
    docker compose ps stalwart --format '{{.Status}}' 2>/dev/null | grep -qi 'up' && break
    sleep 5
  done
  sleep 5
  maybe_fail restart || exit 1
  if [ "${GATE_PROBE:-1}" = "1" ]; then
    GATE_HOLDER=backup gate_tempfail_off || exit 1
  else
    gate_hold_clear || true
  fi
  gate_closed=0
  echo "[backup] services restarted, gate open"

  # --- 5. integrity + retention ---------------------------------------
  if [ "$btype" = "daily" ]; then
    restic_cmd check --read-data-subset 5% || exit 1
  else
    restic_cmd check || exit 1
  fi
  maybe_fail check || exit 1
  # The snapshot becomes a QUALIFIED recovery point only now —
  # after its integrity check has passed AND that qualification
  # has been persisted offsite (lib/restic-points.sh two-state
  # rule). Before this line it exists in the repository but
  # counts for nothing: not for RPO, not for restore's `latest`.
  # If the offsite registry sync fails, mark_snapshot_verified
  # returns nonzero and this run FAILS VISIBLY (status records
  # it, the trap's abnormal-exit path runs): the snapshot stays
  # LOCAL_VERIFIED and is promoted by the next successful sync.
  if [ "$btype" = "daily" ]; then
    mark_snapshot_verified "$snap_id" "check --read-data-subset 5%" \
      || { echo "[backup] FAILED: snapshot $snap_id could not be OFFSITE-QUALIFIED (registry sync); it does not count toward RPO" >&2; exit 1; }
  else
    mark_snapshot_verified "$snap_id" "check" \
      || { echo "[backup] FAILED: snapshot $snap_id could not be OFFSITE-QUALIFIED (registry sync); it does not count toward RPO" >&2; exit 1; }
  fi
  restic_cmd forget --keep-within 48h --keep-daily 30 --keep-monthly 3 \
    --prune || exit 1
  maybe_fail forget || exit 1

  [ "$btype" = "daily" ] && touch "$STATUS_DIR/.daily-done-$(date +%F)"
  write_status "{\"last_run_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\", \"last_run_type\": \"$btype\", \"last_run_result\": \"ok\", \"last_run_snapshot\": \"$snap_id\"}"
  trap - EXIT
  ops_lock_release
  echo "[backup] done: snapshot $snap_id"
  cmd_check || true
}

case "${1:-}" in
  run)   shift; cmd_run "$@" ;;
  check) cmd_check ;;
  *) echo "usage: backup.sh run [--type incremental|daily] | check" >&2; exit 64 ;;
esac
