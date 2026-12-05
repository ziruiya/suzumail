#!/bin/bash
# q4e reconciliation probe: fresh stack, bound3 seeded stale-hour,
# 6 verbose senders x 10, then ledger dump. Compare per-send OK
# count against day/hour counts in the state row.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
mkdir -p $LOG
cp $BASE/image/stalwart $BASE/stalwart-bin
printf '{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}\n' > $BASE/stalwart/etc/config.json
rm -rf $BASE/stalwart/data $BASE/work/sales.db $BASE/work/sales.db-wal $BASE/work/sales.db-shm $BASE/work/results.jsonl $BASE/account-map.txt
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
    s08c-driver python /work/scripts/matrix3.py "$1" 2>&1 | tee -a $LOG/driver-probe-$1.log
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
driver qsetup3
docker rm -f s08c-stalwart >/dev/null 2>&1
python3 $BASE/seed3.py dump > $LOG/dump-probe-bound3.txt 2>&1
python3 - <<'PY'
import re
rows = []
cur = None
for line in open("/root/s08c/logs/dump-probe-bound3.txt"):
    m = re.search(r"key=b'suzu-send-quota:v1:(\d+)'", line)
    if m:
        cur = m.group(1)
    if "state:" in line and cur:
        rows.append(cur); cur = None
assert len(rows) == 2, f"rows={rows}"
open("/root/s08c/account-map.txt", "w").write(f"cap1 {rows[0]}\nbound3 {rows[1]}\n")
print("bound3 =", rows[1])
PY
B3=$(awk '$1=="bound3" {print $2}' $BASE/account-map.txt)
python3 $BASE/seed3.py set "$B3" --stale-hour --day-count 0 --hour-count 999 --bucket-milli 50000 2>&1 | tee -a $LOG/seed.log
start_stalwart || exit 1
sleep 3
PW="S08c-User-Pass-42!x"
date +%s.%N > $LOG/q4e-probe-start.txt
for k in 0 1 2 3 4 5; do
  docker run -d --name s08c-vsend$k --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/minisendv.py "bound3@s08.local" "$PW" 10 "vx$k" 0.15 >/dev/null
done
for k in 0 1 2 3 4 5; do docker wait s08c-vsend$k >/dev/null; done
date +%s.%N > $LOG/q4e-probe-end.txt
for k in 0 1 2 3 4 5; do docker logs s08c-vsend$k 2>/dev/null; done > $LOG/q4e-probe-sends.txt
docker rm -f s08c-vsend0 s08c-vsend1 s08c-vsend2 s08c-vsend3 s08c-vsend4 s08c-vsend5 >/dev/null 2>&1
docker rm -f s08c-stalwart >/dev/null 2>&1
python3 $BASE/seed3.py dump > $LOG/dump-probe-after.txt 2>&1
docker rm -f s08c-app >/dev/null 2>&1
echo "PROBE DONE"
grep -c " OK " $LOG/q4e-probe-sends.txt || true
grep "state:" $LOG/dump-probe-after.txt
