#!/usr/bin/env bash
# av-state-sync — replicate the scan host's av-state.json to the
# mail host (GPT P2 review round 2, P2-06-R1-R1 item A).
#
# Authority and direction:
#   * The ClamAV watchdog ON THE SCAN HOST is the only writer of
#     av-state.json content. The scan host is the authoritative
#     source for "can we scan right now".
#   * The mail host's storage-scanner needs that state locally
#     (it defers stored mail while signatures are not fresh). The
#     old layout mounted a directory both sides were assumed to
#     share — in the real dual-host form nothing transported the
#     file, so the scanner would have read a fossil or nothing.
#   * This tool PULLS the file over the private link (scp, a
#     dedicated read-only identity on the scan host) every timer
#     tick (60s, see the systemd units next to this script),
#     validates it, and atomically replaces the local replica at
#     state/av/av-state.json.
#
# Loss behavior (the point of the design): when the pull fails —
# link down, scan host down, garbage file — the OLD replica is
# kept and the failure is recorded in state/av/av-state-sync.json.
# The replica's embedded watchdog heartbeat then ages out
# (scanner's av_state_max_age_s, 600s), the scanner sees
# sig_status=unknown and DEFERS stored mail. State that cannot be
# obtained is never presented as "AV normal": staleness is the
# failure signal, and it fails closed.
#
# Usage: ./av-state-sync.sh        (also: systemd timer)
# Environment:
#   SUZUMAIL_HOME      deploy root (default: parent of deploy/)
#   AVSYNC_TARGET      ssh target on the scan host
#                      (default: suzumail-avsync@10.8.0.1)
#   AVSYNC_IDENTITY    ssh key file (optional)
#   AVSYNC_REMOTE_PATH remote av-state.json
#                      (default: /var/lib/suzumail-av/av-state.json)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SUZUMAIL_HOME="${SUZUMAIL_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DEST_DIR="$SUZUMAIL_HOME/state/av"
DEST="$DEST_DIR/av-state.json"
SYNC_STATUS="$DEST_DIR/av-state-sync.json"
AVSYNC_TARGET="${AVSYNC_TARGET:-suzumail-avsync@10.8.0.1}"
AVSYNC_REMOTE_PATH="${AVSYNC_REMOTE_PATH:-/var/lib/suzumail-av/av-state.json}"
mkdir -p "$DEST_DIR"

write_sync_status() {
  # $1 = ok|error, $2 = detail
  python3 - "$SYNC_STATUS" "$1" "$2" <<'PYEOF'
import json, os, sys, time
path, result, detail = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    st = json.load(open(path))
except Exception:
    st = {}
st["last_attempt_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
st["last_result"] = result
st["last_detail"] = detail
if result == "ok":
    st["last_success_at"] = st["last_attempt_at"]
tmp = path + ".tmp"
json.dump(st, open(tmp, "w"), indent=1)
os.replace(tmp, path)
PYEOF
}

idargs=()
[ -n "${AVSYNC_IDENTITY:-}" ] && idargs=(-i "$AVSYNC_IDENTITY")
tmp="$DEST.tmp.$$"
if ! scp -o BatchMode=yes -o ConnectTimeout=10 "${idargs[@]}" \
     "$AVSYNC_TARGET:$AVSYNC_REMOTE_PATH" "$tmp" 2>/dev/null; then
  rm -f "$tmp"
  write_sync_status error "scp from $AVSYNC_TARGET failed (link or scan host down?)"
  echo "[av-state-sync] FAILED to pull $AVSYNC_REMOTE_PATH from $AVSYNC_TARGET; keeping previous replica (it will age out and the scanner will defer)" >&2
  exit 1
fi
if ! python3 - "$tmp" <<'PYEOF'
import json, sys
st = json.load(open(sys.argv[1]))
assert isinstance(st, dict), "not an object"
assert "sig_status" in st, "no sig_status"
assert isinstance(st.get("watchdog_heartbeat"), (int, float)), \
    "no numeric watchdog_heartbeat"
PYEOF
then
  rm -f "$tmp"
  write_sync_status error "pulled file failed validation (not an av-state.json)"
  echo "[av-state-sync] pulled file is not a valid av-state.json; keeping previous replica" >&2
  exit 1
fi
mv "$tmp" "$DEST"
write_sync_status ok "replica updated from $AVSYNC_TARGET"
echo "[av-state-sync] replica updated: $DEST"
