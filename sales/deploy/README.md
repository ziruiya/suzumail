# Sales production image — build & identity record (DEPLOY R2 / D-M04, R3 / D-M04-R1)

Build (context = repository root, on the build host):

```bash
docker build -f sales/deploy/Dockerfile -t suzumail/sales:1.0.0-r3 sales/
docker image inspect suzumail/sales:1.0.0-r3 --format '{{.Id}}'
```

Identity binding for the current image (`1.0.0-r3`, worker sender
assembly rework) is recorded in `sales/evidence/deploy-r3/INDEX.md`;
the previous build (`1.0.0-r2`) is recorded in
`sales/evidence/deploy-r2/INDEX.md` (image id, base-image digests,
dependency lock hash, smoke results). The DEPLOY runbook (S2)
requires re-recording the image id on the target host before any
traffic step and aborting on mismatch.

Pinned inputs:

- `python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` (python:3.12-slim)
- `node@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623` (node:24, build stage only)
- `sales/deploy/requirements.lock` — pip freeze of the pinned base
- `sales/frontend/package-lock.json` — `npm ci`, no floating ranges

One image, two entry points (identical artifact for APP/WORKER):

- APP: `python /app/deploy/app_main.py` (requires SALES_COMMERCE_GATE)
- WORKER: `python /app/deploy/worker_main.py`

Runtime data lives outside the image: SQLite DB at `SALES_DB_PATH`
(default `/data/sales.db`, persistent volume) and the authoritative
deletion ledger at `SUZUMAIL_DELETION_AUTHORITY_PATH` (deployment
env, see sales_api/backup.py) — the volume must be writable by the
image user `sales` (uid 10001) for both paths.
