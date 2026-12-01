#!/usr/bin/env bash
# SuzuMail restore — materialize a backup recovery point into a
# SCRATCH instance. Scratch is the only automated restore target.
#
# The --into-production path was REMOVED (GPT P2 review round 2,
# P2-04-R1-R1, plan B): it ignored stop failures (`|| true`) and
# moved only part of the persisted state aside before restoring
# over the live root — an unsafe automation pointed at the one
# directory that matters. Production recovery is a controlled,
# manual incident procedure (RUNBOOK.md section 2): isolation,
# wholesale move-aside, scratch verification first, manual switch,
# incremental reconciliation. This script refuses the flag so the
# dangerous path cannot be reached by habit or by accident.
#
# Recovery-point qualification (P2-03-R1-R1, lib/restic-points.sh)
# applies here too: `latest` resolves to the newest QUALIFIED
# point (integrity-checked + this instance + registered), and an
# explicitly named unqualified snapshot is refused unless the
# operator passes --allow-unverified as the third argument.
#
# Rework per GPT P2 review P2-04-R1. The previous implementation
# extracted tar pieces over whatever was already in the target
# (overlay restore — files absent from the snapshot survived) and
# reported success even when the instance never answered. Now:
#
#   * TARGET must be nonexistent or an EMPTY directory; a non-empty
#     target is refused (exit 5). A target that resolves to the
#     live deploy root, or is mounted by a running container, is
#     refused (exit 6) — a restore can never land on the active
#     production tree by mistake.
#   * restic restore --verify re-checks every restored file's
#     content hash against the repository; checksum/verify failure,
#     startup failure and readiness timeout all exit nonzero.
#   * The scratch instance is OUTBOUND-ISOLATED: its compose
#     network is `internal: true` (no NAT, no egress) and no SMTP
#     port is published, so a restored outbound queue cannot
#     deliver anything anywhere — no duplicate deliveries, ever.
#     Verification of this property is part of the drill
#     (restore/README.md).
#   * RTO timing is defined and printed: t0 = this script's start
#     (in a real incident: the moment the restore is invoked after
#     fault declaration; in a drill: the fault-injection moment is
#     recorded by the driver and passed as DRILL_T0). t_end = the
#     moment the verification suite passes (service answering +
#     auth + counts + sampled content + attachments + contacts +
#     calendar + keys). The phases in between are timestamped.
#
# Usage:
#   ./restore.sh SNAPSHOT_ID|latest TARGET_DIR [--allow-unverified]
# Environment:
#   RESTIC_REPOSITORY / RESTIC_PASSWORD_FILE   (as backup.sh)
#   SUZUMAIL_HOME        live deploy root (for the refusal checks)
#   SCRATCH_SUBNET       (default 10.253.0.0/24) — explicit because
#                        Docker's predefined pools can be exhausted
#   SCRATCH_IP           (output) bridge IP of the scratch instance;
#                        verification addresses it there: published
#                        ports have no working return path on an
#                        internal:true network (P2 drill finding),
#                        while host->container via the bridge works
#                        and container->outside stays impossible.
#   STALWART_IMAGE       image for the scratch instance (default:
#                        the candidate pin from candidate/)
#   VERIFY_CMD           verification command run at the end
#                        (default: python3 restore/verify_restore.py)
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
export SUZUMAIL_HOME
T0="${DRILL_T0:-$(date +%s)}"
phase() { echo "[restore] +$(( $(date +%s) - T0 ))s $*"; }

SNAP="${1:?usage: restore.sh SNAPSHOT_ID|latest TARGET_DIR [--allow-unverified]}"
MODE="${2:-}"
[ -n "$MODE" ] || { echo "usage: restore.sh SNAPSHOT_ID|latest TARGET_DIR [--allow-unverified]" >&2; exit 64; }
if [ "$MODE" = "--into-production" ]; then
  cat >&2 <<'EOF'
REFUSED: automated production restore no longer exists
(P2-04-R1-R1, plan B). The old path ignored stop failures and
restored over a partially-moved live tree. Production recovery is
the manual incident procedure in RUNBOOK.md section 2: isolate,
stop, move the whole tree aside, restore to SCRATCH with this
script, verify, switch manually, reconcile incrementally.
EOF
  exit 64
fi
ALLOW_UNVERIFIED="${3:-}"

restic_cmd() {
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$SUZUMAIL_HOME/.restic-password}" \
    restic -r "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY not set}" "$@"
}
# shellcheck source=../lib/restic-points.sh
source "$SCRIPT_DIR/../lib/restic-points.sh"

# A registration left LOCAL_VERIFIED by a failed registry sync
# is promoted as soon as the repository is reachable again,
# before any point is resolved (P2-03-R1-R1-R1-R1); a failed
# attempt is visible via state/registry-sync.json + stderr and
# simply leaves the pending point unresolvable below.
points_registry_promote_pending || true

# --- resolve + verify the recovery point --------------------------------
phase "resolving snapshot $SNAP"
if [ "$SNAP" = "latest" ]; then
  # `latest` means the newest QUALIFIED recovery point — never an
  # unchecked snapshot that merely happens to be newest.
  qp="$(newest_qualified_point)"
  [ -n "$qp" ] || { echo "[restore] no QUALIFIED recovery point exists for this instance yet (a snapshot qualifies only after its integrity check passes)" >&2; exit 1; }
  SNAP_ID="${qp#* }"
else
  SNAP_ID="$(restic_cmd snapshots --json \
    | python3 -c 'import json,sys
snaps = json.load(sys.stdin)
want = "'"$SNAP"'"
m = [s["id"] for s in snaps if s["id"].startswith(want) or s["short_id"].startswith(want)]
print(m[0] if m else "")')"
fi
[ -n "$SNAP_ID" ] || { echo "[restore] snapshot not found: $SNAP" >&2; exit 1; }
if snapshot_is_verified "$SNAP_ID"; then
  echo "[restore] snapshot: $SNAP_ID (qualified recovery point)"
else
  if [ "$ALLOW_UNVERIFIED" = "--allow-unverified" ]; then
    echo "[restore] WARNING: snapshot $SNAP_ID is NOT a qualified recovery point (no passed integrity check on record); proceeding only because --allow-unverified was given" >&2
  else
    echo "[restore] REFUSED: snapshot $SNAP_ID is not a qualified recovery point (no OFFSITE_QUALIFIED registration for it in state/verified-points.json — a passed check that was never persisted offsite, or no passed check at all, does not qualify). If you accept that risk explicitly, re-run with --allow-unverified." >&2
    exit 7
  fi
fi

# --- target safety --------------------------------------------------------
{
  TARGET="$MODE"
  TARGET_ABS="$(realpath -m "$TARGET")"
  HOME_ABS="$(realpath -m "$SUZUMAIL_HOME")"
  if [ "$TARGET_ABS" = "$HOME_ABS" ] || [[ "$TARGET_ABS" == "$HOME_ABS"/* ]]; then
    echo "[restore] REFUSED: target is inside the live deploy root ($HOME_ABS)" >&2
    exit 6
  fi
  if docker ps --format '{{.Mounts}}' | tr ',' '\n' | grep -qx "$TARGET_ABS"; then
    echo "[restore] REFUSED: target is mounted by a running container" >&2
    exit 6
  fi
  if [ -e "$TARGET" ] && [ -n "$(ls -A "$TARGET" 2>/dev/null)" ]; then
    echo "[restore] REFUSED: target directory is not empty: $TARGET" >&2
    echo "[restore] restores are clean-room only; pick an empty target." >&2
    exit 5
  fi
  mkdir -p "$TARGET"
}

# --- materialize (clean room: target is empty by the checks above) --------
phase "restic restore --verify of $SNAP_ID into $TARGET"
restic_cmd restore "$SNAP_ID" --target "$TARGET" --verify \
  || { echo "[restore] restic restore/verify FAILED" >&2; exit 1; }
# restic recreates the snapshot's original absolute path hierarchy
# under the target. Flatten it: the snapshot holds exactly one tree
# (the deploy root at backup time); move its contents to the target
# root so the layout is ./stalwart/..., ./docker-compose.yml, ...
if [ ! -d "$TARGET/stalwart" ]; then
  FOUND="$(find "$TARGET" -maxdepth 8 -type d -name stalwart -print -quit)"
  if [ -n "$FOUND" ]; then
    SRC_ROOT="$(dirname "$FOUND")"
    shopt -s dotglob
    mv "$SRC_ROOT"/* "$TARGET"/
    shopt -u dotglob
    # prune the now-empty hierarchy
    find "$TARGET" -depth -type d -empty -delete 2>/dev/null || true
    echo "[restore] flattened restored tree from $SRC_ROOT"
  fi
fi
[ -d "$TARGET/stalwart/data" ] \
  || { echo "[restore] restored tree has no stalwart/data — wrong snapshot?" >&2; exit 1; }
phase "materialized and content-verified"

# --- scratch instance -------------------------------------------------------
IMAGE="${STALWART_IMAGE:-suzumail/stalwart:1.2.0-suzu.1}"
cat > "$TARGET/docker-compose.scratch.yml" <<EOF
name: suzumail-scratch
services:
  stalwart:
    image: $IMAGE
    container_name: suzumail-scratch-stalwart
    restart: "no"
    environment:
      STALWART_RECOVERY_ADMIN: "${STALWART_RECOVERY_ADMIN:-}"
    volumes:
      - ./stalwart/etc:/etc/stalwart
      - ./stalwart/data:/var/lib/stalwart
    networks:
      - scratch
# internal: true = no egress at all. A restored outbound queue can
# never deliver: this is the duplicate-delivery guarantee, enforced
# by the network, not by configuration discipline. Explicit subnet:
# Docker's predefined address pools can be exhausted on busy hosts
# (hit in the P2 drill); a restore must not depend on pool allocation.
networks:
  scratch:
    internal: true
    ipam:
      config:
        - subnet: "${SCRATCH_SUBNET:-10.253.0.0/24}"
EOF

cd "$TARGET"
docker compose -f docker-compose.scratch.yml up -d
phase "scratch instance starting (outbound-isolated network)"
SCRATCH_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' suzumail-scratch-stalwart)"
export SCRATCH_IP
echo "[restore] scratch bridge IP: ${SCRATCH_IP:-unknown}"
ready=0
for i in $(seq 1 36); do
  if [ -n "$SCRATCH_IP" ] && curl -sk -o /dev/null "http://${SCRATCH_IP}:8080/jmap/session"; then
    ready=1
    break
  fi
  sleep 5
done
if [ "$ready" != "1" ]; then
  echo "[restore] FAILED: scratch instance did not answer within 180s" >&2
  docker compose -f docker-compose.scratch.yml logs --tail 50 >&2 || true
  exit 1
fi
phase "scratch instance answering"

# Outbound-isolation proof: from inside the container, a TCP
# connection to a public address must fail. (bash is used
# explicitly: /dev/tcp is a bashism — with dash this check would
# "pass" vacuously on a missing feature, a false positive.)
if docker exec suzumail-scratch-stalwart bash -c \
     'timeout 5 bash -c "echo > /dev/tcp/1.1.1.1/25" 2>/dev/null'; then
  echo "[restore] FAILED: scratch instance has outbound connectivity — isolation broken" >&2
  exit 1
fi
phase "outbound isolation proven (no egress from scratch network)"

# --- verification suite ------------------------------------------------------
VERIFY_CMD="${VERIFY_CMD:-python3 $SCRIPT_DIR/verify_restore.py}"
echo "[restore] verification: $VERIFY_CMD"
# eval so the operator's command can reference $SCRATCH_IP, which
# only exists at this point in the run.
if eval "$VERIFY_CMD"; then
  phase "verification suite PASSED"
else
  echo "[restore] verification suite FAILED" >&2
  exit 1
fi
cat <<EOF
[restore] DONE. snapshot=$SNAP_ID target=$TARGET
  RTO (t0=restore invocation -> verification passed): $(( $(date +%s) - T0 ))s
  scratch reachable from this host only, via bridge IP $SCRATCH_IP (http :8080, https :443, imaps :993)
  Tear down with: docker compose -f "$TARGET/docker-compose.scratch.yml" down
EOF
