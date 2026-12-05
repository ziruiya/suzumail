#!/bin/bash
# SALES-08 R3 concurrency + p6c rerun: distributed senders (one
# container per source IP) for q4d/q4e; p6c via matrix3.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
RES=$BASE/work/results-conc.jsonl
mkdir -p $LOG
cell() { python3 - "$1" "$2" "$3" >> $RES <<'PY'
import json, sys
print(json.dumps({"cell": sys.argv[1], "status": sys.argv[2], "detail": sys.argv[3][:800]}))
PY
}
cp $BASE/image/stalwart $BASE/stalwart-bin
printf '{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}\n' > $BASE/stalwart/etc/config.json
rm -rf $BASE/stalwart/data $BASE/work/sales.db $BASE/work/sales.db-wal $BASE/work/sales.db-shm $BASE/work/results.jsonl $BASE/account-map.txt $RES
mkdir -p $BASE/stalwart/data
docker network create $NET >/dev/null 2>&1
start_stalwart() {
  docker rm -f s08c-stalwart >/dev/null 2>&1
  docker run -d --name s08c-stalwart --network $NET \
    -v $BASE/stalwart/etc:/etc/stalwart \
    -v $BASE/stalwart/data:/var/lib/stalwart \
    -v $BASE/stalwart-bin:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08c-Live-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
  for i in $(seq 1 60); do
    docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/probe.py 2>/dev/null && return 0
    sleep 2
  done
  echo "STALWART FAILED"; return 1
}
driver() {
  docker run --rm --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/matrix3.py "$1" 2>&1 | tee -a $LOG/driver-conc-$1.log
  cat $BASE/work/results.jsonl >> $RES 2>/dev/null
  : > $BASE/work/results.jsonl
}
start_stalwart || exit 1
docker rm -f s08c-app >/dev/null 2>&1
docker run -d --name s08c-app --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/app_runner.py --work-dir /work --port 8094 >/dev/null
for i in $(seq 1 45); do
  docker exec s08c-app python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8094/api/v1/sales/session', timeout=3)" 2>/dev/null && break
  sleep 2
done
driver setup
driver qprov
driver qsetup3
driver p6c
# map bound3 row (rows: cap1 from setup + bound3)
docker rm -f s08c-stalwart >/dev/null 2>&1
python3 $BASE/seed3.py dump > $LOG/dump-conc-bound3.txt 2>&1
python3 - <<'PY'
import re
rows = []
cur = None
for line in open("/root/s08c/logs/dump-conc-bound3.txt"):
    m = re.search(r"key=b'suzu-send-quota:v1:(\d+)'", line)
    if m:
        cur = m.group(1)
    if "state:" in line and cur:
        rows.append(cur); cur = None
assert len(rows) == 2, f"expected cap1+bound3 rows, got {rows}"
open("/root/s08c/account-map.txt", "w").write(f"cap1 {rows[0]}\nbound3 {rows[1]}\n")
print("rows:", rows)
PY
B3=$(awk '$1=="bound3" {print $2}' $BASE/account-map.txt)
python3 $BASE/seed3.py set "$B3" --stale-hour --day-count 0 --hour-count 999 --bucket-milli 50000 2>&1 | tee -a $LOG/seed.log
start_stalwart || exit 1
sleep 3
# ---- q4e: 6 source containers x 10 sends, all at once ----
PW="S08c-User-Pass-42!x"
for k in 0 1 2 3 4 5; do
  docker run -d --name s08c-send$k --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/minisend.py "bound3@s08.local" "$PW" 10 "cx$k" 0.15 >/dev/null
done
for k in 0 1 2 3 4 5; do docker wait s08c-send$k >/dev/null; done
AGG=$(for k in 0 1 2 3 4 5; do docker logs s08c-send$k 2>/dev/null | tail -1; done | python3 -c "
import json, sys
t = {'ok': 0, 'quota': 0, 'transport': 0}
for line in sys.stdin:
    try:
        d = json.loads(line)
        for k in t: t[k] += d.get(k, 0)
    except Exception: t['transport'] += 10
print(json.dumps(t))
")
echo "q4e aggregate: $AGG" | tee -a $LOG/orchestrate3.log
OKN=$(echo "$AGG" | python3 -c "import json,sys; print(json.load(sys.stdin)['ok'])")
QN=$(echo "$AGG" | python3 -c "import json,sys; print(json.load(sys.stdin)['quota'])")
TN=$(echo "$AGG" | python3 -c "import json,sys; print(json.load(sys.stdin)['transport'])")
if [ "$OKN" = "50" ] && [ "$QN" = "10" ] && [ "$TN" = "0" ]; then
  cell "m04.cross-window.exact-burst-admitted" PASS "6 sources x 10 sends vs stale-hour seed (hour_count=999): exactly 50 admitted, 10 quota-rejected, 0 transport errors -- stale count did not leak, CAS did not over-admit"
else
  cell "m04.cross-window.exact-burst-admitted" FAIL "aggregate=$AGG"
fi
docker rm -f s08c-send0 s08c-send1 s08c-send2 s08c-send3 s08c-send4 s08c-send5 >/dev/null 2>&1
docker rm -f s08c-stalwart >/dev/null 2>&1
python3 $BASE/seed3.py dump > $LOG/dump-conc-after-q4e.txt 2>&1
start_stalwart || exit 1
sleep 3
# ---- q4d: 2 source containers, one per account, 21 sends each ----
docker run -d --name s08c-isoa --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/minisend.py "isoa@s08.local" "$PW" 21 "ia" 0.15 >/dev/null
docker run -d --name s08c-isob --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/minisend.py "isob@s08.local" "$PW" 21 "ib" 0.15 >/dev/null
docker wait s08c-isoa >/dev/null; docker wait s08c-isob >/dev/null
A=$(docker logs s08c-isoa 2>/dev/null | tail -1)
B=$(docker logs s08c-isob 2>/dev/null | tail -1)
echo "q4d: A=$A B=$B" | tee -a $LOG/orchestrate3.log
AOK=$(echo "$A" | python3 -c "import json,sys; print(json.load(sys.stdin)['ok'])" 2>/dev/null || echo -1)
BOK=$(echo "$B" | python3 -c "import json,sys; print(json.load(sys.stdin)['ok'])" 2>/dev/null || echo -1)
if [ "$AOK" = "20" ]; then
  cell "m04.isolation.account-a-own-cap" PASS "isoa admitted exactly its own L1 burst (20 of 21) while isob drained concurrently"
else
  cell "m04.isolation.account-a-own-cap" FAIL "tally=$A"
fi
if [ "$BOK" = "20" ]; then
  cell "m04.isolation.account-b-own-cap" PASS "isob admitted exactly its own L1 burst (20 of 21) while isoa drained concurrently"
else
  cell "m04.isolation.account-b-own-cap" FAIL "tally=$B"
fi
docker rm -f s08c-isoa s08c-isob s08c-stalwart s08c-app >/dev/null 2>&1
echo "CONCURRENCY DONE"
