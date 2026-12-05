#!/bin/bash
# SALES-08 R3 hooks case C v6 (deterministic queue failure):
# hooks build pauses AFTER the debit+journal commit; while paused,
# the host makes the store read-only, so the queue write physically
# cannot succeed (SQLITE_READONLY). The refund attempt in the same
# submission also fails, so the journal must persist; after write
# access is restored, the next submission reconciles it as a
# refund. Behavioral + state-dump proof, no disk-space guessing.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
RES=$BASE/work/results.jsonl
mkdir -p $LOG
cell() { python3 - "$1" "$2" "$3" >> $RES <<'PY'
import json, sys
print(json.dumps({"cell": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3][:800]}))
PY
}
hooks_ready() {
  for i in $(seq 1 60); do
    docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/probeh.py 2>/dev/null && return 0
    sleep 2
  done
  echo "HOOKS NOT READY"; return 1
}
crash() {
  docker run --rm --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/crash3.py "$@" 2>&1 | tee -a $LOG/crash3-final.log
  return ${PIPESTATUS[0]}
}
hooks_dump() { python3 $BASE/seedh.py dump > $LOG/hooks-dump-$1.txt 2>&1; }

rm -rf $BASE/hooks-data; mkdir -p $BASE/hooks-data
docker rm -f s08c-hooks >/dev/null 2>&1
docker run -d --name s08c-hooks --network $NET \
  -v $BASE/hooks-etc:/etc/stalwart \
  -v $BASE/hooks-data:/var/lib/stalwart \
  -v $BASE/stalwart-hooks-bin:/usr/local/bin/stalwart:ro \
  -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" \
  -e SUZU_QUOTA_TEST_PAUSE_AFTER_DEBIT_MS=30000 \
  rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
hooks_ready || exit 1
crash setup
docker rm -f s08c-sender >/dev/null 2>&1
docker run -d --name s08c-sender --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/crash3.py sendonly BIGFAIL 5 >/dev/null
sleep 7
hooks_dump C6-paused
if grep -q "pending:" $LOG/hooks-dump-C6-paused.txt; then
  cell "m02.queue-failure.debit-journaled-first" PASS "debit+journal committed before the queue attempt (pause window)"
else
  cell "m02.queue-failure.debit-journaled-first" FAIL "no pending row during pause"
fi
chmod a-w $BASE/hooks-data $BASE/hooks-data/* 2>/dev/null
# wait for the sender to finish (pause is 30s)
for i in $(seq 1 30); do
  docker ps --format "{{.Names}}" | grep -q s08c-sender || break
  sleep 2
done
OUT=$(docker logs s08c-sender 2>&1)
echo "sender: $OUT" >> $LOG/orchestrate3.log
if echo "$OUT" | grep -q '"code": 451'; then
  cell "m02.queue-failure.rejected-451" PASS "queue write failed on read-only store; submission rejected 451"
else
  cell "m02.queue-failure.rejected-451" FAIL "unexpected sender outcome: $OUT"
fi
hooks_dump C6-after-failure
if grep -q "pending:" $LOG/hooks-dump-C6-after-failure.txt; then
  cell "m02.queue-failure.journal-persists" PASS "refund could not write either; journal persists for reconcile (no silent loss)"
else
  cell "m02.queue-failure.journal-persists" FAIL "journal vanished despite failed refund"
fi
chmod u+w $BASE/hooks-data $BASE/hooks-data/* 2>/dev/null
OUT=$(crash sendonly AFTER-C 1)
hooks_dump C6-after-reconcile
if grep -q "pending:" $LOG/hooks-dump-C6-after-reconcile.txt; then
  cell "m02.queue-failure.reconcile-refunds" FAIL "journal remains after reconcile"
elif grep -A1 "suzu-send-quota:v1:" $LOG/hooks-dump-C6-after-reconcile.txt | grep -q "'day_count': 1"; then
  cell "m02.queue-failure.reconcile-refunds" PASS "journal settled as refund; day_count=1 (only AFTER-C) -- failed send fully refunded"
else
  cell "m02.queue-failure.reconcile-refunds" FAIL "unexpected state (see dump)"
fi
OUT=$(crash sendonly AFTER-C19 19)
if echo "$OUT" | grep -q '"ok": true'; then
  cell "m02.queue-failure.no-quota-consumed" PASS "remaining burst (19) admitted: ledger holds exactly the two successful sends"
else
  cell "m02.queue-failure.no-quota-consumed" FAIL "outcome: $OUT"
fi
OUT=$(crash sendonly AFTER-C21 1)
if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 452'; then
  cell "m02.queue-failure.burst-exact" PASS "21st recipient rejected per-minute: failed send consumed exactly nothing"
else
  cell "m02.queue-failure.burst-exact" FAIL "unexpected outcome: $OUT"
fi
docker rm -f s08c-sender s08c-hooks >/dev/null 2>&1
echo "CASE C V6 DONE"
