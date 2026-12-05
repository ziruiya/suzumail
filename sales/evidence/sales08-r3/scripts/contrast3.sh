#!/bin/bash
# SALES-08 R3 contrast pre-pass: run setup + qsetup2 + q1 against
# the R2 binary (suzumail/stalwart:1.2.0-sales08r2). Expected: the
# restricted credential resolves L1 from its own token, so the
# 21-recipient send is rejected 552 -- the exact divergence R2's
# verdict M-01 described. Afterwards the stack state is wiped and
# results archived as results-contrast-r2.jsonl.
set -u
BASE=/root/s08c
NET=s08c-net
LOG=$BASE/logs
mkdir -p $LOG
docker network create $NET >/dev/null 2>&1
cp $BASE/stalwart-bin-r2 $BASE/stalwart-bin
printf '{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}\n' > $BASE/stalwart/etc/config.json
rm -rf $BASE/stalwart/data $BASE/work/sales.db $BASE/work/sales.db-wal $BASE/work/sales.db-shm $BASE/work/results.jsonl
mkdir -p $BASE/stalwart/data

docker rm -f s08c-stalwart s08c-app >/dev/null 2>&1
docker run -d --name s08c-stalwart --network $NET \
  -v $BASE/stalwart/etc:/etc/stalwart \
  -v $BASE/stalwart/data:/var/lib/stalwart \
  -v $BASE/stalwart-bin:/usr/local/bin/stalwart:ro \
  -e STALWART_RECOVERY_ADMIN="admin:S08c-Live-Admin-42" \
  rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json >/dev/null
for i in $(seq 1 60); do
  docker run --rm --network $NET -v $BASE/work:/work s08c-driver python /work/scripts/probe.py 2>/dev/null && break
  sleep 2
done
docker run -d --name s08c-app --network $NET -v $BASE/work:/work \
  s08c-driver python /work/scripts/app_runner.py --work-dir /work --port 8094 >/dev/null
for i in $(seq 1 45); do
  docker exec s08c-app python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8094/api/v1/sales/session', timeout=3)" 2>/dev/null && break
  sleep 2
done
for ph in setup qsetup2 p587 q1; do
  docker run --rm --network $NET -v $BASE/work:/work \
    s08c-driver python /work/scripts/matrix3.py $ph 2>&1 | tee -a $LOG/driver-contrast-$ph.log
done
cp $BASE/work/results.jsonl $BASE/work/results-contrast-r2.jsonl
docker rm -f s08c-stalwart s08c-app >/dev/null 2>&1
rm -rf $BASE/stalwart/data $BASE/work/sales.db $BASE/work/sales.db-wal $BASE/work/sales.db-shm $BASE/work/results.jsonl
mkdir -p $BASE/stalwart/data
echo "CONTRAST DONE"
