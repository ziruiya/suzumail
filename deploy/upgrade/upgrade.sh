#!/usr/bin/env bash
# SuzuMail upgrade — 定版 (p0-determinations-draft.md section 1, the
# frozen "明确停写窗口" flow). The commit point and the rollback gate
# below are HARDCODED semantics of the frozen spec, not options:
#
#   precheck -> close write gate (451 tempfail, then stop)
#            -> stopped-state snapshot (data/blob/config/keys)
#            -> swap image (compose override, base file untouched)
#            -> restart the AV milter, then isolated verification
#               (test accounts / test mail ONLY; the stack is fully
#               functional but network-isolated — in production the
#               host firewall keeps the public ports closed during
#               this phase, on the test stack every binding is
#               localhost/container-only)
#            -> COMMIT POINT = reopening the write gate.
#   * Any failure BEFORE the commit point: full-directory restore of
#     the snapshot, old image back, verify, reopen gate. Because the
#     gate was closed first, the pre-upgrade state is restored exactly
#     and no production mail can be lost.
#   * AFTER the commit point, unconditional rollback to the old
#     snapshot is FORBIDDEN (it would destroy mail accepted since).
#     `upgrade.sh rollback` checks the run state and refuses. Post-
#     commit problems are forward-fix only, or an incident procedure
#     with a fresh gate + incremental reconciliation (RUNBOOK.md).
#
# Usage:
#   TARGET_IMAGE=stalwartlabs/stalwart@sha256:<digest> ./upgrade.sh run
#   ./upgrade.sh rollback RUN_ID     (refused after the commit point)
#   ./upgrade.sh status [RUN_ID]
# Environment: SUZUMAIL_HOME, BACKUP_ROOT, DRAIN_SECONDS, SERVICES,
#   GATE_PROBE, VERIFY_CMD (default: python3 upgrade/verify_isolated.py),
#   UPGRADE_FAIL_AT=verify (drill hook forcing verification failure).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$SUZUMAIL_HOME"
SERVICES="${SERVICES:-stalwart bulwark storage-scanner}"
DRAIN_SECONDS="${DRAIN_SECONDS:-10}"
RUNS_DIR="$SUZUMAIL_HOME/.upgrade"
mkdir -p "$RUNS_DIR"
export GATE_LOG="${GATE_LOG:-$SUZUMAIL_HOME/upgrade.log}"
# shellcheck source=../lib/gate.sh
source "$SCRIPT_DIR/../lib/gate.sh"

cmd="${1:-}"
case "$cmd" in

run)
  TARGET_IMAGE="${TARGET_IMAGE:?set TARGET_IMAGE=<repo>@sha256:<digest>}"
  RUN_ID="$(date +%Y%m%d-%H%M%S)"
  RUN_DIR="$RUNS_DIR/$RUN_ID"; mkdir -p "$RUN_DIR"
  STATE="$RUN_DIR/state.json"
  set_phase() {
    python3 - "$STATE" "$1" "${2:-}" <<'PYEOF'
import json, sys, time
path, phase, extra = sys.argv[1], sys.argv[2], sys.argv[3]
try: st = json.load(open(path))
except Exception: st = {}
st["phase"] = phase
st.setdefault("history", []).append({"phase": phase, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
if extra: st.update(json.loads(extra))
json.dump(st, open(path, "w"), indent=1)
PYEOF
  }
  echo "[upgrade] run $RUN_ID target=$TARGET_IMAGE"

  # --- 1. precheck ---------------------------------------------------------
  CURRENT_IMAGE="$(docker compose images -q stalwart 2>/dev/null || true)"
  DATA_BYTES=$(du -sb stalwart/data | cut -f1)
  FREE_BYTES=$(df --output=avail -B1 . | tail -1 | tr -d ' ')
  [ "$FREE_BYTES" -ge $(( DATA_BYTES * 12 / 10 )) ] \
    || { echo "[upgrade] precheck FAILED: disk space" >&2; exit 1; }
  docker pull "$TARGET_IMAGE" >/dev/null \
    || { echo "[upgrade] precheck FAILED: cannot pull target image" >&2; exit 1; }
  set_phase precheck "{\"run_id\": \"$RUN_ID\", \"from_image\": \"$CURRENT_IMAGE\", \"target_image\": \"$TARGET_IMAGE\"}"
  echo "[upgrade] precheck ok (from=$CURRENT_IMAGE)"

  rollback_and_exit() {
    echo "[upgrade] FAILURE before commit point -> rolling back" >&2
    set_phase rolling-back
    docker compose -f docker-compose.yml -f "$RUN_DIR/override.yml" down >/dev/null 2>&1 || docker compose stop $SERVICES || true
    rm -f "$RUN_DIR/override.yml"
    # full-directory restore of the pre-upgrade snapshot
    tar -xf "$SNAP_DIR/data.tar"   -C "$SUZUMAIL_HOME"
    tar -xf "$SNAP_DIR/config.tar" -C "$SUZUMAIL_HOME"
    [ -f "$SNAP_DIR/keys.tar" ] && tar -xf "$SNAP_DIR/keys.tar" -C "$SUZUMAIL_HOME"
    docker compose up -d $SERVICES
    sleep 10
    if [ "${GATE_PROBE:-1}" = "1" ]; then gate_tempfail_off || true; fi
    set_phase rolled-back
    echo "[upgrade] rolled back to pre-upgrade snapshot $SNAP_ID; gate reopened" >&2
    exit 3
  }

  # --- 2. close the write gate ---------------------------------------------
  GATE_CLOSED_AT="$(date +%Y-%m-%dT%H:%M:%S%z)"
  if [ "${GATE_PROBE:-1}" = "1" ]; then
    gate_tempfail_on || { echo "[upgrade] gate close failed; aborting before any change" >&2; exit 1; }
  fi
  echo "[upgrade] gate closed at $GATE_CLOSED_AT; draining ${DRAIN_SECONDS}s"
  sleep "$DRAIN_SECONDS"
  docker compose stop $SERVICES
  set_phase gated "{\"gate_closed_at\": \"$GATE_CLOSED_AT\"}"

  # --- 3. stopped-state snapshot (same pieces as backup.sh) ------------------
  SNAP_ID="$RUN_ID-pre-upgrade"
  SNAP_DIR="${BACKUP_ROOT:-$SUZUMAIL_HOME/snapshots}/$SNAP_ID"
  mkdir -p "$SNAP_DIR"
  tar -cf "$SNAP_DIR/data.tar"   -C "$SUZUMAIL_HOME" stalwart/data
  CFG_MEMBERS="stalwart/etc docker-compose.yml"
  [ -d bulwark/data ] && CFG_MEMBERS="$CFG_MEMBERS bulwark/data"
  [ -f storage-scanner.json ] && CFG_MEMBERS="$CFG_MEMBERS storage-scanner.json"
  [ -f clamav/clamav-milter.conf ] && CFG_MEMBERS="$CFG_MEMBERS clamav/clamav-milter.conf"
  [ -d state ] && CFG_MEMBERS="$CFG_MEMBERS state"
  # shellcheck disable=SC2086
  tar -cf "$SNAP_DIR/config.tar" -C "$SUZUMAIL_HOME" $CFG_MEMBERS
  KEY_MEMBERS=""
  for m in keys .env; do [ -e "$m" ] && KEY_MEMBERS="$KEY_MEMBERS $m"; done
  if [ -n "$KEY_MEMBERS" ]; then
    # shellcheck disable=SC2086
    tar -cf "$SNAP_DIR/keys.tar" -C "$SUZUMAIL_HOME" $KEY_MEMBERS; chmod 600 "$SNAP_DIR/keys.tar"
  else
    echo "no host-side key material present" > "$SNAP_DIR/keys.ABSENT"
  fi
  ( cd "$SNAP_DIR" && sha256sum data.tar config.tar $( [ -f keys.tar ] && echo keys.tar ) > SHA256SUMS \
      && sha256sum -c SHA256SUMS ) || { echo "[upgrade] snapshot checksum FAILED" >&2; exit 1; }
  set_phase snapshot "{\"snapshot\": \"$SNAP_DIR\"}"
  echo "[upgrade] snapshot ok: $SNAP_DIR"

  # --- 4. swap image via compose override -------------------------------------
  cat > "$RUN_DIR/override.yml" <<EOF
services:
  stalwart:
    image: $TARGET_IMAGE
EOF
  docker compose -f docker-compose.yml -f "$RUN_DIR/override.yml" up -d $SERVICES \
    || rollback_and_exit
  set_phase swapped
  for i in $(seq 1 36); do
    curl -sk -o /dev/null "${MGMT_HTTP_URL:-http://127.0.0.1:19080/jmap/session}" 2>/dev/null && break || sleep 5
  done
  # The new version must be FULLY functional for isolated verification
  # (a stopped AV milter would tempfail the verification submission
  # itself — proven in the P2 drill). Bring the milter back now; the
  # deployment stays isolated at the network layer (see header), and
  # the formal gate reopen below remains the commit point.
  gate_milter_start || rollback_and_exit

  # --- 5. isolated verification (test accounts / test mail only) --------------
  VERIFY_CMD="${VERIFY_CMD:-python3 $SCRIPT_DIR/verify_isolated.py}"
  echo "[upgrade] isolated verification: $VERIFY_CMD"
  if $VERIFY_CMD > "$RUN_DIR/verify.json" 2>&1; then
    cat "$RUN_DIR/verify.json"
    set_phase verified
  else
    cat "$RUN_DIR/verify.json" >&2 || true
    rollback_and_exit
  fi

  # --- 6. COMMIT POINT: reopen the write gate ----------------------------------
  # Everything above this line may roll back unconditionally.
  # Everything below it may not. This ordering is the frozen contract.
  if [ "${GATE_PROBE:-1}" = "1" ]; then
    gate_tempfail_off || { echo "[upgrade] COMMIT FAILED at gate reopen; state=verified, manual intervention required" >&2; set_phase commit-failed; exit 2; }
  fi
  set_phase committed "{\"committed_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\"}"
  echo "[upgrade] COMMITTED. run=$RUN_ID snapshot=$SNAP_DIR"
  echo "[upgrade] NOTE: unconditional rollback is now FORBIDDEN (see rollback subcommand)."
  ;;

rollback)
  RUN_ID="${2:?usage: upgrade.sh rollback RUN_ID}"
  STATE="$RUNS_DIR/$RUN_ID/state.json"
  [ -f "$STATE" ] || { echo "no such run: $RUN_ID" >&2; exit 1; }
  PHASE="$(python3 -c "import json;print(json.load(open('$STATE'))['phase'])")"
  if [ "$PHASE" = "committed" ] || [ "$PHASE" = "commit-failed" ]; then
    cat >&2 <<'EOF'
REFUSED: this run has passed the commit point (the write gate was
reopened and the new version has accepted production writes).
Unconditional rollback to the pre-upgrade snapshot would DESTROY mail
accepted since the commit point and is forbidden by the frozen upgrade
contract (p0-determinations-draft.md section 1, item 6).
Forward-fix, or follow the incident procedure in RUNBOOK.md (fresh
write gate + incremental reconciliation before any restore).
EOF
    exit 4
  fi
  echo "run $RUN_ID phase=$PHASE: pre-commit rollback is handled inline by 'run'; no live rollback action needed." >&2
  exit 1
  ;;

status)
  RUN_ID="${2:-$(ls -1t "$RUNS_DIR" 2>/dev/null | head -1)}"
  [ -n "$RUN_ID" ] && cat "$RUNS_DIR/$RUN_ID/state.json"
  ;;

*)
  echo "usage: upgrade.sh run|rollback RUN_ID|status [RUN_ID]" >&2; exit 64;;
esac
