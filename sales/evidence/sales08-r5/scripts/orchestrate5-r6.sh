#!/bin/bash
# SALES-08 R5 targeted evidence cell: the 300-second in-flight
# boundary left open by SALES-08 R4 (Dot M-02 residual question).
#
# Scenario (identical for both runs):
#   - Submission A (crash1@s08.local, 1 external + 1 local rcpt) is
#     held in the debit -> queue window by the test-hooks pause
#     (330 s > the 300 s in-flight grace).
#   - At T0+315 s, submission B (same account) runs its pre-debit
#     reconcile_pending: A's journal entry is now older than the
#     grace window and has no commit fact, so reconcile refunds it
#     while A is still executing.
#   - A then resumes and attempts to queue.
# Runs:
#   control  R4 hooks binary (3387033f..., unmodified R4 code):
#            expect A ACCEPTED (250) and DELIVERED despite the
#            refund -> the gap Dot asked about, reproduced.
#   fixed    R5 hooks binary (journal-hash assertion in the queue
#            batch; one-shot pause token so only A pauses):
#            expect A REJECTED (451), NOT delivered, day_count
#            unchanged; a fresh retry is then charged exactly once
#            and delivered.
set -u
BASE=/root/s08f5
NET=s08d-net
LOG=$BASE/logs
RES=$BASE/work/results5.jsonl
PAUSE_MS=330000
mkdir -p $LOG $BASE/work/scripts
log() { echo "[orch5 $1] $2" | tee -a $LOG/orchestrate5-r6.log; }
cell() { python3 - "$1" "$2" "$3" >> $RES <<'PY'
import json, sys
print(json.dumps({"cell": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3][:900]}))
PY
}

crash() {
  docker run --rm --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py "$@" 2>&1 | tee -a $LOG/crash5-r6.log
  return ${PIPESTATUS[0]}
}
dump() { # datadir outfile
  SEED_DB=$1/data.db python3 $BASE/work/scripts/seed4.py dump > $2 2>&1
  cat $2 >> $LOG/orchestrate5-r6.log
}
day_count_is() { grep -A2 "suzu-send-quota:v1:" "$1" | grep -q "'day_count': $2"; }
pending_rows() { grep -c "^  pending:" "$1"; }
has_key() { grep -q "pending:$2" "$1"; }  # dumpfile queue_id

ready() {
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08d-driver python /work/scripts/probeh.py 2>/dev/null; then
      log $1 "hooks ready after ${i}x2s"; return 0
    fi
    sleep 2
  done
  log $1 "FAILED to become ready"; docker logs s08d-hooks 2>&1 | tail -20 >> $LOG/orchestrate5-r6.log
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

run_cell() { # label bin once
  local L=$1 BIN=$2 ONCE=$3
  local D=$BASE/$L-data E=$BASE/$L-etc
  rm -rf $D $E; mkdir -p $D $E
  printf '{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}' > $E/config.json
  local EXTRA=()
  if [ "$ONCE" = "1" ]; then
    touch $E/pause-once.token
    EXTRA=(-e SUZU_QUOTA_TEST_PAUSE_ONCE_FILE=/etc/stalwart/pause-once.token)
  fi
  docker network create $NET >/dev/null 2>&1
  docker rm -f s08d-hooks s08e-senderA s08e-senderB >/dev/null 2>&1
  docker run -d --name s08d-hooks --network $NET \
    -v $E:/etc/stalwart -v $D:/var/lib/stalwart \
    -v $BIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08d-Hooks-Admin-42" \
    -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=$PAUSE_MS "${EXTRA[@]}" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate5-r6.log 2>&1
  ready $L || return 1
  crash setup >/dev/null
  local T0; T0=$(date +%s); log $L "T0=$T0 A starts (pause ${PAUSE_MS}ms)"
  docker run -d --name s08e-senderA --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py send GAP$L-A >/dev/null
  sleep 8
  dump $D $LOG/gap$L-dump-E1.txt
  local AQID; AQID=$(grep -o "pending:[0-9]*:[0-9]*" $LOG/gap$L-dump-E1.txt | head -1 | awk -F: '{print $3}')
  if [ "$(pending_rows $LOG/gap$L-dump-E1.txt)" = "1" ] && day_count_is $LOG/gap$L-dump-E1.txt 1; then
    cell "gap$L.e1.a-inflight-journaled" PASS "A debited and journaled (queue_id=$AQID), no commit fact, day_count=1; A held in debit->queue window"
  else
    cell "gap$L.e1.a-inflight-journaled" FAIL "unexpected E1 state (see gap$L-dump-E1.txt)"
  fi
  sleep_until $((T0+315))
  log $L "B starts at T0+$(( $(date +%s) - T0 ))s"
  docker run -d --name s08e-senderB --network $NET -v $BASE/work:/work \
    s08d-driver python /work/scripts/crash5.py send GAP$L-B >/dev/null
  if [ "$ONCE" = "1" ]; then
    wait_exit s08e-senderB 90 || log $L "WARN B still running after 90s"
    log $L "B result: $(docker logs s08e-senderB 2>&1 | tail -1)"
  else
    sleep 12
  fi
  dump $D $LOG/gap$L-dump-E2.txt
  local PROWS; PROWS=$(pending_rows $LOG/gap$L-dump-E2.txt)
  if ! has_key $LOG/gap$L-dump-E2.txt $AQID && day_count_is $LOG/gap$L-dump-E2.txt 1; then
    cell "gap$L.e2.refunded-while-inflight" PASS "B's reconcile refunded A's journal (A's pending key gone) while A still in flight; day_count=1 (B only); pending rows=$PROWS"
  else
    cell "gap$L.e2.refunded-while-inflight" FAIL "A journal not refunded or day_count drifted (see gap$L-dump-E2.txt)"
  fi
  # A's server-side pause ends at ~T0+334; only then read A's result
  # (wall-clock gated, not client-exit gated: the client waits 900 s).
  sleep_until $((T0+348))
  wait_exit s08e-senderA 120 || log $L "WARN A still running"
  local ARES; ARES=$(docker logs s08e-senderA 2>&1 | tail -1); log $L "A result: $ARES"
  local SUBJ; SUBJ=$(crash subjects)
  if [ "$ONCE" = "0" ]; then
    # ---- control (R4): the gap must reproduce ----
    if echo "$ARES" | grep -q '"ok": true' && echo "$SUBJ" | grep -q "GAP$L-A"; then
      cell "gap$L.e3.gap-reproduced" PASS "R4 code: A accepted (250) AND delivered to the local mailbox AFTER its debit was refunded -> refunded-and-sent, exactly Dot's 300s case"
    else
      cell "gap$L.e3.gap-reproduced" FAIL "control did not reproduce the gap (A result: $ARES; subjects: $SUBJ)"
    fi
    sleep_until $((T0+665))
    wait_exit s08e-senderB 120 || log $L "WARN B still running"
    local BRES; BRES=$(docker logs s08e-senderB 2>&1 | tail -1); log $L "B result: $BRES"
    SUBJ=$(crash subjects)
    dump $D $LOG/gap$L-dump-E4.txt
    if echo "$BRES" | grep -q '"ok": true' && echo "$SUBJ" | grep -q "GAP$L-B" && day_count_is $LOG/gap$L-dump-E4.txt 1 && [ "$(pending_rows $LOG/gap$L-dump-E4.txt)" = "0" ]; then
      cell "gap$L.e4.two-sent-one-charged" PASS "control final: A and B both accepted and delivered, day_count=1 (only B charged), no journal rows left"
    else
      cell "gap$L.e4.two-sent-one-charged" FAIL "unexpected control final state (see gap$L-dump-E4.txt)"
    fi
  else
    # ---- fixed (R5): the late queue must be refused ----
    if echo "$ARES" | grep -q '"code": 451' && ! echo "$SUBJ" | grep -q "GAP$L-A"; then
      cell "gap$L.e3.late-queue-refused" PASS "R5 code: A's late queue batch failed the journal assertion -> SMTP 451, message NOT delivered, refund stands"
    else
      cell "gap$L.e3.late-queue-refused" FAIL "fixed binary did not refuse A's late queue (A result: $ARES; subjects: $SUBJ)"
    fi
    dump $D $LOG/gap$L-dump-E3.txt
    if day_count_is $LOG/gap$L-dump-E3.txt 1 && [ "$(pending_rows $LOG/gap$L-dump-E3.txt)" = "0" ] && ! grep -q "committed:" $LOG/gap$L-dump-E3.txt; then
      cell "gap$L.e3b.state-clean-after-refusal" PASS "after refusal: day_count=1 (B only), no pending journal, no commit fact"
    else
      cell "gap$L.e3b.state-clean-after-refusal" FAIL "unexpected state after refusal (see gap$L-dump-E3.txt)"
    fi
    local RRES; RRES=$(crash send GAP$L-A-RETRY | tail -1); log $L "retry result: $RRES"
    SUBJ=$(crash subjects)
    dump $D $LOG/gap$L-dump-E4.txt
    if echo "$RRES" | grep -q '"ok": true' && echo "$SUBJ" | grep -q "GAP$L-A-RETRY" && day_count_is $LOG/gap$L-dump-E4.txt 2 && [ "$(pending_rows $LOG/gap$L-dump-E4.txt)" = "0" ]; then
      cell "gap$L.e4.retry-charged-once" PASS "fresh retry of A accepted, delivered, charged exactly once: day_count=2 (B + retry), no journal rows left"
    else
      cell "gap$L.e4.retry-charged-once" FAIL "retry did not converge (result: $RRES; see gap$L-dump-E4.txt)"
    fi
  fi
  docker rm -f s08d-hooks s08e-senderA s08e-senderB >/dev/null 2>&1
  log $L "CELL $L DONE"
}

case "${1:-}" in
  control) run_cell C /root/s08d/stalwart-hooks-bin 0 ;;
  fixed)   run_cell F /root/s08f/stalwart-hooks-bin 1 ;;
  *) echo "usage: $0 control|fixed" ;;
esac
