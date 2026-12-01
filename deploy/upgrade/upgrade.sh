#!/usr/bin/env bash
# SuzuMail upgrade — 定版 v2 (p0-determinations-draft.md section 1,
# reworked per GPT P2 review P2-05-R1).
#
# What changed vs v1 (each item is a GPT closing condition):
#   * Write isolation is now a REAL network-layer mechanism
#     (lib/isolation.sh, nftables), established and VERIFIED by the
#     script before anything else happens — not a comment about a
#     host firewall an operator was assumed to manage. It is
#     independent of the AV milter's process state, and the ClamAV
#     watchdog cannot release it (the watchdog only ever touches a
#     process; it has no nft access and no knowledge of the table).
#   * The AV milter runs normally throughout — isolation no longer
#     depends on it, so isolated verification runs against a fully
#     functional stack (v1's second drill round proved a stopped
#     milter tempfails the verification mail itself).
#   * Rollback is a TRUE whole-directory restore: the failed tree
#     is moved aside wholesale and the snapshot is restored into
#     empty directories (v1 overlaid tar onto the upgraded tree;
#     files created by the migration survived, so "restored" state
#     was never proven).
#   * Commit PERSISTS the new image into docker-compose.yml itself
#     (v1 left it in a temporary override; a later plain
#     `docker compose up` would have resurrected the old image
#     against migrated data). After commit the script proves the
#     baseline carries the new image by running a plain compose up
#     and reading the running image back.
#   * Failure paths are unified: pre-commit failures (snapshot,
#     start, verification, any set -e/ERR exit) go through ONE
#     rollback path. An ABNORMAL exit (signal, kill, host failure)
#     does NOT auto-release isolation and does NOT claim success:
#     it leaves isolation HELD, marks the run
#     `aborted-isolation-held`, and `upgrade.sh recover RUN_ID`
#     performs the rollback when an operator picks it up. Isolation
#     is only ever released after a verified state:
#     committed-and-probed, or rolled-back-and-probed.
#
# Frozen semantics kept from v1 (M-19): the commit point is the
# moment production writes are re-admitted (= isolation release
# after successful verification). Before it, rollback is exact:
# isolation guaranteed zero new production data since the snapshot.
# After it, unconditional rollback is FORBIDDEN and refused.
#
# Usage:
#   TARGET_IMAGE=<repo>@sha256:<digest> ./upgrade.sh run
#   ./upgrade.sh rollback RUN_ID     (refused after the commit point)
#   ./upgrade.sh recover  RUN_ID     (finish a rollback for an
#                                     aborted-isolation-held run)
#   ./upgrade.sh status   [RUN_ID]
# Environment: SUZUMAIL_HOME, SERVICES, OPS_PUBLIC_ADDRS (required —
#   the mail host's public address(es) the isolation protects),
#   OPS_ALLOW_CIDRS, EXT_PROBE_CMD / LOCAL_PROBE_CMD (isolation
#   verification probes; defaults use probe_smtp.py against the
#   public address / localhost), VERIFY_CMD (isolated verification;
#   default upgrade/verify_isolated.py), CONTAINER_NAME (default
#   suzumail-stalwart), UPGRADE_FAIL_AT=snapshot|start|verify (drill
#   hooks), RESTIC_* (shared with backup.sh).
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
export SUZUMAIL_HOME
cd "$SUZUMAIL_HOME"
SERVICES="${SERVICES:-stalwart bulwark storage-scanner}"
CONTAINER_NAME="${CONTAINER_NAME:-suzumail-stalwart}"
RUNS_DIR="$SUZUMAIL_HOME/.upgrade"
mkdir -p "$RUNS_DIR"
export GATE_LOG="${GATE_LOG:-$SUZUMAIL_HOME/upgrade.log}"
# shellcheck source=../lib/ops.sh
source "$SCRIPT_DIR/../lib/ops.sh"
# shellcheck source=../lib/isolation.sh
source "$SCRIPT_DIR/../lib/isolation.sh"

restic_cmd() {
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-$SUZUMAIL_HOME/.restic-password}" \
    restic -r "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY not set}" "$@"
}

set_phase() {
  # $1 = state file, $2 = phase, $3 = extra JSON object (optional)
  python3 - "$1" "$2" "${3:-}" <<'PYEOF'
import json, sys, time
path, phase, extra = sys.argv[1], sys.argv[2], sys.argv[3]
try: st = json.load(open(path))
except Exception: st = {}
st["phase"] = phase
st.setdefault("history", []).append(
    {"phase": phase, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
if extra: st.update(json.loads(extra))
json.dump(st, open(path, "w"), indent=1)
PYEOF
}

ext_probe() {
  # External vantage probe: must CONNECT when not isolated.
  if [ -n "${EXT_PROBE_CMD:-}" ]; then eval "$EXT_PROBE_CMD";
  else
    python3 "$SCRIPT_DIR/../lib/probe_smtp.py" \
      --host "${OPS_PUBLIC_ADDRS%% *}" --port 25 \
      --rcpt "${PROBE_RCPT:-probe@nopei.com}" --expect 250 \
      --subject-tag ext-probe >/dev/null 2>&1
  fi
}
local_probe() {
  if [ -n "${LOCAL_PROBE_CMD:-}" ]; then eval "$LOCAL_PROBE_CMD";
  else
    python3 "$SCRIPT_DIR/../lib/probe_smtp.py" \
      --host 127.0.0.1 --port "${PROBE_PORT:-25}" \
      --rcpt "${PROBE_RCPT:-probe@nopei.com}" --expect 250 \
      --subject-tag local-probe >/dev/null 2>&1
  fi
}

do_rollback() {
  # $1 = RUN_DIR. Whole-directory restore of the run's snapshot.
  # Caller guarantees: isolation HELD.
  local run_dir="$1" state="$1/state.json"
  local snap_id
  snap_id="$(python3 -c "import json;print(json.load(open('$state'))['snapshot_id'])" 2>/dev/null || true)"
  set_phase "$state" rolling-back
  if [ -z "$snap_id" ]; then
    # Run aborted before its snapshot phase: the live tree was
    # never stopped or touched, so there is nothing to restore.
    # Rolling back = confirming the old version still answers.
    # (First version of recover hard-failed here on the empty id
    # and left isolation held forever — P2 sim finding.)
    echo "[upgrade] rollback: no snapshot recorded (run aborted pre-snapshot); tree untouched"
    docker compose up -d $SERVICES >/dev/null 2>&1 || true
    sleep 5
    local_probe || { echo "[upgrade] rollback: old version does not answer locally" >&2; return 1; }
    set_phase "$state" rolled-back
    echo "[upgrade] rolled back (no-op restore; pre-snapshot abort)"
    return 0
  fi
  echo "[upgrade] rolling back: whole-directory restore of $snap_id"
  docker compose stop $SERVICES >/dev/null 2>&1 || true
  docker compose down >/dev/null 2>&1 || true
  local aside="$run_dir/failed-tree"
  mkdir -p "$aside"
  local d
  for d in stalwart/data stalwart/etc; do
    if [ -e "$SUZUMAIL_HOME/$d" ]; then
      mkdir -p "$aside/$(dirname "$d")"
      mv "$SUZUMAIL_HOME/$d" "$aside/$d"
    fi
  done
  # Restore into the now-empty locations (flatten restic's
  # absolute-path hierarchy, same as restore.sh).
  local tmp="$run_dir/restore-tmp"
  mkdir -p "$tmp"
  restic_cmd restore "$snap_id" --target "$tmp" --verify
  local found src_root
  found="$(find "$tmp" -maxdepth 8 -type d -name stalwart -print -quit)"
  [ -n "$found" ] || { echo "[upgrade] rollback: snapshot tree not found" >&2; return 1; }
  src_root="$(dirname "$found")"
  mkdir -p "$SUZUMAIL_HOME/stalwart"
  cp -a "$src_root/stalwart/data" "$SUZUMAIL_HOME/stalwart/data"
  cp -a "$src_root/stalwart/etc" "$SUZUMAIL_HOME/stalwart/etc"
  rm -rf "$tmp"
  # The baseline compose was never edited pre-commit, so a plain
  # compose up brings back exactly the old image.
  rm -f "$run_dir/override.yml"
  docker compose up -d $SERVICES
  sleep 10
  local_probe || { echo "[upgrade] rollback: old version does not answer locally" >&2; return 1; }
  set_phase "$state" rolled-back
  echo "[upgrade] rolled back to snapshot $snap_id (failed tree kept at $aside)"
}

cmd_run() {
  TARGET_IMAGE="${TARGET_IMAGE:?set TARGET_IMAGE=<repo>@sha256:<digest>}"
  [ -n "${OPS_PUBLIC_ADDRS:-}" ] \
    || { echo "[upgrade] OPS_PUBLIC_ADDRS required (isolation target)" >&2; exit 2; }
  local run_id run_dir state
  run_id="$(date +%Y%m%d-%H%M%S)"
  run_dir="$RUNS_DIR/$run_id"; mkdir -p "$run_dir"
  state="$run_dir/state.json"
  ops_lock_acquire upgrade

  local committed=0 rolled_back=0
  on_exit() {
    local rc=$?
    if [ $rc -ne 0 ] && [ "$committed" != "1" ] && [ "$rolled_back" != "1" ]; then
      # Abnormal exit: do NOT release isolation, do NOT claim any
      # end state. Leave everything held for `recover`.
      set_phase "$state" aborted-isolation-held \
        "{\"note\": \"abnormal exit rc=$rc; isolation left HELD; run upgrade.sh recover $run_id\"}" || true
      echo "[upgrade] ABORTED (rc=$rc). Isolation remains HELD. Recover with: upgrade.sh recover $run_id" >&2
    fi
    ops_lock_release || true
    exit $rc
  }
  trap on_exit EXIT
  fail_precommit() {
    echo "[upgrade] pre-commit failure: $*" >&2
    if do_rollback "$run_dir"; then
      rolled_back=1
      isolation_off || true
      if ext_probe; then
        echo "[upgrade] rollback complete; external probe OK; isolation released"
      else
        echo "[upgrade] WARNING: external probe still failing after rollback" >&2
      fi
    else
      echo "[upgrade] ROLLBACK FAILED — isolation remains HELD; manual intervention required" >&2
      set_phase "$state" rollback-failed || true
    fi
    exit 3
  }
  maybe_fail() { [ "${UPGRADE_FAIL_AT:-}" = "$1" ]; }

  echo "[upgrade] run $run_id target=$TARGET_IMAGE"

  # --- 1. precheck ---------------------------------------------------
  local current_image data_bytes free_bytes
  # The running container is the ground truth for "from" — a compose
  # config listing is ordered by service name and its first image
  # is not necessarily Stalwart's (P2 sim: it reported Bulwark's).
  current_image="$(docker inspect "$CONTAINER_NAME" \
    --format '{{.Config.Image}}' 2>/dev/null || true)"
  [ -n "$current_image" ] \
    || { echo "[upgrade] precheck FAILED: cannot read running image of $CONTAINER_NAME" >&2; exit 1; }
  data_bytes=$(du -sb stalwart/data | cut -f1)
  free_bytes=$(df --output=avail -B1 . | tail -1 | tr -d ' ')
  [ "$free_bytes" -ge $(( data_bytes * 12 / 10 )) ] \
    || { echo "[upgrade] precheck FAILED: disk space" >&2; exit 1; }
  docker pull "$TARGET_IMAGE" >/dev/null 2>&1 \
    || docker image inspect "$TARGET_IMAGE" >/dev/null \
    || { echo "[upgrade] precheck FAILED: target image unavailable" >&2; exit 1; }
  cp docker-compose.yml "$run_dir/docker-compose.yml.pre-upgrade"
  set_phase "$state" precheck "{\"run_id\": \"$run_id\", \"from_image\": \"$current_image\", \"target_image\": \"$TARGET_IMAGE\"}"
  echo "[upgrade] precheck ok (from=$current_image)"

  # --- 2. establish + VERIFY production write isolation ---------------
  isolation_on "upgrade-$run_id" || exit 1
  set_phase "$state" isolated
  isolation_verify "ext_probe" "local_probe" \
    || { echo "[upgrade] isolation could not be proven; aborting before any change" >&2; exit 1; }
  echo "[upgrade] isolation established and verified (external blocked, local OK)"

  # --- 3. stop + consistent snapshot (restic, tagged for this run) -----
  docker compose stop $SERVICES || fail_precommit "compose stop failed"
  local snap_id
  snap_id="$(restic_cmd backup --tag suzumail --tag upgrade-pre \
      --tag "upgrade-$run_id" --exclude '**/state/backup' \
      --exclude '**/state/ops.lock*' --json \
      stalwart/data stalwart/etc docker-compose.yml \
    | python3 -c 'import json,sys
for line in sys.stdin:
    try: m = json.loads(line)
    except Exception: continue
    if m.get("message_type") == "summary":
        print(m["snapshot_id"]); break')" \
    || fail_precommit "snapshot failed"
  [ -n "$snap_id" ] || fail_precommit "snapshot returned no id"
  maybe_fail snapshot && fail_precommit "injected failure at snapshot"
  restic_cmd check >/dev/null || fail_precommit "snapshot check failed"
  set_phase "$state" snapshot "{\"snapshot_id\": \"$snap_id\"}"
  echo "[upgrade] snapshot ok: $snap_id"

  # --- 4. swap image (override for the trial; baseline untouched) ------
  cat > "$run_dir/override.yml" <<EOF
services:
  stalwart:
    image: $TARGET_IMAGE
EOF
  docker compose -f docker-compose.yml -f "$run_dir/override.yml" up -d $SERVICES \
    || fail_precommit "new image failed to start"
  maybe_fail start && fail_precommit "injected failure at start"
  set_phase "$state" swapped
  # Migration marker (drill instrument): a file only the trial phase
  # creates inside the data tree. After a rollback it must NOT exist
  # (whole-directory restore evidence, P2-05-R1).
  echo "$run_id" > stalwart/data/.upgrade-trial-marker 2>/dev/null || true
  local ready=0 i
  for i in $(seq 1 36); do
    if curl -sk -o /dev/null "${MGMT_HTTP_URL:-http://127.0.0.1:19080/jmap/session}" 2>/dev/null; then
      ready=1; break
    fi
    sleep 5
  done
  [ "$ready" = "1" ] || fail_precommit "new version did not answer in 180s"

  # --- 5. isolated verification (test accounts / test mail only) --------
  # Isolation is STILL held and re-verified first: production writes
  # must be provably blocked throughout verification.
  isolation_verify "ext_probe" "local_probe" \
    || fail_precommit "isolation lost during verification phase"
  local verify_cmd="${VERIFY_CMD:-python3 $SCRIPT_DIR/verify_isolated.py}"
  echo "[upgrade] isolated verification: $verify_cmd"
  if $verify_cmd > "$run_dir/verify.json" 2>&1 && ! maybe_fail verify; then
    cat "$run_dir/verify.json"
    set_phase "$state" verified
  else
    cat "$run_dir/verify.json" >&2 || true
    fail_precommit "isolated verification failed"
  fi

  # --- 6. COMMIT: persist baseline, then release isolation --------------
  # 6a. Persist the new image into docker-compose.yml itself, so any
  # later plain `docker compose up` runs the NEW version.
  python3 - "$TARGET_IMAGE" <<'PYEOF'
import re, sys
img = sys.argv[1]
src = open("docker-compose.yml").read()
new, n = re.subn(r"(?m)^(\s*image:\s*)\S*stalwart\S*$",
                 r"\g<1>" + img, src, count=1)
if n != 1:
    print("[upgrade] could not locate the stalwart image line in docker-compose.yml", file=sys.stderr)
    sys.exit(1)
open("docker-compose.yml", "w").write(new)
print(f"[upgrade] baseline compose now pins {img}")
PYEOF
  # 6b. Prove it: plain compose up (no override) must run the target.
  rm -f "$run_dir/override.yml"
  docker compose up -d $SERVICES || fail_precommit "post-persist compose up failed"
  sleep 10
  local running_image
  running_image="$(docker inspect "$CONTAINER_NAME" \
    --format '{{.Config.Image}}' 2>/dev/null || true)"
  [ "$running_image" = "$TARGET_IMAGE" ] \
    || fail_precommit "baseline proof failed: running image is $running_image"
  local_probe || fail_precommit "committed version does not answer locally"
  set_phase "$state" committed "{\"committed_at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\"}"
  committed=1
  # 6c. COMMIT POINT: release isolation = re-admit production writes.
  isolation_off || { echo "[upgrade] COMMITTED but isolation release failed — release manually" >&2; exit 2; }
  ext_probe || { echo "[upgrade] WARNING: external probe failing after commit" >&2; }
  trap - EXIT
  ops_lock_release
  echo "[upgrade] COMMITTED. run=$run_id snapshot=$snap_id baseline=$TARGET_IMAGE"
  echo "[upgrade] NOTE: unconditional rollback is now FORBIDDEN (see rollback subcommand)."
}

cmd_rollback() {
  local run_id="${1:?usage: upgrade.sh rollback RUN_ID}"
  local state="$RUNS_DIR/$run_id/state.json"
  [ -f "$state" ] || { echo "no such run: $run_id" >&2; exit 1; }
  local phase
  phase="$(python3 -c "import json;print(json.load(open('$state'))['phase'])")"
  if [ "$phase" = "committed" ] || [ "$phase" = "commit-failed" ]; then
    cat >&2 <<'EOF'
REFUSED: this run has passed the commit point (production writes
were re-admitted and the new version has accepted them).
Unconditional rollback to the pre-upgrade snapshot would DESTROY
mail accepted since the commit point and is forbidden by the frozen
upgrade contract (p0-determinations-draft.md section 1, item 6).
Forward-fix, or follow the incident procedure in RUNBOOK.md (fresh
isolation + incremental reconciliation before any restore).
EOF
    exit 4
  fi
  echo "run $run_id phase=$phase: pre-commit rollback is handled inline by 'run' (or via 'recover' after an abort); no live rollback action needed." >&2
  exit 1
}

cmd_recover() {
  local run_id="${1:?usage: upgrade.sh recover RUN_ID}"
  local run_dir="$RUNS_DIR/$run_id" state="$RUNS_DIR/$run_id/state.json"
  [ -f "$state" ] || { echo "no such run: $run_id" >&2; exit 1; }
  local phase
  phase="$(python3 -c "import json;print(json.load(open('$state'))['phase'])")"
  case "$phase" in
    committed|rolled-back)
      echo "run $run_id already in terminal phase $phase; nothing to recover" >&2
      exit 1 ;;
  esac
  ops_lock_acquire upgrade
  isolation_active \
    || echo "[upgrade] WARNING: isolation table missing during recover (host reboot?); proceeding — verify manually that no writes slipped in" >&2
  if do_rollback "$run_dir"; then
    isolation_off || true
    ops_lock_release
    echo "[upgrade] recovered: run $run_id rolled back"
  else
    echo "[upgrade] recover FAILED; isolation left as-is for manual handling" >&2
    ops_lock_release
    exit 1
  fi
}

case "${1:-}" in
  run)      cmd_run ;;
  rollback) cmd_rollback "${2:-}" ;;
  recover)  cmd_recover "${2:-}" ;;
  status)
    run_id="${2:-$(ls -1t "$RUNS_DIR" 2>/dev/null | head -1)}"
    [ -n "$run_id" ] && cat "$RUNS_DIR/$run_id/state.json" ;;
  *) echo "usage: upgrade.sh run|rollback RUN_ID|recover RUN_ID|status [RUN_ID]" >&2; exit 64 ;;
esac
