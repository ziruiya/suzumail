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
# Offsite persistence of the registry itself (GPT P2 review
# round 3, P2-03-R1-R1-R1): the backup-set copy is NOT enough.
# Snapshot S1 contains the registry as it was BEFORE S1 was
# verified; the registration happens after, so a host disk lost
# in that window takes S1's qualification — and the instance id
# itself — with it, and a fresh host would mint a NEW instance
# id that filters every prior point out. Therefore the instance
# id and the registry are ALSO persisted independently: every
# registration (and the instance id's creation) immediately
# pushes a dedicated REGISTRY snapshot (tags: suzumail +
# registry + instance-<id>) holding just those two files into
# the same offsite repository. A fresh host fetches the newest
# registry snapshot and recovers BOTH the original instance id
# and the latest qualification registry before resolving any
# point (points_registry_fetch; called automatically when the
# local registry is absent — see _points_registry_autofetch and
# ops_instance_id). Sync health is recorded in
# state/registry-sync.json; a failed sync is loud, and the next
# successful sync self-heals (it pushes the whole current
# registry, not a delta). Registry snapshots form their own
# restic forget group (different path set), so the data
# retention policy does not prune them on the data schedule.
#
# Callers must define restic_cmd() and SUZUMAIL_HOME before use
# (backup.sh / restore.sh / upgrade.sh all do).

VERIFIED_POINTS_FILE="$SUZUMAIL_HOME/state/verified-points.json"
INSTANCE_ID_FILE="$SUZUMAIL_HOME/state/instance-id"
REGISTRY_SYNC_FILE="$SUZUMAIL_HOME/state/registry-sync.json"
_POINTS_FETCH_TRIED=0

_registry_sync_record() {
  # $1 = ok (true|false), $2 = registry snapshot id or ""
  mkdir -p "$(dirname "$REGISTRY_SYNC_FILE")"
  python3 - "$REGISTRY_SYNC_FILE" "$1" "$2" <<'PYEOF'
import json, sys, time
path, ok, snap = sys.argv[1], sys.argv[2] == "true", sys.argv[3]
json.dump({"ok": ok, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "registry_snapshot": snap}, open(path, "w"), indent=1)
PYEOF
}

points_registry_sync() {
  # Push instance-id + verified-points registry into the
  # repository as a dedicated registry snapshot, NOW — not at
  # the next data backup. Best-effort but loud: returns nonzero
  # and records ok=false on failure; callers keep the local
  # registration (it is the fact) and the failure is visible in
  # state/registry-sync.json and on stderr.
  declare -F restic_cmd >/dev/null 2>&1 || {
    echo "[points] WARNING: restic_cmd undefined; registry NOT synced offsite" >&2
    _registry_sync_record false ""
    return 1
  }
  local files=() inst=""
  [ -f "$INSTANCE_ID_FILE" ] && files+=("$INSTANCE_ID_FILE")
  [ -f "$VERIFIED_POINTS_FILE" ] && files+=("$VERIFIED_POINTS_FILE")
  [ ${#files[@]} -gt 0 ] || return 0
  [ -f "$INSTANCE_ID_FILE" ] && inst="$(tr -d ' \n' < "$INSTANCE_ID_FILE")"
  local snap
  if snap="$(restic_cmd backup --tag suzumail --tag registry \
        ${inst:+--tag "instance-$inst"} --json "${files[@]}" 2>/dev/null \
      | python3 -c 'import json,sys
for line in sys.stdin:
    try: m = json.loads(line)
    except Exception: continue
    if m.get("message_type") == "summary":
        print(m["snapshot_id"]); break')"; [ -n "$snap" ]; then
    _registry_sync_record true "$snap"
    # stderr: ops_instance_id calls this before printing the id
    # and its stdout must stay exactly the id (see fetch).
    echo "[points] qualification registry synced offsite (registry snapshot $snap)" >&2
    return 0
  fi
  _registry_sync_record false ""
  echo "[points] WARNING: offsite registry sync FAILED — qualification registry exists only locally until the next successful sync" >&2
  return 1
}

points_registry_fetch() {
  # Recover instance-id + qualification registry from the newest
  # offsite registry snapshot. Install rules:
  #   * instance-id: installed when locally absent. A CONFLICT
  #     (local id differs from the offsite id) refuses (return 3)
  #     unless POINTS_REGISTRY_FORCE=1 — silently switching
  #     identity would orphan or misattribute recovery points.
  #   * verified-points: MERGED (union by snapshot id), never
  #     overwritten — a local registration the offsite copy has
  #     not seen yet must survive the fetch.
  # Returns 0 = registry found and applied; 1 = no registry
  # snapshot / repository unreachable; 3 = instance-id conflict.
  declare -F restic_cmd >/dev/null 2>&1 || return 1
  _POINTS_FETCH_TRIED=1
  local snap
  snap="$(restic_cmd snapshots --tag suzumail --tag registry --json 2>/dev/null \
    | python3 -c 'import json,sys
try: snaps = json.load(sys.stdin)
except Exception: snaps = []
print(snaps[-1]["id"] if snaps else "")')" || return 1
  [ -n "$snap" ] || return 1
  local tmp f_id f_reg
  tmp="$(mktemp -d)"
  if ! restic_cmd restore "$snap" --target "$tmp" >/dev/null 2>&1; then
    rm -rf "$tmp"; return 1
  fi
  f_id="$(find "$tmp" -name instance-id -print -quit)"
  f_reg="$(find "$tmp" -name verified-points.json -print -quit)"
  mkdir -p "$(dirname "$VERIFIED_POINTS_FILE")"
  REG_ID_FILE="$INSTANCE_ID_FILE" REG_FETCHED_ID="$f_id" \
  REG_LOCAL_POINTS="$VERIFIED_POINTS_FILE" REG_FETCHED_POINTS="$f_reg" \
  REG_FORCE="${POINTS_REGISTRY_FORCE:-0}" python3 - <<'PYEOF'
import json, os, sys
id_file = os.environ["REG_ID_FILE"]
f_id = os.environ["REG_FETCHED_ID"]
local_id = ""
if os.path.exists(id_file):
    local_id = open(id_file).read().strip()
fetched_id = open(f_id).read().strip() if f_id else ""
if fetched_id:
    if local_id and local_id != fetched_id \
            and os.environ["REG_FORCE"] != "1":
        print(f"[points] REFUSED: offsite registry belongs to instance "
              f"{fetched_id} but local instance id is {local_id}; "
              f"set POINTS_REGISTRY_FORCE=1 only if this host is "
              f"really that instance's successor", file=sys.stderr)
        sys.exit(3)
    if local_id != fetched_id:
        with open(id_file, "w") as fh:
            fh.write(fetched_id + "\n")
        # stderr, not stdout: ops_instance_id's stdout is captured
        # by callers (tag construction, qualification filters) and
        # must contain exactly the id — a log line here silently
        # disqualifies every recovery point on a state-lost host.
        print(f"[points] instance id recovered from offsite registry: {fetched_id}",
              file=sys.stderr)
points_file = os.environ["REG_LOCAL_POINTS"]
f_reg = os.environ["REG_FETCHED_POINTS"]
try:
    local_reg = json.load(open(points_file))
except Exception:
    local_reg = []
fetched_reg = []
if f_reg:
    try:
        fetched_reg = json.load(open(f_reg))
    except Exception:
        fetched_reg = []
by_id = {}
for e in local_reg + fetched_reg:
    if isinstance(e, dict) and "id" in e:
        by_id.setdefault(e["id"], e)
merged = sorted(by_id.values(), key=lambda e: e.get("verified_at", ""))
tmp = points_file + ".tmp"
json.dump(merged, open(tmp, "w"), indent=1)
os.replace(tmp, points_file)
print(f"[points] qualification registry recovered: {len(merged)} verified point(s)",
      file=sys.stderr)
PYEOF
  local rc=$?
  rm -rf "$tmp"
  [ $rc -eq 0 ] && echo "[points] registry recovered from offsite registry snapshot $snap" >&2
  return $rc
}

_points_registry_autofetch() {
  # When the local registry file is absent (fresh host, state/
  # lost), try ONCE per process to recover it from the offsite
  # registry stream before any qualification question is
  # answered. Disable with POINTS_REGISTRY_AUTOFETCH=0.
  [ -f "$VERIFIED_POINTS_FILE" ] && return 0
  [ "$_POINTS_FETCH_TRIED" = "1" ] && return 0
  _POINTS_FETCH_TRIED=1
  [ "${POINTS_REGISTRY_AUTOFETCH:-1}" = "1" ] || return 0
  points_registry_fetch || true
}

ops_instance_id() {
  local f="$INSTANCE_ID_FILE"
  mkdir -p "$(dirname "$f")"
  if [ ! -s "$f" ]; then
    # State loss must not mint a new identity (GPT round 3): the
    # original id is recoverable from the offsite registry —
    # fetch BEFORE even considering generating one.
    points_registry_fetch || true
  fi
  if [ ! -s "$f" ]; then
    cat /proc/sys/kernel/random/uuid > "$f" 2>/dev/null \
      || echo "instance-$(hostname)-$$" > "$f"
    # A newborn id is persisted offsite from birth, so even a
    # host lost before its first backup keeps its identity.
    points_registry_sync || true
  fi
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
  # The registration is only durable once it also exists OFFSITE:
  # this snapshot's own copy of the registry predates the
  # registration (P2-03-R1-R1-R1). Sync immediately; a sync
  # failure is loud but does not un-happen the local fact.
  points_registry_sync || true
}

snapshot_is_verified() {
  # $1 = full or short snapshot id (prefix match, restic style).
  _points_registry_autofetch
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
  _points_registry_autofetch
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
