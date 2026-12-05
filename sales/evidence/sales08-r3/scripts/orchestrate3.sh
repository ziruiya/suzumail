#!/bin/bash
# SALES-08 R3 live orchestration (host side, UMIDORI).
# Part "main": candidate binary stack + matrix3 phases + seed cycles.
# Part "hooks": test-hooks binary stack (crash recovery + queue
# failure). The shipped candidate binary contains no test hooks.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
RES=$BASE/work/results.jsonl
mkdir -p $LOG $BASE/stalwart/etc $BASE/stalwart/data $BASE/hooks-etc $BASE/hooks-data
log() { echo "[orch3 $1] $2" | tee -a $LOG/orchestrate3.log; }
cell() { python3 - "$1" "$2" "$3" >> $RES <<'PY'
import json, sys
print(json.dumps({"cell": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3][:800]}))
PY
}

write_config() {
  cat > $BASE/stalwart/etc/config.json <<'JSON'
{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}
JSON
  cp $BASE/stalwart/etc/config.json $BASE/hooks-etc/config.json
}

start_stalwart() {
  docker rm -f s08c-stalwart >/dev/null 2>&1
  docker run -d --name s08c-stalwart --network $NET \
    -v $BASE/stalwart/etc:/etc/stalwart \
    -v $BASE/stalwart/data:/var/lib/stalwart \
    -v $BASE/stalwart-bin:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08c-Live-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate3.log 2>&1
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/probe.py 2>/dev/null; then
      log start "stalwart ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log start "stalwart FAILED"; docker logs s08c-stalwart 2>&1 | tail -30 >> $LOG/orchestrate3.log
  return 1
}
stop_stalwart() { docker rm -f s08c-stalwart >/dev/null 2>&1; log stop "stalwart stopped"; }

start_app() {
  docker rm -f s08c-app >/dev/null 2>&1
  docker run -d --name s08c-app --network $NET \
    -v $BASE/work:/work \
    s08c-driver python /work/scripts/app_runner.py --work-dir /work --port 8094 \
    >> $LOG/orchestrate3.log 2>&1
  for i in $(seq 1 45); do
    if docker exec s08c-app python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8094/api/v1/sales/session', timeout=3)" 2>/dev/null; then
      log start "app ready"; return 0
    fi
    sleep 2
  done
  log start "app FAILED"; return 1
}
stop_app() { docker rm -f s08c-app >/dev/null 2>&1; }

driver() { # phase-name
  docker run --rm --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/matrix3.py "$1" 2>&1 | tee -a $LOG/driver-$1.log
  return ${PIPESTATUS[0]}
}

# map the single NEW quota state row created since the last mapping
# to account $1 (seed dumps diffed; keys recorded in account-map.txt)
map_new_row() {
  stop_stalwart
  python3 $BASE/seed3.py dump > $LOG/dump-$1.txt 2>&1
  python3 - "$1" <<'PY'
import re, sys
name = sys.argv[1]
base = "/root/s08c"
known = set()
try:
    known = {l.split()[1] for l in open(f"{base}/account-map.txt") if l.strip()}
except FileNotFoundError:
    pass
rows = []
cur = None
for line in open(f"{base}/logs/dump-{name}.txt"):
    m = re.search(r"key=b'suzu-send-quota:v1:(\d+)'", line)
    if m:
        cur = m.group(1)
    if "state:" in line and cur:
        rows.append(cur); cur = None
new = [r for r in rows if r not in known]
assert len(new) == 1, f"expected exactly 1 new state row for {name}, got {new} (all={rows})"
with open(f"{base}/account-map.txt", "a") as fh:
    fh.write(f"{name} {new[0]}\n")
print(f"mapped {name} -> account_id {new[0]}")
PY
}

uid_of() { awk -v n="$1" '$1==n {print $2}' $BASE/account-map.txt; }

seed_for() { # name, seed args...
  local name=$1; shift
  stop_stalwart
  python3 $BASE/seed3.py set "$(uid_of "$name")" "$@" 2>&1 | tee -a $LOG/seed.log
  start_stalwart
}

main_part() {
  docker network create $NET >/dev/null 2>&1
  write_config
  rm -f $RES $BASE/account-map.txt
  start_stalwart || return 1
  start_app || return 1
  driver setup || log warn "setup phase nonzero"
  stop_stalwart; python3 $BASE/seed3.py dump > $LOG/dump-setup.txt 2>&1
  python3 - <<'PY'
import re
rows = []
cur = None
for line in open("/root/s08c/logs/dump-setup.txt"):
    m = re.search(r"key=b'suzu-send-quota:v1:(\d+)'", line)
    if m:
        cur = m.group(1)
    if "state:" in line and cur:
        rows.append(cur); cur = None
assert len(rows) == 1, f"expected only cap1 row after setup, got {rows}"
open("/root/s08c/account-map.txt", "w").write(f"cap1 {rows[0]}\n")
print("cap1 ->", rows[0])
PY
  start_stalwart || return 1
  driver qsetup2 || log warn "qsetup2 nonzero"
  map_new_row bound2
  start_stalwart || return 1
  driver qsetup2b || log warn "qsetup2b nonzero"
  map_new_row cap2
  start_stalwart || return 1
  driver qsetup3 || log warn "qsetup3 nonzero"
  map_new_row bound3
  start_stalwart || return 1
  driver p587 || log warn "p587 nonzero (587 listener check)"
  driver q1 || log warn "q1 nonzero"
  driver q4d || log warn "q4d nonzero"
  driver p6b || log warn "p6b nonzero"
  docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/e2e3.py 2>&1 | tee $LOG/driver-e2e3.log
  # --- L2 boundaries (bound2) ---
  seed_for bound2 --fresh-indexes --day-count 199 --hour-count 49 --bucket-milli 50000
  driver q4a || log warn "q4a nonzero"
  seed_for bound2 --fresh-indexes --day-count 200 --hour-count 0 --bucket-milli 50000
  driver q4a2 || log warn "q4a2 nonzero"
  seed_for bound2 --fresh-indexes --day-count 0 --hour-count 50 --bucket-milli 50000
  driver q4a3 || log warn "q4a3 nonzero"
  seed_for bound2 --fresh-indexes --day-count 0 --hour-count 0 --bucket-milli 0 --ts-ago 0
  driver q4b || log warn "q4b nonzero"
  seed_for bound2 --fresh-indexes --day-count 0 --hour-count 0 --bucket-milli 50000
  driver q4b2 || log warn "q4b2 nonzero"
  # --- L3 boundaries (bound3) ---
  seed_for bound3 --fresh-indexes --day-count 499 --hour-count 99 --bucket-milli 50000
  driver q4c || log warn "q4c nonzero"
  seed_for bound3 --fresh-indexes --day-count 500 --hour-count 0 --bucket-milli 50000
  driver q4c2 || log warn "q4c2 nonzero"
  seed_for bound3 --fresh-indexes --day-count 0 --hour-count 100 --bucket-milli 50000
  driver q4c3 || log warn "q4c3 nonzero"
  # --- cross-window concurrency (bound3, stale hour with junk count) ---
  seed_for bound3 --stale-hour --day-count 0 --hour-count 999 --bucket-milli 50000
  driver q4e || log warn "q4e nonzero"
  stop_stalwart
  python3 $BASE/seed3.py dump > $LOG/dump-after-q4e.txt 2>&1
  # --- old-clock / future stored windows (cap2, L1) ---
  seed_for cap2 --future-day --future-hour --day-count 49 --hour-count 19 --bucket-milli 20000
  driver q5 || log warn "q5 nonzero"
  stop_app; stop_stalwart
  log main "MAIN PART DONE"
}

# ---------------------------------------------------------------- hooks
HOOKBIN=$BASE/stalwart-hooks-bin
hooks_ready() {
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/probeh.py 2>/dev/null; then
      log hooks "ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log hooks "FAILED to become ready"; docker logs s08c-hooks 2>&1 | tail -20 >> $LOG/orchestrate3.log
  return 1
}

start_hooks() { # extra env assignments...
  docker rm -f s08c-hooks >/dev/null 2>&1
  docker run -d --name s08c-hooks --network $NET \
    -v $BASE/hooks-etc:/etc/stalwart \
    -v $BASE/hooks-data:/var/lib/stalwart \
    -v $HOOKBIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" "$@" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate3.log 2>&1
  hooks_ready
}

crash() { # crash3 args...
  docker run --rm --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/crash3.py "$@" 2>&1 | tee -a $LOG/crash3.log
  return ${PIPESTATUS[0]}
}

hooks_dump() { # label
  python3 $BASE/seedh.py dump > $LOG/hooks-dump-$1.txt 2>&1
  cat $LOG/hooks-dump-$1.txt >> $LOG/orchestrate3.log
}

hooks_part() {
  docker network create $NET >/dev/null 2>&1
  write_config
  # ---------- Case A: kill AFTER debit, BEFORE queue ----------
  rm -rf $BASE/hooks-data; mkdir -p $BASE/hooks-data
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=20000 || return 1
  crash setup
  docker rm -f s08c-sender >/dev/null 2>&1
  docker run -d --name s08c-sender --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/crash3.py send CRASH-A >/dev/null
  sleep 6
  hooks_dump A-pre-kill
  if grep -q "pending:" $LOG/hooks-dump-A-pre-kill.txt; then
    cell "m02.crash-a.journal-present-before-kill" PASS "pending debit journaled, queue not yet written"
  else
    cell "m02.crash-a.journal-present-before-kill" FAIL "no pending row found pre-kill"
  fi
  docker kill s08c-hooks >/dev/null; log hooks "killed mid-submission (case A)"
  docker start s08c-hooks >/dev/null; hooks_ready || return 1
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-A"; then
    cell "m02.crash-a.message-not-queued" FAIL "CRASH-A reached the local mailbox"
  else
    cell "m02.crash-a.message-not-queued" PASS "local mailbox has no CRASH-A"
  fi
  hooks_dump A-post-restart
  if grep -q "pending:" $LOG/hooks-dump-A-post-restart.txt; then
    cell "m02.crash-a.journal-survives-crash" PASS "pending row still present until reconcile"
  else
    cell "m02.crash-a.journal-survives-crash" FAIL "pending row vanished without reconcile"
  fi
  crash sendonly AFTER-A 1
  hooks_dump A-post-reconcile
  if grep -q "pending:" $LOG/hooks-dump-A-post-reconcile.txt; then
    cell "m02.crash-a.reconcile-refunds" FAIL "pending row remains after next submission"
  elif grep -A1 "suzu-send-quota:v1:" $LOG/hooks-dump-A-post-reconcile.txt | grep -q "'day_count': 1"; then
    cell "m02.crash-a.reconcile-refunds" PASS "journal settled; day_count=1 (only AFTER-A) -- killed debit refunded"
  else
    cell "m02.crash-a.reconcile-refunds" FAIL "unexpected state after reconcile (see dump)"
  fi
  docker rm -f s08c-sender >/dev/null 2>&1
  # ---------- Case B: kill AFTER queue, BEFORE confirm ----------
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_QUEUE_MS=20000 || return 1
  docker rm -f s08c-sender >/dev/null 2>&1
  docker run -d --name s08c-sender --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/crash3.py send CRASH-B >/dev/null
  sleep 6
  hooks_dump B-pre-kill
  docker kill s08c-hooks >/dev/null; log hooks "killed after queue commit (case B)"
  docker start s08c-hooks >/dev/null; hooks_ready || return 1
  sleep 4
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-B"; then
    cell "m02.crash-b.message-was-queued" PASS "CRASH-B delivered to local mailbox after restart"
  else
    cell "m02.crash-b.message-was-queued" FAIL "CRASH-B missing from local mailbox"
  fi
  crash sendonly AFTER-B 1
  hooks_dump B-post-reconcile
  if grep -q "pending:" $LOG/hooks-dump-B-post-reconcile.txt; then
    cell "m02.crash-b.reconcile-confirms" FAIL "pending row remains after next submission"
  elif grep -A1 "suzu-send-quota:v1:" $LOG/hooks-dump-B-post-reconcile.txt | grep -q "'day_count': 2"; then
    cell "m02.crash-b.reconcile-confirms" PASS "journal settled; day_count=2 (CRASH-B kept + AFTER-B) -- queued debit confirmed, not refunded"
  else
    cell "m02.crash-b.reconcile-confirms" FAIL "unexpected state after reconcile (see dump)"
  fi
  docker rm -f s08c-sender >/dev/null 2>&1
  docker rm -f s08c-hooks >/dev/null 2>&1
  # ---------- Case C: queue write fails (store full) after debit ----------
  docker run -d --name s08c-hooks --network $NET \
    -v $BASE/hooks-etc:/etc/stalwart \
    --tmpfs /var/lib/stalwart:size=24M \
    -v $HOOKBIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate3.log 2>&1
  hooks_ready || return 1
  crash setup
  FREEKB=$(docker exec s08c-hooks sh -c "df -k /var/lib/stalwart | tail -1 | awk '{print \$4}'")
  FILL=$(( (FREEKB - 256) / 1024 ))
  log hooks "case C: free=${FREEKB}KB, filling ${FILL}MB"
  docker exec s08c-hooks sh -c "dd if=/dev/zero of=/var/lib/stalwart/filler bs=1M count=$FILL 2>/dev/null; sync"
  OUT=$(crash sendbig BIGFAIL 5 1048576)
  echo "$OUT" >> $LOG/orchestrate3.log
  if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 451'; then
    cell "m02.queue-failure.rejected-451" PASS "queue write failed on full store; submission rejected 451"
  else
    cell "m02.queue-failure.rejected-451" FAIL "unexpected outcome: $OUT"
  fi
  docker exec s08c-hooks rm -f /var/lib/stalwart/filler
  OUT=$(crash sendonly AFTER-C 20)
  if echo "$OUT" | grep -q '"ok": true'; then
    cell "m02.queue-failure.no-quota-consumed" PASS "full L1 burst (20) still available after the failed submission"
  else
    cell "m02.queue-failure.no-quota-consumed" FAIL "burst not fully available: $OUT"
  fi
  OUT=$(crash sendonly AFTER-C2 1)
  if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 452'; then
    cell "m02.queue-failure.burst-exact" PASS "21st recipient rejected per-minute: failed send consumed exactly nothing"
  else
    cell "m02.queue-failure.burst-exact" FAIL "unexpected outcome: $OUT"
  fi
  docker rm -f s08c-hooks >/dev/null 2>&1
  log hooks "HOOKS PART DONE"
}

case "${1:-}" in
  main) main_part ;;
  hooks) hooks_part ;;
  *) echo "usage: $0 main|hooks" ;;
esac
