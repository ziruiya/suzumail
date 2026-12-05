#!/bin/bash
# SALES-08 R3 hooks case B final + case C v3.
# B: restart -> immediate reconciling submission -> state dump ->
#    mailbox poll (delivery proof). Both reconcile branches are
#    valid evidence; the dump shows which one materialized.
# C: 256M tmpfs, 8MB headroom, 16MB message body (queue blob write
#    must exceed headroom while auth+debit still fit), filler
#    removal + server restart before the behavioral proof.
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

# ---------------- Case B final ----------------
rm -rf $BASE/hooks-data; mkdir -p $BASE/hooks-data
docker rm -f s08c-hooks >/dev/null 2>&1
docker run -d --name s08c-hooks --network $NET \
  -v $BASE/hooks-etc:/etc/stalwart \
  -v $BASE/hooks-data:/var/lib/stalwart \
  -v $BASE/stalwart-hooks-bin:/usr/local/bin/stalwart:ro \
  -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" \
  -e SUZU_QUOTA_TEST_PAUSE_AFTER_QUEUE_MS=20000 \
  rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
hooks_ready || exit 1
crash setup
docker rm -f s08c-sender >/dev/null 2>&1
docker run -d --name s08c-sender --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/crash3.py send CRASH-B >/dev/null
sleep 6
hooks_dump B3-pre-kill
if grep -q "pending:" $LOG/hooks-dump-B3-pre-kill.txt; then
  cell "m02.crash-b.journal-present-before-kill" PASS "pending debit journaled with the queue commit in flight"
else
  cell "m02.crash-b.journal-present-before-kill" FAIL "no pending row pre-kill"
fi
docker kill s08c-hooks >/dev/null
docker start s08c-hooks >/dev/null
hooks_ready || exit 1
crash sendonly AFTER-B 1
hooks_dump B3-post-reconcile
if grep -q "pending:" $LOG/hooks-dump-B3-post-reconcile.txt; then
  cell "m02.crash-b.reconcile-confirms" FAIL "pending row remains after next submission"
elif grep -A1 "suzu-send-quota:v1:" $LOG/hooks-dump-B3-post-reconcile.txt | grep -q "'day_count': 2"; then
  cell "m02.crash-b.reconcile-confirms" PASS "queue row present at reconcile: debit CONFIRMED (day_count=2 = CRASH-B + AFTER-B)"
elif grep -A1 "suzu-send-quota:v1:" $LOG/hooks-dump-B3-post-reconcile.txt | grep -q "'day_count': 1"; then
  cell "m02.crash-b.reconcile-confirms" PASS "message already delivered+dequeued before reconcile: journal settled as refund (day_count=1 = AFTER-B only); delivery proof in the mailbox cell"
else
  cell "m02.crash-b.reconcile-confirms" FAIL "unexpected state after reconcile (see dump)"
fi
FOUND=""
for i in $(seq 1 30); do
  SUBJ=$(crash subjects)
  if echo "$SUBJ" | grep -q "CRASH-B"; then FOUND="after $((i*2))s"; break; fi
  sleep 2
done
if [ -n "$FOUND" ]; then
  cell "m02.crash-b.message-was-queued" PASS "CRASH-B delivered to local mailbox $FOUND post-restart (it had been queued before the kill)"
else
  cell "m02.crash-b.message-was-queued" FAIL "CRASH-B not in local mailbox after 60s poll"
fi
docker rm -f s08c-sender >/dev/null 2>&1

# ---------------- Case C v3 ----------------
docker rm -f s08c-hooks >/dev/null 2>&1
docker run -d --name s08c-hooks --network $NET \
  -v $BASE/hooks-etc:/etc/stalwart \
  --tmpfs /var/lib/stalwart:size=256M \
  -v $BASE/stalwart-hooks-bin:/usr/local/bin/stalwart:ro \
  -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" \
  rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
hooks_ready || exit 1
crash setup
docker stop s08c-hooks >/dev/null; docker start s08c-hooks >/dev/null
hooks_ready || exit 1
FREEKB=$(docker exec s08c-hooks sh -c "df -k /var/lib/stalwart | tail -1 | awk '{print \$4}'")
FILL=$(( (FREEKB - 8192) / 1024 ))
echo "case C v3: free=${FREEKB}KB fill=${FILL}MB headroom=8MB" | tee -a $LOG/orchestrate3.log
docker exec s08c-hooks sh -c "dd if=/dev/zero of=/var/lib/stalwart/filler bs=1M count=$FILL 2>/dev/null; sync"
OUT=$(crash sendbig BIGFAIL 5 16777216)
echo "$OUT" >> $LOG/orchestrate3.log
docker logs s08c-hooks > $LOG/hooks-casec-server.log 2>&1
if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 451'; then
  cell "m02.queue-failure.rejected-451" PASS "queue write failed on full store; submission rejected 451 (no partial charge)"
else
  cell "m02.queue-failure.rejected-451" FAIL "unexpected outcome: $OUT"
fi
docker exec s08c-hooks rm -f /var/lib/stalwart/filler
docker stop s08c-hooks >/dev/null; docker start s08c-hooks >/dev/null
hooks_ready || exit 1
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
echo "HOOKS FINAL DONE"
