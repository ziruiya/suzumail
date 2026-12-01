#!/usr/bin/env bash
# SuzuMail shared operations coordination (sourced by backup.sh,
# upgrade.sh, restore.sh and lib/gate.sh).
#
# Two coordination primitives live here:
#
# 1. The ops lock — backup, upgrade and production restore operate on
#    the same production data directory and must never run
#    concurrently (GPT P2 review, P2-03-R1 closing condition). The
#    lock is an flock(2) on $SUZUMAIL_HOME/state/ops.lock; a sidecar
#    JSON records who holds it so a refused run can say why. The lock
#    is released automatically when the holding process exits (fd
#    semantics), so a killed tool can never wedge the others.
#
# 2. The gate hold — while a stop-write window is open (backup or
#    upgrade), the AV milter is stopped on purpose. The ClamAV
#    watchdog would normally restart a stopped milter; the gate hold
#    file tells it "this stop is deliberate, do not touch the milter"
#    (the watchdog keeps monitoring and heartbeating, and reports
#    gate_hold in av-state.json). The hold is set by gate.sh and
#    cleared when the gate reopens. A stale hold (holder process
#    dead) is reported by ops_hold_status but never silently cleared
#    by the watchdog — clearing is an operator action (RUNBOOK).
#
# Environment:
#   SUZUMAIL_HOME   deploy root (required by callers before sourcing)

: "${SUZUMAIL_HOME:?SUZUMAIL_HOME must be set before sourcing ops.sh}"
OPS_STATE_DIR="$SUZUMAIL_HOME/state"
OPS_LOCK_FILE="$OPS_STATE_DIR/ops.lock"
OPS_LOCK_INFO="$OPS_STATE_DIR/ops.lock.json"
GATE_HOLD_FILE="$OPS_STATE_DIR/av/gate-hold.json"
UPGRADE_MARKER="$OPS_STATE_DIR/upgrade-in-progress.json"

# --- Unfinished-upgrade scene protection (GPT P2 review round 2,
# P2-05-R1-R1) -----------------------------------------------------
# The ops lock is fd-based: when an upgrade process dies, the lock
# frees itself. That must NOT make the scene enterable: an upgrade
# that ended abnormally (isolation held, rollback pending, commit
# state unclear) leaves a persistent marker, and every ops tool
# refuses to start until the run is resolved (committed /
# rolled-back / manual incident closed). The marker is only
# cleared by the owning run reaching a terminal phase, or by
# upgrade.sh recover for that same run. A marker whose run already
# reached a terminal phase is stale by construction (the clearer
# died between phase write and marker removal) and is removed
# with a log line — that is the ONLY automatic clear.

ops_upgrade_marker_set() {
  # $1 = run_id, $2 = tool (default upgrade)
  mkdir -p "$OPS_STATE_DIR"
  printf '{"run_id": "%s", "tool": "%s", "pid": %s, "since": "%s", "host": "%s"}\n' \
    "$1" "${2:-upgrade}" "$$" "$(date +%Y-%m-%dT%H:%M:%S%z)" "$(hostname)" \
    > "$UPGRADE_MARKER"
  echo "[ops] upgrade-in-progress marker set for run $1"
}

ops_upgrade_marker_clear() {
  # $1 = run_id (clears only when the marker names this run)
  [ -f "$UPGRADE_MARKER" ] || return 0
  if [ -z "${1:-}" ] || grep -q "\"run_id\": \"$1\"" "$UPGRADE_MARKER"; then
    rm -f "$UPGRADE_MARKER"
    echo "[ops] upgrade-in-progress marker cleared (run ${1:-any})"
  fi
}

ops_upgrade_scene_blocked() {
  # $1 = tool, $2 = run_id (optional). Returns 0 (and explains) when
  # an unfinished upgrade blocks this tool; 1 when the way is clear.
  [ -f "$UPGRADE_MARKER" ] || return 1
  local mrun phase st
  mrun="$(python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("run_id",""))
except Exception: print("")' "$UPGRADE_MARKER" 2>/dev/null || echo "")"
  # The owning run's recover is the one legitimate re-entry.
  if [ "$1" = "upgrade" ] && [ -n "${2:-}" ] && [ "$2" = "$mrun" ]; then
    return 1
  fi
  phase=""
  st="$SUZUMAIL_HOME/.upgrade/$mrun/state.json"
  [ -n "$mrun" ] && [ -f "$st" ] && phase="$(python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("phase",""))
except Exception: print("")' "$st" 2>/dev/null || echo "")"
  case "$phase" in
    committed|rolled-back)
      echo "[ops] clearing stale upgrade marker: run $mrun already reached terminal phase $phase"
      rm -f "$UPGRADE_MARKER"
      return 1 ;;
  esac
  echo "[ops] REFUSED: unfinished upgrade run ${mrun:-unknown} (phase: ${phase:-unknown}) owns this data directory." >&2
  echo "[ops] Resolve it first: upgrade.sh recover ${mrun:-RUN_ID} (see RUNBOOK.md section 3). No other ops tool may enter the scene." >&2
  return 0
}

ops_lock_acquire() {
  # $1 = tool name (backup|upgrade|restore), $2 = run_id (upgrade
  # recover passes its run id so it can re-enter its own scene).
  # Non-blocking: a second ops tool is an operator error, not
  # something to queue silently.
  if ops_upgrade_scene_blocked "$1" "${2:-}"; then
    return 76
  fi
  mkdir -p "$OPS_STATE_DIR"
  exec 9>"$OPS_LOCK_FILE"
  if ! flock -n 9; then
    local holder="unknown"
    [ -f "$OPS_LOCK_INFO" ] && holder="$(cat "$OPS_LOCK_INFO")"
    echo "[ops] REFUSED: another ops tool holds the lock: $holder" >&2
    return 75
  fi
  printf '{"tool": "%s", "pid": %s, "since": "%s", "host": "%s"}\n' \
    "$1" "$$" "$(date +%Y-%m-%dT%H:%M:%S%z)" "$(hostname)" > "$OPS_LOCK_INFO"
  echo "[ops] lock acquired by $1 (pid $$)"
}

ops_lock_release() {
  rm -f "$OPS_LOCK_INFO"
  flock -u 9 2>/dev/null || true
  exec 9>&- 2>/dev/null || true
}

gate_hold_set() {
  # $1 = holder tool, $2 = reason
  mkdir -p "$(dirname "$GATE_HOLD_FILE")"
  printf '{"held": true, "held_by": "%s", "pid": %s, "since": "%s", "reason": "%s"}\n' \
    "$1" "$$" "$(date +%Y-%m-%dT%H:%M:%S%z)" "${2:-stop-write window}" \
    > "$GATE_HOLD_FILE"
  echo "[ops] gate hold set by $1"
}

gate_hold_clear() {
  rm -f "$GATE_HOLD_FILE"
  echo "[ops] gate hold cleared"
}

gate_hold_active() {
  [ -f "$GATE_HOLD_FILE" ]
}
