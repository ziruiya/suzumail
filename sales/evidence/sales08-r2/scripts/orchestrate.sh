#!/bin/bash
# SALES-08 R2 live stack orchestrator (host side, UMIDORI).
# Stack: s08b-stalwart (candidate binary, SQLite store, real clock;
#         quota-window seeds are written into the store directly
#         by seed.py while the server is stopped)
#        s08b-app     (sales app + worker, only for the e2e phase)
#        driver runs  (matrix.py / e2e.py inside s08b-driver image)
set -u
BASE=/root/s08b
NET=s08b-net
BIN=$BASE/stalwart-bin
LOG=$BASE/logs
mkdir -p $BASE/stalwart/etc $BASE/stalwart/data $BASE/work/scripts $LOG

log() { echo "[orch $1] $2" | tee -a $LOG/orchestrate.log; }

write_config() {
  cat > $BASE/stalwart/etc/config.json <<'JSON'
{"@type":"Sqlite","path":"/var/lib/stalwart/data.db"}
JSON
}

start_stalwart() {
  docker rm -f s08b-stalwart >/dev/null 2>&1
  docker run -d --name s08b-stalwart --network $NET \
    -v $BASE/stalwart/etc:/etc/stalwart \
    -v $BASE/stalwart/data:/var/lib/stalwart \
    -v $BIN:/usr/local/bin/stalwart:ro \
    -e STALWART_RECOVERY_ADMIN="admin:S08b-Live-Admin-42" \
    rust:slim-trixie /usr/local/bin/stalwart --config /etc/stalwart/config.json \
    >> $LOG/orchestrate.log 2>&1
  for i in $(seq 1 60); do
    if docker run --rm --network $NET -v $BASE/work:/work s08b-driver python /work/scripts/probe.py 2>/dev/null; then
      log start "stalwart ready after ${i}x2s"
      return 0
    fi
    sleep 2
  done
  log start "stalwart FAILED to become ready"
  docker logs s08b-stalwart 2>&1 | tail -30 >> $LOG/orchestrate.log
  return 1
}

stop_stalwart() { docker rm -f s08b-stalwart >/dev/null 2>&1; log stop "stalwart stopped"; }

start_app() {
  docker rm -f s08b-app >/dev/null 2>&1
  docker run -d --name s08b-app --network $NET \
    -v $BASE/work:/work \
    s08b-driver python /work/scripts/app_runner.py --work-dir /work --port 8094 \
    >> $LOG/orchestrate.log 2>&1
  for i in $(seq 1 45); do
    if docker exec s08b-app python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8094/api/v1/sales/session', timeout=3)" 2>/dev/null; then
      log start "app ready"; return 0
    fi
    sleep 2
  done
  log start "app FAILED"; docker logs s08b-app 2>&1 | tail -20 >> $LOG/orchestrate.log
  return 1
}

stop_app() { docker rm -f s08b-app >/dev/null 2>&1; log stop "app stopped"; }

driver() { # name, then command args
  local name=$1; shift
  docker run --rm --network $NET \
    -v $BASE/work:/work \
    s08b-driver python "$@" 2>&1 | tee $LOG/driver-$name.log
  return ${PIPESTATUS[0]}
}

matrix() { driver "$1" /work/scripts/matrix.py "$1"; }

case "${1:-}" in
  write-config) write_config ;;
  start-stalwart) start_stalwart ;;
  stop-stalwart) stop_stalwart ;;
  start-app) start_app ;;
  stop-app) stop_app ;;
  matrix) matrix "$2" ;;
  driver) shift; driver "$@" ;;
  *) echo "usage: $0 write-config|start-stalwart|stop-stalwart|start-app|stop-app|matrix <phase>|driver <name> <cmd...>"; exit 2 ;;
esac
