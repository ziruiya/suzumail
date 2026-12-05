#!/bin/bash
# SALES-08 R4 live orchestration (host side, UMIDORI).
# Part "hooks": settlement-class re-verification on the test-hooks
# build (M-02 core / M-04 re-verify only):
#   A  never committed (kill after debit)      -> refund
#   B  committed, delivered + dequeued         -> confirm (refund = FAIL)
#   B2 committed, still in queue at reconcile  -> confirm
#   D  in-flight protection (no kill)          -> fresh journal of a
#      still-executing submission is never settled by a concurrent
#      submission's reconcile pass
# Part "main": promotion marker read-back re-verify (M-04) on the
# shipped candidate binary (matrix3 phase p6c; the cell records the
# measured visibility lag -- eventual-visibility evidence, NOT an
# instant readback).
set -u
BASE=/root/s08d
NET=s08d-net
LOG=$BASE/logs
RES=$BASE/work/results-hooks.jsonl
mkdir -p $LOG $BASE/stalwart/etc $BASE/stalwart/data $BASE/hooks-etc $BASE/hooks-data $BASE/work
log() { echo "[orch4 $1] $2" | tee -a $LOG/orchestrate4.log; }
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

hooks_ready() {
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08d-driver python /work/scripts/probeh.py 2>/dev/null; then
      log hooks "ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log hooks "FAILED to become ready"; docker logs s08d-hooks 2>&1 | tail -20 >> $LOG/orchestrate4.log
  return 1
}

HOOKBIN=$BASE/stalwart-hooks-bin
start_hooks() { # extra env assignments...
  docker rm -f s08d-hooks >/dev/null 2>&1
  docker run -d --name s08d-hooks --network $NET \
    -v $BASE/hooks-etc:/etc/stalwart \
    -v $BASE/hooks-data:/var/lib/stalwart \
    -v $HOOKBIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08d-Hooks-Admin-42" "$@" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate4.log 2>&1
  hooks_ready
}

crash() { # crash4 args...
  docker run --rm --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py "$@" 2>&1 | tee -a $LOG/crash4.log
  return ${PIPESTATUS[0]}
}

hooks_dump() { # label
  SEED_DB=$BASE/hooks-data/data.db python3 $BASE/seed4.py dump > $LOG/hooks-dump-$1.txt 2>&1
  cat $LOG/hooks-dump-$1.txt >> $LOG/orchestrate4.log
}

day_count_is() { # dumpfile expected -> 0/1
  grep -A2 "suzu-send-quota:v1:" "$1" | grep -q "'day_count': $2"
}
has_pending() { grep -q "pending:" "$1"; }
has_committed() { grep -q "committed:" "$1"; }
pending_rows() { grep -c "^  pending:" "$1"; }

hooks_part() {
  docker network create $NET >/dev/null 2>&1
  write_config
  rm -f $RES
  # ---------- Case A: kill AFTER debit, BEFORE queue ----------
  rm -rf $BASE/hooks-data; mkdir -p $BASE/hooks-data
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=20000 || return 1
  crash setup
  docker rm -f s08d-sender >/dev/null 2>&1
  docker run -d --name s08d-sender --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py send CRASH-A >/dev/null
  sleep 6
  hooks_dump A-pre-kill
  if has_pending $LOG/hooks-dump-A-pre-kill.txt && ! has_committed $LOG/hooks-dump-A-pre-kill.txt; then
    cell "m02.a.journal-before-kill" PASS "pending debit journaled (v2), no commit fact, queue not yet written"
  else
    cell "m02.a.journal-before-kill" FAIL "unexpected rows pre-kill (see dump A-pre-kill)"
  fi
  docker kill s08d-hooks >/dev/null; log hooks "killed mid-submission (case A)"
  docker start s08d-hooks >/dev/null; hooks_ready || return 1
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-A"; then
    cell "m02.a.message-not-queued" FAIL "CRASH-A reached the local mailbox"
  else
    cell "m02.a.message-not-queued" PASS "local mailbox has no CRASH-A"
  fi
  hooks_dump A-post-restart
  if has_pending $LOG/hooks-dump-A-post-restart.txt; then
    cell "m02.a.journal-survives-crash" PASS "pending row still present until reconcile"
  else
    cell "m02.a.journal-survives-crash" FAIL "pending row vanished without reconcile"
  fi
  crash sendonly AFTER-A 1
  hooks_dump A-post-reconcile
  if has_pending $LOG/hooks-dump-A-post-reconcile.txt || has_committed $LOG/hooks-dump-A-post-reconcile.txt; then
    cell "m02.a.never-committed-refunded" FAIL "journal/commit rows remain after reconcile"
  elif day_count_is $LOG/hooks-dump-A-post-reconcile.txt 1; then
    cell "m02.a.never-committed-refunded" PASS "no commit fact -> refunded; day_count=1 (only AFTER-A)"
  else
    cell "m02.a.never-committed-refunded" FAIL "unexpected state after reconcile (see dump)"
  fi
  docker rm -f s08d-sender >/dev/null 2>&1
  # ---------- Case B: kill AFTER queue, BEFORE confirm; delivery dequeues ----------
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_QUEUE_MS=20000 || return 1
  docker rm -f s08d-sender >/dev/null 2>&1
  docker run -d --name s08d-sender --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py send CRASH-B >/dev/null
  sleep 6
  hooks_dump B-pre-kill
  if has_pending $LOG/hooks-dump-B-pre-kill.txt && has_committed $LOG/hooks-dump-B-pre-kill.txt; then
    cell "m02.b.commit-fact-before-kill" PASS "pending journal AND persistent commit fact present after queue commit, before confirm"
  else
    cell "m02.b.commit-fact-before-kill" FAIL "expected pending+committed rows pre-kill (see dump B-pre-kill)"
  fi
  docker kill s08d-hooks >/dev/null; log hooks "killed after queue commit (case B)"
  docker start s08d-hooks >/dev/null; hooks_ready || return 1
  sleep 4
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-B"; then
    cell "m02.b.message-delivered-dequeued" PASS "CRASH-B delivered to local mailbox after restart (queue record gone)"
  else
    cell "m02.b.message-delivered-dequeued" FAIL "CRASH-B missing from local mailbox"
  fi
  crash sendonly AFTER-B 1
  hooks_dump B-post-reconcile
  if has_pending $LOG/hooks-dump-B-post-reconcile.txt || has_committed $LOG/hooks-dump-B-post-reconcile.txt; then
    cell "m02.b.committed-dequeued-confirmed" FAIL "journal/commit rows remain after reconcile"
  elif day_count_is $LOG/hooks-dump-B-post-reconcile.txt 3; then
    cell "m02.b.committed-dequeued-confirmed" PASS "commit fact -> confirmed; day_count=3 (AFTER-A + CRASH-B + AFTER-B), delivered debit NOT refunded"
  elif day_count_is $LOG/hooks-dump-B-post-reconcile.txt 2; then
    cell "m02.b.committed-dequeued-confirmed" FAIL "day_count=2: DELIVERED MESSAGE WAS REFUNDED (hard FAIL, R4 assertion rule)"
  else
    cell "m02.b.committed-dequeued-confirmed" FAIL "unexpected state after reconcile (see dump)"
  fi
  docker rm -f s08d-sender >/dev/null 2>&1
  # ---------- Case B2: kill AFTER queue; delivery stalled (still in queue) ----------
  crash setpeerquota 1
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_QUEUE_MS=20000 || return 1
  docker rm -f s08d-sender >/dev/null 2>&1
  docker run -d --name s08d-sender --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py send CRASH-B2 >/dev/null
  sleep 6
  hooks_dump B2-pre-kill
  if has_pending $LOG/hooks-dump-B2-pre-kill.txt && has_committed $LOG/hooks-dump-B2-pre-kill.txt; then
    cell "m02.b2.commit-fact-before-kill" PASS "pending journal AND commit fact present after queue commit"
  else
    cell "m02.b2.commit-fact-before-kill" FAIL "expected pending+committed rows pre-kill (see dump B2-pre-kill)"
  fi
  docker kill s08d-hooks >/dev/null; log hooks "killed after queue commit (case B2)"
  docker start s08d-hooks >/dev/null; hooks_ready || return 1
  sleep 5
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-B2"; then
    cell "m02.b2.still-in-queue-at-reconcile" FAIL "CRASH-B2 already delivered; cannot evidence still-in-queue class"
  else
    cell "m02.b2.still-in-queue-at-reconcile" PASS "CRASH-B2 not in peer mailbox at reconcile time (peer quota 1B defers delivery; message still queued)"
  fi
  crash sendonly AFTER-B2 1
  hooks_dump B2-post-reconcile
  if has_pending $LOG/hooks-dump-B2-post-reconcile.txt || has_committed $LOG/hooks-dump-B2-post-reconcile.txt; then
    cell "m02.b2.committed-inqueue-confirmed" FAIL "journal/commit rows remain after reconcile"
  elif day_count_is $LOG/hooks-dump-B2-post-reconcile.txt 5; then
    cell "m02.b2.committed-inqueue-confirmed" PASS "commit fact -> confirmed while still queued; day_count=5 (cumulative), debit NOT refunded"
  else
    cell "m02.b2.committed-inqueue-confirmed" FAIL "unexpected state after reconcile (see dump)"
  fi
  docker rm -f s08d-sender >/dev/null 2>&1
  crash setpeerquota 20000000000
  ARRIVED=""
  for i in $(seq 1 40); do
    SUBJ=$(crash subjects)
    if echo "$SUBJ" | grep -q "CRASH-B2"; then ARRIVED="after ~$((i*8))s"; break; fi
    sleep 8
  done
  if [ -n "$ARRIVED" ]; then
    cell "m02.b2.delivered-after-unblock" PASS "CRASH-B2 delivered once peer quota restored ($ARRIVED)"
  else
    cell "m02.b2.delivered-after-unblock" FAIL "CRASH-B2 not delivered within ~320s of quota restore"
  fi
  docker rm -f s08d-hooks >/dev/null 2>&1
  log hooks "HOOKS PART DONE"
}

d_part() {
  docker network create $NET >/dev/null 2>&1
  write_config
  rm -rf $BASE/hooks-data; mkdir -p $BASE/hooks-data
  start_hooks -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=25000 || return 1
  crash setup
  docker rm -f s08d-sender s08d-sender2 >/dev/null 2>&1
  docker run -d --name s08d-sender --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py send INFLIGHT-A >/dev/null
  sleep 6
  docker run -d --name s08d-sender2 --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash4.py sendonly INFLIGHT-B 1 >/dev/null
  sleep 7
  hooks_dump D-mid
  if [ "$(pending_rows $LOG/hooks-dump-D-mid.txt)" = "2" ] && ! has_committed $LOG/hooks-dump-D-mid.txt; then
    cell "m02.d.inflight-not-settled" PASS "both pending journals untouched by the concurrent reconcile pass (2 pending, 0 committed)"
  else
    cell "m02.d.inflight-not-settled" FAIL "unexpected rows mid-flight (see dump D-mid)"
  fi
  if day_count_is $LOG/hooks-dump-D-mid.txt 2; then
    cell "m02.d.inflight-not-refunded" PASS "day_count=2 mid-flight: the in-flight debit was NOT refunded by reconcile"
  else
    cell "m02.d.inflight-not-refunded" FAIL "day_count drifted mid-flight (see dump D-mid)"
  fi
  sleep 45
  hooks_dump D-final
  if has_pending $LOG/hooks-dump-D-final.txt || has_committed $LOG/hooks-dump-D-final.txt; then
    cell "m02.d.both-confirm-normally" FAIL "journal/commit rows remain after both submissions completed"
  elif day_count_is $LOG/hooks-dump-D-final.txt 2; then
    cell "m02.d.both-confirm-normally" PASS "both submissions queued and confirmed normally; day_count=2"
  else
    cell "m02.d.both-confirm-normally" FAIL "unexpected final state (see dump D-final)"
  fi
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "INFLIGHT-A"; then
    cell "m02.d.message-delivered" PASS "INFLIGHT-A delivered to local mailbox"
  else
    cell "m02.d.message-delivered" FAIL "INFLIGHT-A missing from local mailbox"
  fi
  docker rm -f s08d-sender s08d-sender2 s08d-hooks >/dev/null 2>&1
  log hooks "D PART DONE"
}

# ---------------------------------------------------------------- main
start_stalwart() {
  docker rm -f s08d-stalwart >/dev/null 2>&1
  docker run -d --name s08d-stalwart --network $NET \
    -v $BASE/stalwart/etc:/etc/stalwart \
    -v $BASE/stalwart/data:/var/lib/stalwart \
    -v $BASE/stalwart-bin:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08d-Live-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate4.log 2>&1
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08d-driver python /work/scripts/probe.py 2>/dev/null; then
      log main "stalwart ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log main "stalwart FAILED"; docker logs s08d-stalwart 2>&1 | tail -30 >> $LOG/orchestrate4.log
  return 1
}

start_app() {
  docker rm -f s08d-app >/dev/null 2>&1
  docker run -d --name s08d-app --network $NET \
    -v $BASE/work:/work \
    s08d-driver python /work/scripts/app_runner.py --work-dir /work --port 8094 \
    >> $LOG/orchestrate4.log 2>&1
  for i in $(seq 1 45); do
    if docker exec s08d-app python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8094/api/v1/sales/session', timeout=3)" 2>/dev/null; then
      log main "app ready"; return 0
    fi
    sleep 2
  done
  log main "app FAILED"; return 1
}

driver() { # phase-name
  docker run --rm --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/matrix3.py "$1" 2>&1 | tee -a $LOG/driver-$1.log
  return ${PIPESTATUS[0]}
}

main_part() {
  docker network create $NET >/dev/null 2>&1
  write_config
  rm -rf $BASE/stalwart/data; mkdir -p $BASE/stalwart/data
  rm -f $BASE/work/results.jsonl $BASE/work/sales.db $BASE/work/matrix-state.json
  start_stalwart || return 1
  start_app || return 1
  driver setup || log warn "setup phase nonzero"
  driver p6c || log warn "p6c phase nonzero"
  docker rm -f s08d-app s08d-stalwart >/dev/null 2>&1
  log main "MAIN PART DONE"
}

case "${1:-}" in
  main) main_part ;;
  hooks) hooks_part ;;
  d) d_part ;;
  *) echo "usage: $0 main|hooks" ;;
esac
