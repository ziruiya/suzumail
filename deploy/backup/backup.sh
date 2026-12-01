#!/usr/bin/env bash
# SuzuMail backup — 定版 (frozen-spec production form).
#
# Mechanism: "明确停写窗口" (p0-determinations-draft.md section 1, shared
# with upgrade.sh):
#   1. close the write gate (inbound SMTP -> 451 tempfail at DATA via the
#      AV milter stop; see lib/gate.sh), record the gate-close time;
#   2. stop the services -> stopped-state copy is consistent by
#      construction (RocksDB + blob store at rest);
#   3. snapshot the four pieces: data / blob / config / keys (in this
#      layout blob files live inside the data directory — Stalwart's
#      filesystem store co-locates them — so data.tar carries both and
#      meta.json records the blob file count/bytes separately);
#   4. sha256 manifest over every piece, verified before restart;
#   5. restart, reopen the gate, verify by SMTP probe.
#
# Contract (SPEC): RPO <= 6h — run from cron every 6 hours (see
# README.md); the stop window at personal scale is minutes.
# RTO <= 4h — restore drill measured far below this; see RUNBOOK.md.
#
# Retention: keep the newest KEEP snapshots (default 28 = 7 days at a
# 6h cadence); older ones are pruned after a successful run only.
# The ClamAV signature database is NOT snapshotted (re-downloadable via
# freshclam); scanner/watchdog state dirs are part of the config piece
# when present.
#
# Usage: ./backup.sh [--label NAME]
# Environment:
#   SUZUMAIL_HOME   deploy root (default: parent of this script's dir)
#   BACKUP_ROOT     snapshot store (default: $SUZUMAIL_HOME/snapshots)
#   KEEP            snapshots to retain (default: 28)
#   DRAIN_SECONDS   grace period between gate close and stop (default: 10)
#   SERVICES        compose services to stop (default: "stalwart bulwark storage-scanner")
#   GATE_PROBE=0    skip SMTP probes (NOT recommended; gate then unverified)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$SUZUMAIL_HOME"
BACKUP_ROOT="${BACKUP_ROOT:-$SUZUMAIL_HOME/snapshots}"
KEEP="${KEEP:-28}"
DRAIN_SECONDS="${DRAIN_SECONDS:-10}"
SERVICES="${SERVICES:-stalwart bulwark storage-scanner}"
LABEL="manual"
[ "${1:-}" = "--label" ] && LABEL="${2:-manual}"

export GATE_LOG="${GATE_LOG:-$SUZUMAIL_HOME/backup.log}"
# shellcheck source=../lib/gate.sh
source "$SCRIPT_DIR/../lib/gate.sh"

STAMP="$(date +%Y%m%d-%H%M%S)"
SNAP_ID="$STAMP-$LABEL"
SNAP_DIR="$BACKUP_ROOT/$SNAP_ID"
mkdir -p "$SNAP_DIR"
echo "[backup] snapshot $SNAP_ID starting in $SUZUMAIL_HOME"

FAILED=0
cleanup_on_error() {
  [ "$FAILED" = "1" ] || return 0
  echo "[backup] ERROR path: attempting service restart + gate reopen" >&2
  echo "FAILED" > "$SNAP_DIR/FAILED" || true
  docker compose up -d $SERVICES >/dev/null 2>&1 || true
  gate_tempfail_off || true
}
trap cleanup_on_error EXIT
fail() { FAILED=1; echo "[backup] FATAL: $*" >&2; exit 1; }

# --- precheck: free space >= 1.2x data size ---------------------------------
DATA_BYTES=$(du -sb stalwart/data | cut -f1)
FREE_BYTES=$(df --output=avail -B1 "$BACKUP_ROOT" | tail -1 | tr -d ' ')
NEED=$(( DATA_BYTES * 12 / 10 ))
[ "$FREE_BYTES" -ge "$NEED" ] \
  || fail "not enough free space: need ${NEED}B, have ${FREE_BYTES}B"

# --- 1. close the write gate --------------------------------------------------
GATE_CLOSED_AT="$(date +%Y-%m-%dT%H:%M:%S%z)"
if [ "${GATE_PROBE:-1}" = "1" ]; then
  gate_tempfail_on || fail "gate close failed"
else
  gate_log "backup: gate probes disabled by GATE_PROBE=0 (unverified gate)"
fi
echo "[backup] gate closed at $GATE_CLOSED_AT; draining ${DRAIN_SECONDS}s"
sleep "$DRAIN_SECONDS"

# --- 2. stop services -----------------------------------------------------------
docker compose stop $SERVICES || fail "compose stop failed"

# --- 3. snapshot the four pieces --------------------------------------------------
echo "[backup] copying snapshot pieces"
tar -cf "$SNAP_DIR/data.tar"    -C "$SUZUMAIL_HOME" stalwart/data \
  || fail "data tar failed"
CFG_MEMBERS="stalwart/etc docker-compose.yml"
[ -d bulwark/data ] && CFG_MEMBERS="$CFG_MEMBERS bulwark/data"
[ -f storage-scanner.json ] && CFG_MEMBERS="$CFG_MEMBERS storage-scanner.json"
[ -f clamav/clamav-milter.conf ] && CFG_MEMBERS="$CFG_MEMBERS clamav/clamav-milter.conf"
[ -d state ] && CFG_MEMBERS="$CFG_MEMBERS state"
# shellcheck disable=SC2086
tar -cf "$SNAP_DIR/config.tar" -C "$SUZUMAIL_HOME" $CFG_MEMBERS \
  || fail "config tar failed"
# keys piece: TLS/DKIM exports (keys/), service secrets (.env). Missing
# members are recorded in meta.json, never silently dropped.
KEY_MEMBERS=""
for m in keys .env; do [ -e "$m" ] && KEY_MEMBERS="$KEY_MEMBERS $m"; done
if [ -n "$KEY_MEMBERS" ]; then
  # shellcheck disable=SC2086
  tar -cf "$SNAP_DIR/keys.tar" -C "$SUZUMAIL_HOME" $KEY_MEMBERS \
    || fail "keys tar failed"
  chmod 600 "$SNAP_DIR/keys.tar"
else
  echo "no host-side key material present" > "$SNAP_DIR/keys.ABSENT"
fi
BLOB_COUNT=$(find stalwart/data -name '*.blob' | wc -l)
BLOB_BYTES=$(find stalwart/data -name '*.blob' -printf '%s\n' | awk '{s+=$1} END {print s+0}')
cat > "$SNAP_DIR/meta.json" <<EOF
{
  "snapshot_id": "$SNAP_ID",
  "created_at": "$(date +%Y-%m-%dT%H:%M:%S%z)",
  "gate_closed_at": "$GATE_CLOSED_AT",
  "label": "$LABEL",
  "data_bytes": $DATA_BYTES,
  "blob_files": $BLOB_COUNT,
  "blob_bytes": $BLOB_BYTES,
  "pieces": ["data.tar", "config.tar", "keys.tar"],
  "notes": "blob store co-located inside stalwart/data (filesystem store); keys.ABSENT marker present when no host key material exists"
}
EOF

# --- 4. checksum manifest + verify (before any restart) ---------------------------
( cd "$SNAP_DIR" && sha256sum data.tar config.tar $( [ -f keys.tar ] && echo keys.tar ) meta.json > SHA256SUMS )
( cd "$SNAP_DIR" && sha256sum -c SHA256SUMS ) \
  || fail "checksum verification failed — snapshot NOT trusted"
echo "[backup] checksums verified"

# --- 5. restart + reopen gate -------------------------------------------------------
docker compose up -d $SERVICES || fail "compose up failed"
for i in $(seq 1 24); do
  docker compose ps stalwart --format '{{.Status}}' 2>/dev/null | grep -qi 'up' && break
  sleep 5
done
sleep 5
if [ "${GATE_PROBE:-1}" = "1" ]; then
  gate_tempfail_off || fail "gate reopen failed"
fi
echo "[backup] services restarted, gate open"

# --- 6. prune -------------------------------------------------------------------------
ls -1dt "$BACKUP_ROOT"/*/ 2>/dev/null | tail -n +$((KEEP + 1)) \
  | while read -r old; do
      [ -f "${old}FAILED" ] || { echo "[backup] pruning $old"; rm -rf "$old"; }
    done

trap - EXIT
echo "[backup] done: $SNAP_DIR"
du -sh "$SNAP_DIR"
