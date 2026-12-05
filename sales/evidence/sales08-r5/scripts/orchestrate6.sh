#!/bin/bash
# SALES-08 R5 rework targeted evidence cell: the REVERSE commit/refund
# race left open by the SALES-08 R4 supplement verdict (Dot M-02
# residual REFUND_COMMIT_FACT_ATOMIC_ASSERTION).
#
# Scenario (identical staging for both runs):
#   - Submission A (crash1@s08.local, 1 external + 1 local rcpt) is
#     held in the debit -> queue window by the test-hooks pause
#     (400 s > the 300 s in-flight grace).
#   - At T0+320 s, submission B (same account) reconciles: A's
#     journal is older than the grace window and has no commit fact,
#     so reconcile enters refund_debit for A. B completes the
#     commit-fact pre-check (absent) and is then parked INSIDE
#     refund_debit by the new test hook (120 s), before its refund
#     batch is built.
#   - At ~T0+404 s A resumes and queues: the queue batch commits the
#     queue record + commit fact (journal still present). A is then
#     parked in the after-queue window (90 s, one-shot token re-armed
#     at T0+390), so journal AND commit fact coexist.
#   - At ~T0+440 s B resumes and runs its refund batch.
# Runs:
#   control  hooks-only build of the pre-fix code (commit d0e2180:
#            staging hooks, NO refund assertion): expect B's refund
#            batch to succeed -> A's counters restored although A's
#            message is queued and delivered; final day_count=1
#            (only B charged) -> reverse race reproduced.
#   fixed    hooks build with the refund batch commit-fact
#            assertion: expect B's batch to fail on the assertion,
#            B to re-read the commit fact and settle A via the
#            confirm path -> counters NOT restored; final
#            day_count=2 (A + B charged); hooks log markers present.
set -u
BASE=/root/s08f
NET=s08d-net
LOG=$BASE/logs
RES=$BASE/work/results6.jsonl
mkdir -p $LOG $BASE/work
log() { echo "[orch6 $1] $2" | tee -a $LOG/orchestrate6.log; }
cell() { python3 - "$1" "$2" "$3" >> $RES <<'PY'
import json, sys
print(json.dumps({"cell": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3][:900]}))
PY
}

crash() {
  docker run --rm --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py "$@" 2>&1 | tee -a $LOG/crash6.log
  return ${PIPESTATUS[0]}
}
dump() { # datadir outfile
  SEED_DB=$1/data.db python3 $BASE/work/scripts/seed4.py dump > $2 2>&1
  cat $2 >> $LOG/orchestrate6.log
}
day_count_is() { grep -A2 "suzu-send-quota:v1:" "$1" | grep -q "'day_count': $2"; }
pending_rows() { grep -c "^  pending:" "$1"; }
committed_rows() { grep -c "^  committed:" "$1"; }

ready() {
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08d-driver python /work/scripts/probeh.py 2>/dev/null; then
      log $1 "hooks ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log $1 "FAILED to become ready"; docker logs s08d-hooks 2>&1 | tail -20 >> $LOG/orchestrate6.log
  return 1
}
wait_exit() { # container timeout_s -> 0 if exited
  local c=$1 t=$2 i=0
  while [ $i -lt $t ]; do
    if [ "$(docker inspect -f '{{.State.Running}}' $c 2>/dev/null)" != "true" ]; then return 0; fi
    sleep 5; i=$((i+5))
  done
  return 1
}
sleep_until() { # epoch
  local now; now=$(date +%s); local d=$(( $1 - now )); [ $d -gt 0 ] && sleep $d; return 0
}

run_cell() { # label bin mode
  local L=$1 BIN=$2 MODE=$3
  local D=$BASE/$L-data E=$BASE/$L-etc
  rm -rf $D $E; mkdir -p $D $E
  printf '{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}' > $E/config.json
  touch $E/pause-once.token $E/refund-once.token
  docker network create $NET >/dev/null 2>&1
  docker rm -f s08d-hooks s08f-senderA s08f-senderB >/dev/null 2>&1
  docker run -d --name s08d-hooks --network $NET \
    -v $E:/etc/stalwart -v $D:/var/lib/stalwart \
    -v $BIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08d-Hooks-Admin-42" \
    -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=400000 \
    -e SUZU_QUOTA_TEST_PAUSE_AFTER_QUEUE_MS=90000 \
    -e SUZU_QUOTA_TEST_PAUSE_ONCE_FILE=/etc/stalwart/pause-once.token \
    -e SUZU_QUOTA_TEST_PAUSE_IN_REFUND_MS=120000 \
    -e SUZU_QUOTA_TEST_PAUSE_IN_REFUND_ONCE_FILE=/etc/stalwart/refund-once.token \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate6.log 2>&1
  ready $L || return 1
  crash setup >/dev/null
  local T0; T0=$(date +%s); log $L "T0=$T0 A starts (after-debit pause 400s)"
  docker run -d --name s08f-senderA --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py send REV$L-A >/dev/null
  sleep 8
  dump $D $LOG/rev$L-dump-E1.txt
  if [ "$(pending_rows $LOG/rev$L-dump-E1.txt)" = "1" ] && [ "$(committed_rows $LOG/rev$L-dump-E1.txt)" = "0" ] && day_count_is $LOG/rev$L-dump-E1.txt 1; then
    cell "rev$L.e1.a-inflight-journaled" PASS "A debited and journaled, no commit fact, day_count=1; A held in debit->queue window"
  else
    cell "rev$L.e1.a-inflight-journaled" FAIL "unexpected E1 state (see rev$L-dump-E1.txt)"
  fi
  sleep_until $((T0+320))
  log $L "B starts at T0+$(( $(date +%s) - T0 ))s (A journal aged >300s); B will park inside refund_debit"
  docker run -d --name s08f-senderB --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py send REV$L-B >/dev/null
  sleep_until $((T0+350))
  dump $D $LOG/rev$L-dump-E2.txt
  if [ "$(pending_rows $LOG/rev$L-dump-E2.txt)" = "1" ] && [ "$(committed_rows $LOG/rev$L-dump-E2.txt)" = "0" ] && day_count_is $LOG/rev$L-dump-E2.txt 1; then
    cell "rev$L.e2.b-parked-in-refund" PASS "B passed the commit-fact pre-check and is parked inside refund_debit: A journal untouched, no commit fact, day_count=1"
  else
    cell "rev$L.e2.b-parked-in-refund" FAIL "unexpected E2 state (see rev$L-dump-E2.txt)"
  fi
  sleep_until $((T0+390))
  touch $E/pause-once.token
  log $L "after-queue one-shot token re-armed at T0+$(( $(date +%s) - T0 ))s; A resumes ~T0+404 and will park after queueing"
  sleep_until $((T0+425))
  dump $D $LOG/rev$L-dump-E3.txt
  if [ "$(pending_rows $LOG/rev$L-dump-E3.txt)" = "1" ] && [ "$(committed_rows $LOG/rev$L-dump-E3.txt)" = "1" ] && day_count_is $LOG/rev$L-dump-E3.txt 1; then
    cell "rev$L.e3.journal-and-fact-coexist" PASS "A queued while B parked in refund: journal AND commit fact both present, day_count=1 — the reverse-race window is staged"
  else
    cell "rev$L.e3.journal-and-fact-coexist" FAIL "window not staged (pending=$(pending_rows $LOG/rev$L-dump-E3.txt) committed=$(committed_rows $LOG/rev$L-dump-E3.txt); see rev$L-dump-E3.txt)"
  fi
  wait_exit s08f-senderB 150 || log $L "WARN B still running"
  local BRES; BRES=$(docker logs s08f-senderB 2>&1 | tail -1); log $L "B result: $BRES"
  sleep_until $((T0+470))
  dump $D $LOG/rev$L-dump-E4.txt
  docker logs -t s08d-hooks > $LOG/rev$L-serverlog-E4.txt 2>&1
  if [ "$MODE" = "control" ]; then
    if day_count_is $LOG/rev$L-dump-E4.txt 1 && [ "$(pending_rows $LOG/rev$L-dump-E4.txt)" = "0" ] && [ "$(committed_rows $LOG/rev$L-dump-E4.txt)" = "1" ]; then
      cell "rev$L.e4.refund-after-commit" PASS "CONTROL (pre-fix): B's refund batch committed after A queued — A journal cleared by refund, counters restored (day_count=1 = B only after B's own debit), A commit fact still awaiting A's confirm"
    else
      cell "rev$L.e4.refund-after-commit" FAIL "control did not take the refund path (see rev$L-dump-E4.txt)"
    fi
  else
    if day_count_is $LOG/rev$L-dump-E4.txt 2 && [ "$(pending_rows $LOG/rev$L-dump-E4.txt)" = "0" ] && [ "$(committed_rows $LOG/rev$L-dump-E4.txt)" = "0" ]; then
      cell "rev$L.e4.refund-blocked-confirm" PASS "FIXED: B's refund batch failed the commit-fact assertion; B re-read the fact and settled A via the confirm path — counters NOT restored (day_count=2 = A + B), A journal+fact cleared by confirm"
    else
      cell "rev$L.e4.refund-blocked-confirm" FAIL "fixed build did not convert the refund to a confirmation (see rev$L-dump-E4.txt)"
    fi
    if grep -q "refund batch assertion failure" $LOG/rev$L-serverlog-E4.txt && grep -q "settling as confirmation" $LOG/rev$L-serverlog-E4.txt; then
      cell "rev$L.e4b.assertion-log-evidence" PASS "server log shows the refund batch assertion failure, the commit-fact re-read and the conversion to the confirm path"
    else
      cell "rev$L.e4b.assertion-log-evidence" FAIL "assertion/confirm markers missing from server log (see rev$L-serverlog-E4.txt)"
    fi
  fi
  wait_exit s08f-senderA 180 || log $L "WARN A still running"
  local ARES; ARES=$(docker logs s08f-senderA 2>&1 | tail -1); log $L "A result: $ARES"
  sleep_until $((T0+530))
  local SUBJ; SUBJ=$(crash subjects)
  dump $D $LOG/rev$L-dump-E5.txt
  if [ "$MODE" = "control" ]; then
    if echo "$ARES" | grep -q '"ok": true' && echo "$SUBJ" | grep -q "REV$L-A" && echo "$SUBJ" | grep -q "REV$L-B" && day_count_is $LOG/rev$L-dump-E5.txt 1 && [ "$(pending_rows $LOG/rev$L-dump-E5.txt)" = "0" ] && [ "$(committed_rows $LOG/rev$L-dump-E5.txt)" = "0" ]; then
      cell "rev$L.e5.race-reproduced" PASS "CONTROL final: A accepted (250) and DELIVERED although its debit was refunded — day_count=1 (only B charged); the reverse race Dot described is reproduced on pre-fix code"
    else
      cell "rev$L.e5.race-reproduced" FAIL "control final state unexpected (A: $ARES; subjects: $SUBJ; see rev$L-dump-E5.txt)"
    fi
  else
    if echo "$ARES" | grep -q '"ok": true' && echo "$SUBJ" | grep -q "REV$L-A" && echo "$SUBJ" | grep -q "REV$L-B" && day_count_is $LOG/rev$L-dump-E5.txt 2 && [ "$(pending_rows $LOG/rev$L-dump-E5.txt)" = "0" ] && [ "$(committed_rows $LOG/rev$L-dump-E5.txt)" = "0" ]; then
      cell "rev$L.e5.settled-as-committed" PASS "FIXED final: A and B both accepted and delivered, day_count=2 (both charged exactly once), no journal or commit-fact rows left"
    else
      cell "rev$L.e5.settled-as-committed" FAIL "fixed final state unexpected (A: $ARES; subjects: $SUBJ; see rev$L-dump-E5.txt)"
    fi
  fi
  docker logs -t s08d-hooks > $LOG/rev$L-serverlog-final.txt 2>&1
  docker rm -f s08d-hooks s08f-senderA s08f-senderB >/dev/null 2>&1
  log $L "CELL $L DONE"
}

case "${1:-}" in
  control) run_cell rc /root/s08f/stalwart-hooks-bin-ctl  control ;;
  fixed)   run_cell rf /root/s08f/stalwart-hooks-bin      fixed ;;
  *) echo "usage: $0 control|fixed" ;;
esac
