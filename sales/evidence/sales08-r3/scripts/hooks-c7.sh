#!/bin/bash
# SALES-08 R3 hooks case C v7 (hard device limit): the store lives
# on a 128MB loop ext4. A clean restart checkpoints/truncates the
# WAL (slack minimized); the host then fills the SAME device to
# ~1MB headroom; a 39MB incompressible message's queue write must
# fail. Refund may land immediately or via the journal -- both are
# valid; the state dumps + post-removal behavior decide.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
RES=$BASE/work/results.jsonl
DATA2=$BASE/hooks-data2
export HOOKS_DB=$DATA2/data.db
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
start_hooks() {
  docker rm -f s08c-hooks >/dev/null 2>&1
  docker run -d --name s08c-hooks --network $NET \
    -v $BASE/hooks-etc:/etc/stalwart \
    -v $DATA2:/var/lib/stalwart \
    -v $BASE/stalwart-hooks-bin:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08c-Hooks-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
  hooks_ready
}
start_hooks || exit 1
crash setup
docker stop s08c-hooks >/dev/null
start_hooks || exit 1
FREEKB=$(df -k $DATA2 | tail -1 | awk '{print $4}')
FILL=$(( (FREEKB - 1024) / 1024 ))
echo "case C v7: free=${FREEKB}KB fill=${FILL}MB headroom=1MB" | tee -a $LOG/orchestrate3.log
dd if=/dev/zero of=$DATA2/filler bs=1M count=$FILL 2>/dev/null; sync
OUT=$(crash sendbig BIGFAIL 5 39000000)
echo "$OUT" >> $LOG/orchestrate3.log
docker logs s08c-hooks > $LOG/hooks-casec-server.log 2>&1 || true
if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 451'; then
  cell "m02.queue-failure.rejected-451" PASS "queue write failed on full device; submission rejected 451"
else
  cell "m02.queue-failure.rejected-451" FAIL "unexpected outcome: $OUT"
fi
hooks_dump C7-after-failure
rm -f $DATA2/filler; sync
OUT=$(crash sendonly AFTER-C 20)
if echo "$OUT" | grep -q '"ok": true'; then
  cell "m02.queue-failure.no-quota-consumed" PASS "full L1 burst (20) available after the failed submission (refund landed, in-process or via reconcile)"
else
  cell "m02.queue-failure.no-quota-consumed" FAIL "burst not fully available: $OUT"
fi
hooks_dump C7-after-burst
OUT=$(crash sendonly AFTER-C2 1)
if echo "$OUT" | grep -q '"ok": false' && echo "$OUT" | grep -q '"code": 452'; then
  cell "m02.queue-failure.burst-exact" PASS "21st recipient rejected per-minute: failed send consumed exactly nothing"
else
  cell "m02.queue-failure.burst-exact" FAIL "unexpected outcome: $OUT"
fi
docker rm -f s08c-hooks >/dev/null 2>&1
echo "CASE C V7 DONE"
