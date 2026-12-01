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
#   * Round-2 hardening (GPT P2 review round 2, P2-05-R1-R1):
#     recover no longer "warns and proceeds" when the isolation
#     table is missing. Rollback requires PROVEN isolation
#     continuity (nft table present AND the boot_id recorded at
#     isolation time equals the host's current boot_id — a reboot
#     destroys the non-persistent table, so continuity after a
#     reboot is unprovable by construction). When continuity is
#     lost or the commit state is ambiguous, recover REFUSES
#     (exit 5), marks the run `manual-incident-required`, and the
#     only way forward is the manual incident procedure (fresh
#     isolation + incremental reconciliation + an explicit
#     operator attestation, RUNBOOK.md section 3). recover also
#     refuses committed runs — it is not a bypass around the
#     post-commit rollback ban. A persistent marker
#     (state/upgrade-in-progress.json, lib/ops.sh) blocks backup /
#     restore / new upgrades from entering an unresolved scene
#     even after the ops lock has been released by process death.
#   * Commit persists the image into the source the production
#     compose actually reads: the .env CANDIDATE_IMAGE when the
#     compose uses ${CANDIDATE_IMAGE} (host-mail form), else the
#     compose file's image line (legacy form). Rollback restores
#     BOTH baseline files from the run's pre-upgrade copies.
#   * Round-3 hardening (GPT P2 review round 3, P2-05-R1-R1-R1):
#     the round-2 recover gate checked boot_id but never consumed
#     the nonce it had recorded, and the in-run pre-commit failure
#     path (fail_precommit) rolled back with no continuity check
#     at all — an isolation loss detected by the verification
#     phase went straight to do_rollback. Now EVERY automatic
#     rollback path passes ONE gate (auto_rollback_gate): the
#     in-run fail_precommit path and recover alike. The gate
#     requires the isolation table present, boot_id continuity,
#     the run's recorded nonce equal to the generation embedded
#     in the LIVE nft rules (lib/isolation.sh binds the nonce
#     into the ruleset itself, not just the state JSON), the run
#     not committed, and NO recorded isolation break for the run
#     (a break observed by any probe is persisted in the run
#     state and in state/isolation-breaks.jsonl at detection
#     time). Any failure: phase manual-incident-required,
#     exit 5, data directory untouched. The manual attestation
#     path is unchanged and remains the only way past the gate.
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
#   ./upgrade.sh recover  RUN_ID [--manual-reconciled]
#                                    (finish a rollback for an
#                                     aborted-isolation-held run;
#                                     refuses when isolation
#                                     continuity is unprovable —
#                                     see cmd_recover)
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

record_run_break() {
  # $1 = state file, $2 = reason. Persist an observed isolation
  # break in the run state WITHOUT changing its phase (the caller
  # decides the phase transition). Once recorded, the unified
  # gate below refuses automatic rollback for this run forever:
  # a break that was seen cannot be un-seen by later live facts.
  python3 - "$1" "$2" <<'PYEOF'
import json, sys, time
path, reason = sys.argv[1], sys.argv[2]
try: st = json.load(open(path))
except Exception: st = {}
st["isolation_break"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                         "reason": reason}
json.dump(st, open(path, "w"), indent=1)
PYEOF
}

json_reason() {
  # $1 = reason text -> {"reason": ...} safely JSON-encoded.
  GR="$1" python3 -c 'import json, os; print(json.dumps({"reason": os.environ["GR"]}))'
}

GATE_REASON=""
auto_rollback_gate() {
  # $1 = RUN_DIR. THE unified eligibility gate for automatic
  # rollback (P2-05-R1-R1-R1): every automatic do_rollback call
  # — the in-run fail_precommit path and `recover` — passes
  # through here first. Returns 0 only when ALL hold:
  #   * the run has not reached the commit point;
  #   * no isolation break is recorded for this run (run state
  #     or the append-only breaks log);
  #   * the nft isolation table is present NOW;
  #   * the boot_id recorded at isolation time equals the host's
  #     current boot_id;
  #   * the nonce recorded at isolation time equals the
  #     generation embedded in the LIVE nft rules (a deleted and
  #     re-created table — same boot or not — fails here);
  # On a live-fact failure (table/boot/generation) the gate also
  # RECORDS the break before refusing, so the refusal is sticky.
  # On refusal GATE_REASON says why; the caller marks the run
  # manual-incident-required and touches nothing.
  local run_dir="$1" state="$1/state.json"
  local run_id phase rec_boot rec_nonce rec_break actual_nonce
  run_id="$(basename "$run_dir")"
  GATE_REASON=""
  phase="$(python3 -c "import json;print(json.load(open('$state')).get('phase',''))" 2>/dev/null || echo "")"
  rec_boot="$(python3 -c "import json;print(json.load(open('$state')).get('isolation_boot_id',''))" 2>/dev/null || echo "")"
  rec_nonce="$(python3 -c "import json;print(json.load(open('$state')).get('isolation_nonce',''))" 2>/dev/null || echo "")"
  rec_break="$(python3 -c "import json;print(json.load(open('$state')).get('isolation_break',{}).get('reason',''))" 2>/dev/null || echo "")"
  if [ "$phase" = "committed" ]; then
    GATE_REASON="run already committed: automatic rollback is forbidden past the commit point"
    return 1
  fi
  if [ -n "$rec_break" ]; then
    GATE_REASON="an isolation break is already recorded for this run: $rec_break"
    return 1
  fi
  if isolation_break_recorded_for "$run_id"; then
    GATE_REASON="an isolation break is recorded in state/isolation-breaks.jsonl for this run"
    return 1
  fi
  if ! isolation_active; then
    GATE_REASON="isolation table is MISSING (host reboot or manual removal): writes may have been admitted since"
    record_run_break "$state" "$GATE_REASON"
    isolation_record_break "$GATE_REASON" "$run_id" || true
    return 1
  fi
  if [ -z "$rec_boot" ]; then
    GATE_REASON="run state records no isolation boot_id: continuity is unprovable"
    record_run_break "$state" "$GATE_REASON"
    isolation_record_break "$GATE_REASON" "$run_id" || true
    return 1
  fi
  if [ "$rec_boot" != "$(isolation_boot_id)" ]; then
    GATE_REASON="boot_id changed since isolation was established (recorded $rec_boot, current $(isolation_boot_id)): the host rebooted and continuity is unprovable"
    record_run_break "$state" "$GATE_REASON"
    isolation_record_break "$GATE_REASON" "$run_id" || true
    return 1
  fi
  if [ -z "$rec_nonce" ]; then
    GATE_REASON="run state records no isolation nonce: the isolation generation is unprovable"
    record_run_break "$state" "$GATE_REASON"
    isolation_record_break "$GATE_REASON" "$run_id" || true
    return 1
  fi
  actual_nonce="$(isolation_nonce_actual)"
  if [ "$actual_nonce" != "$rec_nonce" ]; then
    GATE_REASON="isolation generation changed (run recorded nonce ${rec_nonce:0:8}..., live rules carry ${actual_nonce:0:8}...): the table was removed and re-created, so isolation was NOT continuous"
    record_run_break "$state" "$GATE_REASON"
    isolation_record_break "$GATE_REASON" "$run_id" || true
    return 1
  fi
  return 0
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
  # AUTOMATIC callers must pass auto_rollback_gate first (the
  # in-run fail_precommit path and recover both do). The only
  # direct caller is recover's MANUAL attestation path — a human
  # decision recorded in the run state, never an automatic one.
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
  # The baseline image pin is only edited at commit time, but a
  # failure AFTER the persist step (e.g. the baseline proof) lands
  # here with the pin already pointing at the new image. Restore
  # BOTH baseline files from the run's pre-upgrade copies so a
  # plain compose up brings back exactly the old image.
  [ -f "$run_dir/docker-compose.yml.pre-upgrade" ] \
    && cp -a "$run_dir/docker-compose.yml.pre-upgrade" docker-compose.yml
  [ -f "$run_dir/.env.pre-upgrade" ] \
    && cp -a "$run_dir/.env.pre-upgrade" .env
  rm -f "$run_dir/override.yml"
  docker compose up -d $SERVICES
  sleep 10
  local_probe || { echo "[upgrade] rollback: old version does not answer locally" >&2; return 1; }
  set_phase "$state" rolled-back
  echo "[upgrade] rolled back to snapshot $snap_id (failed tree kept at $aside)"
}

persist_image() {
  # $1 = target image reference. Persist it into the source the
  # production compose actually reads (GPT P2 review round 2,
  # P2-06-R1-R1 item D): when docker-compose.yml injects the image
  # via ${CANDIDATE_IMAGE} (the host-mail production form), the pin
  # lives in .env — editing a compose image line would change
  # nothing the next plain `docker compose up` reads. Only the
  # legacy literal-image form is edited in the compose file.
  local img="$1"
  if grep -q 'image:[[:space:]]*\${CANDIDATE_IMAGE' docker-compose.yml; then
    [ -f .env ] || : > .env
    python3 - "$img" <<'PYEOF'
import sys
img = sys.argv[1]
lines = open(".env").read().splitlines()
out, done = [], False
for ln in lines:
    if ln.startswith("CANDIDATE_IMAGE="):
        out.append("CANDIDATE_IMAGE=" + img); done = True
    else:
        out.append(ln)
if not done:
    out.append("CANDIDATE_IMAGE=" + img)
open(".env", "w").write("\n".join(out) + "\n")
print(f"[upgrade] baseline .env now pins CANDIDATE_IMAGE={img}")
PYEOF
  else
    python3 - "$img" <<'PYEOF'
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
  fi
}

cmd_run() {
  TARGET_IMAGE="${TARGET_IMAGE:?set TARGET_IMAGE=<repo>@sha256:<digest>}"
  [ -n "${OPS_PUBLIC_ADDRS:-}" ] \
    || { echo "[upgrade] OPS_PUBLIC_ADDRS required (isolation target)" >&2; exit 2; }
  local run_id run_dir state
  run_id="$(date +%Y%m%d-%H%M%S)"
  run_dir="$RUNS_DIR/$run_id"; mkdir -p "$run_dir"
  state="$run_dir/state.json"
  ops_lock_acquire upgrade "$run_id"
  # Persistent scene marker: survives this process; blocks every
  # other ops tool until the run reaches a terminal phase.
  ops_upgrade_marker_set "$run_id" upgrade

  local committed=0 rolled_back=0 manual_incident=0
  on_exit() {
    local rc=$?
    if [ $rc -ne 0 ] && [ "$committed" != "1" ] && [ "$rolled_back" != "1" ] && [ "$manual_incident" != "1" ]; then
      # Abnormal exit: do NOT release isolation, do NOT claim any
      # end state. Leave everything held for `recover`. The
      # upgrade-in-progress marker also stays: the scene is
      # unresolved and no other ops tool may enter it.
      set_phase "$state" aborted-isolation-held \
        "{\"note\": \"abnormal exit rc=$rc; isolation left HELD; upgrade marker left SET; run upgrade.sh recover $run_id\"}" || true
      echo "[upgrade] ABORTED (rc=$rc). Isolation remains HELD. Recover with: upgrade.sh recover $run_id" >&2
    fi
    ops_lock_release || true
    exit $rc
  }
  trap on_exit EXIT
  fail_precommit() {
    echo "[upgrade] pre-commit failure: $*" >&2
    # Unified gate (P2-05-R1-R1-R1): an in-run failure may roll
    # back automatically ONLY with proven isolation continuity.
    # The verification phase's "isolation lost" failure lands
    # here too — it must NOT roll back: while isolation was down
    # the trial stack may have accepted production writes that
    # the snapshot restore would destroy.
    if ! auto_rollback_gate "$run_dir"; then
      manual_incident=1
      set_phase "$state" manual-incident-required "$(json_reason "$GATE_REASON")"
      cat >&2 <<EOF
[upgrade] REFUSED: automatic rollback is NOT safe for run $run_id.
Reason: $GATE_REASON
The run is now a manual incident (phase=manual-incident-required):
isolation is left exactly as found, the upgrade marker stays set,
and the data directory is untouched. Follow RUNBOOK.md section 3:
re-establish isolation, reconcile incrementally, then attest with
  RECOVER_MANUAL_CONFIRM=$run_id upgrade.sh recover $run_id --manual-reconciled
EOF
      exit 5
    fi
    if do_rollback "$run_dir"; then
      rolled_back=1
      ops_upgrade_marker_clear "$run_id" || true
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
  [ -f .env ] && cp .env "$run_dir/.env.pre-upgrade"
  set_phase "$state" precheck "{\"run_id\": \"$run_id\", \"from_image\": \"$current_image\", \"target_image\": \"$TARGET_IMAGE\"}"
  echo "[upgrade] precheck ok (from=$current_image)"

  # --- 2. establish + VERIFY production write isolation ---------------
  isolation_on "upgrade-$run_id" || exit 1
  # Record the isolation's identity (boot_id + nonce) in the run
  # state: recover later proves continuity against these values —
  # a table that merely exists proves nothing (P2-05-R1-R1).
  local iso_boot iso_nonce
  iso_boot="$(isolation_boot_id)"
  iso_nonce="$(isolation_nonce)"
  set_phase "$state" isolated "{\"isolation_boot_id\": \"$iso_boot\", \"isolation_nonce\": \"$iso_nonce\"}"
  isolation_verify "ext_probe" "local_probe" \
    || { record_run_break "$state" "isolation could not be proven at establishment (verify failed)"
         isolation_record_break "establishment verify failed" "$run_id" || true
         echo "[upgrade] isolation could not be proven; aborting before any change" >&2; exit 1; }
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
    || { record_run_break "$state" "isolation lost during verification phase (verify failed)"
         isolation_record_break "verification-phase isolation_verify failed" "$run_id" || true
         fail_precommit "isolation lost during verification phase"; }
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
  # 6a. Persist the new image into the baseline source the compose
  # actually reads (.env CANDIDATE_IMAGE in the production form),
  # so any later plain `docker compose up` runs the NEW version.
  persist_image "$TARGET_IMAGE" \
    || fail_precommit "could not persist the new image into the baseline"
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
  ops_upgrade_marker_clear "$run_id" || true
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
  local run_id="${1:?usage: upgrade.sh recover RUN_ID [--manual-reconciled]}"
  local manual="${2:-}"
  local run_dir="$RUNS_DIR/$run_id" state="$RUNS_DIR/$run_id/state.json"
  [ -f "$state" ] || { echo "no such run: $run_id" >&2; exit 1; }
  local phase
  phase="$(python3 -c "import json;print(json.load(open('$state'))['phase'])")"
  case "$phase" in
    committed)
      # recover must never become a bypass around the post-commit
      # rollback ban (P2-05-R1-R1).
      cat >&2 <<'EOF'
REFUSED: this run has passed the commit point. recover does not
roll back committed runs — that is exactly the unconditional
rollback the frozen contract forbids. Forward-fix, or follow the
incident procedure in RUNBOOK.md section 3.
EOF
      exit 4 ;;
    rolled-back)
      echo "run $run_id already rolled back; nothing to recover" >&2
      exit 1 ;;
  esac
  ops_lock_acquire upgrade "$run_id"

  # --- unified auto-rollback gate (P2-05-R1-R1-R1) ------------------
  # The SAME gate the in-run fail_precommit path passes: table
  # present, boot_id continuity, the run's recorded nonce equal
  # to the generation embedded in the LIVE rules, not committed,
  # and no recorded isolation break. (Round 2 checked boot_id
  # only and never consumed the nonce, so a table deleted and
  # re-created inside one boot still looked "continuous".)
  if ! auto_rollback_gate "$run_dir"; then
    if [ "$manual" = "--manual-reconciled" ] \
       && [ "${RECOVER_MANUAL_CONFIRM:-}" = "$run_id" ] \
       && isolation_active; then
      # The operator has re-established isolation, reconciled the
      # incremental data by hand, and attests to it explicitly.
      # This is a human decision recorded in the run state — not
      # an automatic path, and never available for committed runs
      # (refused above).
      echo "[upgrade] MANUAL reconciliation attested for run $run_id (RECOVER_MANUAL_CONFIRM matched; isolation currently held)"
      set_phase "$state" manual-reconciliation-attested \
        "$(json_reason "$GATE_REASON")"
      python3 - "$state" <<'PYEOF'
import json, sys, time
path = sys.argv[1]
st = json.load(open(path))
st["attested_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
json.dump(st, open(path, "w"), indent=1)
PYEOF
    else
      set_phase "$state" manual-incident-required \
        "$(json_reason "$GATE_REASON")"
      cat >&2 <<EOF
REFUSED: automatic rollback for run $run_id is NOT safe.
Reason: $GATE_REASON

While isolation was (or may have been) down, the stack may have
accepted new mail. Restoring the pre-upgrade snapshot now could
DESTROY that mail — the exact loss M-19 forbids. This scene is
now a manual incident (RUNBOOK.md section 3):
  1. Re-establish isolation:  source lib/isolation.sh; isolation_on manual-incident
     and prove it (external probe blocked, local probe OK).
  2. Reconcile: account for every message accepted since the
     snapshot (queue + mailbox diff against the snapshot).
  3. Only then, with isolation held, attest and finish:
       RECOVER_MANUAL_CONFIRM=$run_id upgrade.sh recover $run_id --manual-reconciled
The upgrade-in-progress marker stays set; no other ops tool can
enter the scene until this run is resolved.
EOF
      ops_lock_release
      exit 5
    fi
  fi

  if do_rollback "$run_dir"; then
    isolation_off || true
    ops_upgrade_marker_clear "$run_id" || true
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
  recover)  cmd_recover "${2:-}" "${3:-}" ;;
  status)
    run_id="${2:-$(ls -1t "$RUNS_DIR" 2>/dev/null | head -1)}"
    [ -n "$run_id" ] && cat "$RUNS_DIR/$run_id/state.json" ;;
  *) echo "usage: upgrade.sh run|rollback RUN_ID|recover RUN_ID [--manual-reconciled]|status [RUN_ID]" >&2; exit 64 ;;
esac
