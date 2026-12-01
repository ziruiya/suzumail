#!/usr/bin/env bash
# SuzuMail verified recovery points — the qualification rule for
# what counts as a recovery point (GPT P2 review round 2,
# P2-03-R1-R1 item A).
#
# The breach this fixes: backup.sh's RPO monitor took the newest
# snapshot in the repository at face value. A snapshot is written
# BEFORE its integrity check runs; when the check (or the run)
# failed, the snapshot still existed and `check` happily reported
# its age as the RPO — an unverified, possibly corrupt point
# masquerading as the newest valid recovery point.
#
# A snapshot is a QUALIFIED recovery point only when ALL hold:
#   1. it carries the tags `suzumail` AND `instance-<id>`, where
#      <id> is this deployment's persistent instance id — a
#      snapshot from another product or another instance sharing
#      the repository never counts;
#   2. its full snapshot id is recorded in the verified-points
#      registry (state/verified-points.json), which backup.sh
#      appends to ONLY after `restic check` passes for that run;
#   3. it still exists in the repository (retention may have
#      pruned it — the registry alone proves nothing).
#
# RPO is computed from the newest qualified point. Restore follows
# the same rule: `latest` resolves to the newest qualified point,
# and an unqualified snapshot needs an explicit operator override.
#
# The registry lives in state/ (it is part of the backup set, so a
# restored deploy root carries its qualification history with it).
#
# Callers must define restic_cmd() and SUZUMAIL_HOME before use
# (backup.sh / restore.sh / upgrade.sh all do).

VERIFIED_POINTS_FILE="$SUZUMAIL_HOME/state/verified-points.json"

ops_instance_id() {
  local f="$SUZUMAIL_HOME/state/instance-id"
  mkdir -p "$(dirname "$f")"
  [ -s "$f" ] || cat /proc/sys/kernel/random/uuid > "$f" 2>/dev/null \
    || echo "instance-$(hostname)-$$" > "$f"
  tr -d ' \n' < "$f"
}

mark_snapshot_verified() {
  # $1 = full snapshot id, $2 = check mode label. Called by
  # backup.sh ONLY after restic check has passed for the run that
  # produced the snapshot.
  python3 - "$VERIFIED_POINTS_FILE" "$1" "${2:-check}" <<'PYEOF'
import json, os, sys, time
path, sid, mode = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    reg = json.load(open(path))
except Exception:
    reg = []
if not any(isinstance(e, dict) and e.get("id") == sid for e in reg):
    reg.append({"id": sid,
                "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "check": mode})
os.makedirs(os.path.dirname(path), exist_ok=True)
tmp = path + ".tmp"
json.dump(reg, open(tmp, "w"), indent=1)
os.replace(tmp, path)
print(f"[points] snapshot {sid} marked VERIFIED ({mode})")
PYEOF
}

snapshot_is_verified() {
  # $1 = full or short snapshot id (prefix match, restic style).
  python3 - "$VERIFIED_POINTS_FILE" "$1" <<'PYEOF'
import json, sys
try:
    reg = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(1)
want = sys.argv[2]
ok = any(isinstance(e, dict) and e.get("id", "").startswith(want)
         for e in reg)
sys.exit(0 if ok else 1)
PYEOF
}

qualified_snapshots_json() {
  # Prints a JSON list [{"id": ..., "time": ...}] ascending by
  # time: repository snapshots that are qualified recovery points
  # for THIS instance (tag filter + registry membership).
  local inst
  inst="$(ops_instance_id)"
  restic_cmd snapshots --json 2>/dev/null \
    | VERIFIED_POINTS_FILE="$VERIFIED_POINTS_FILE" \
      INSTANCE_TAG="instance-$inst" python3 -c '
import json, os, sys
try:
    snaps = json.load(sys.stdin)
except Exception:
    snaps = []
try:
    reg = json.load(open(os.environ["VERIFIED_POINTS_FILE"]))
except Exception:
    reg = []
verified = {e["id"] for e in reg if isinstance(e, dict) and "id" in e}
tag = os.environ["INSTANCE_TAG"]
out = []
for s in snaps:
    tags = s.get("tags") or []
    if "suzumail" not in tags or tag not in tags:
        continue
    if s["id"] not in verified:
        continue
    out.append({"id": s["id"], "time": s["time"]})
out.sort(key=lambda x: x["time"])
print(json.dumps(out))'
}

newest_qualified_point() {
  # Prints "<epoch> <full-id>" of the newest qualified point, or
  # nothing when there is none.
  qualified_snapshots_json | python3 -c '
import json, sys, datetime
try:
    pts = json.load(sys.stdin)
except Exception:
    pts = []
if not pts:
    sys.exit(0)
newest = pts[-1]
t = newest["time"].replace("Z", "+00:00")
epoch = int(datetime.datetime.fromisoformat(t).timestamp())
print(epoch, newest["id"])'
}
