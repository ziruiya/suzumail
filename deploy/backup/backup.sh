#!/usr/bin/env bash
# SuzuMail backup: config always; data via a brief stop for a consistent
# snapshot (personal-scale server; a few seconds of downtime beats a torn
# RocksDB copy). A trap guarantees the container is restarted.
# Usage: ./backup.sh [backup-dir]   (default /var/backups/suzumail, keep 7)
set -euo pipefail

cd "$(dirname "$0")/.."
BACKUP_DIR="${1:-/var/backups/suzumail}"
KEEP=7
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"

restart() { docker compose up -d >/dev/null 2>&1 || true; }
trap restart EXIT

echo "== stop stalwart for a consistent data snapshot =="
docker compose stop stalwart

tar -czf "$BACKUP_DIR/suzumail-$STAMP.tar.gz" config data
tar -tzf "$BACKUP_DIR/suzumail-$STAMP.tar.gz" >/dev/null  # integrity check

echo "== restart =="
restart
trap - EXIT
docker compose ps

echo "== prune old backups (keep $KEEP) =="
ls -1t "$BACKUP_DIR"/suzumail-*.tar.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f
ls -lh "$BACKUP_DIR"/suzumail-*.tar.gz | head -3
echo "backup done: $BACKUP_DIR/suzumail-$STAMP.tar.gz"
