#!/usr/bin/env bash
# DEPLOY R2 / D-M04 smoke: suzumail/sales:1.0.0-r2
set -u
IMG="suzumail/sales:1.0.0-r2"
EV=/root/deploy-r2-evidence
VOL=$(mktemp -d /tmp/sales-smoke-vol.XXXXXX)
AUTH=$(mktemp -d /tmp/sales-smoke-auth.XXXXXX)
chown 10001:10001 "$VOL" "$AUTH"
echo "VOL=$VOL AUTH=$AUTH"
cleanup() {
  docker rm -f sales-smoke-app sales-smoke-worker >/dev/null 2>&1 || true
}
cleanup

echo "=== [1] APP refuses to start without explicit SALES_COMMERCE_GATE ==="
docker run --rm "$IMG" 2>&1 | tail -2
echo "exit_code_expected_nonzero (SystemExit)"

echo "=== [2] APP starts with gate=test; migrations + key interfaces ==="
docker run -d --name sales-smoke-app \
  -e SALES_COMMERCE_GATE=test \
  -e SALES_TEST_SUBJECT_EMAILS=j02-tester@example.com \
  -e SALES_DB_PATH=/data/sales.db \
  -e SALES_COOKIE_SECURE=0 \
  -v "$VOL":/data \
  -p 127.0.0.1:18099:8080 \
  "$IMG"
for i in $(seq 1 30); do
  curl -sf http://127.0.0.1:18099/healthz && break || sleep 1
done
echo
docker logs sales-smoke-app 2>&1 | head -3
echo "--- SPA index:"; curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18099/
echo "--- availability API:"; curl -s "http://127.0.0.1:18099/api/v1/sales/availability?name=sakura" | head -c 300; echo
echo "--- order attempt without verified subject identity (gate must 503):"
curl -s -X POST http://127.0.0.1:18099/api/v1/sales/orders -H 'Content-Type: application/json' \
  -d '{"name":"sakura","term_code":"month","password":"Str0ng!Passw0rd","password_confirm":"Str0ng!Passw0rd","recovery_identity_id":"nonexistent","idempotency_key":"smoke-1","terms_accepted":true}' | head -c 200; echo
echo "--- migrations applied in image-built DB:"
docker run --rm -v "$VOL":/data --entrypoint python "$IMG" -c "
import sqlite3
c = sqlite3.connect('/data/sales.db')
rows = c.execute('SELECT COUNT(*), MAX(version) FROM schema_migrations').fetchone()
print('schema_migrations count/max:', rows)
import os
print('db owner uid:', os.stat('/data/sales.db').st_uid)
"

echo "=== [3] deletion authority ledger round-trip inside image (as sales user) ==="
docker run --rm -v "$AUTH":/auth --entrypoint python "$IMG" -c "
import os
os.environ['SUZUMAIL_DELETION_AUTHORITY_PATH'] = '/auth/deletion-authority.db'
from sales_api import backup
p = backup.authority_path_from_env()
print('authority path:', p)
backup.initialize_authority(p)
ok = backup.record_authoritative_deletion(
    p, account_id='smoke-acct-1', normalized_address='smoke@nopei.com',
    principal_id='smoke-principal-1', ownership_epoch=1,
    deleted_at='2026-12-06T00:00:00+00:00', actor='dm04-smoke')
print('recorded:', ok)
recs = backup.load_authoritative_deletions(p)
print('loaded:', len(recs), recs[0]['normalized_address'] if recs else None)
print('ledger file uid:', os.stat(p).st_uid)
"

echo "=== [4] WORKER starts from same image and stays alive ==="
docker run -d --name sales-smoke-worker \
  -e SALES_DB_PATH=/data/sales.db \
  -v "$VOL":/data \
  --entrypoint python "$IMG" /app/deploy/worker_main.py
sleep 12
docker ps --filter name=sales-smoke-worker --format 'worker status: {{.Status}}'
docker logs sales-smoke-worker 2>&1 | head -5

echo "=== [5] identity summary ==="
docker image inspect "$IMG" --format 'image id: {{.Id}}'
docker run --rm --entrypoint python "$IMG" -c "
import sales_api.app as a, sales_api
print('sales_api import OK; gate param present:', 'commerce_gate' in a.create_app.__code__.co_varnames)
import fastapi, uvicorn, httpx, argon2
print('fastapi', fastapi.__version__, '| uvicorn', uvicorn.__version__, '| httpx', httpx.__version__)
"
ls -la "$VOL" "$AUTH"
cleanup
echo "SMOKE DONE"
