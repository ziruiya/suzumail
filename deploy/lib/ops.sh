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

ops_lock_acquire() {
  # $1 = tool name (backup|upgrade|restore). Non-blocking: a second
  # ops tool is an operator error, not something to queue silently.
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
