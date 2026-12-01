#!/usr/bin/env bash
# SuzuMail restore — materialize a backup snapshot into a scratch
# instance (or, with --into-production, back into the live deploy root;
# that path is an incident procedure, see RUNBOOK.md).
#
# Scratch form (default): extracts data/config/keys into TARGET_DIR,
# writes a scratch compose file with offset ports, and starts ONLY the
# stalwart service so the restored data can be verified (login, counts,
# sampled content, settings readback) without touching the live stack.
#
# Usage:
#   ./restore.sh SNAPSHOT_DIR TARGET_DIR
# Environment:
#   SCRATCH_HTTP_PORT   (default 29080)  management/JMAP http
#   SCRATCH_HTTPS_PORT  (default 28443)
#   SCRATCH_IMAPS_PORT  (default 28993)
#   STALWART_IMAGE      (default: production digest pin)
#   STALWART_RECOVERY_ADMIN  passed through if set (bootstrap/emergency)
set -euo pipefail

SNAP="${1:?usage: restore.sh SNAPSHOT_DIR TARGET_DIR}"
TARGET="${2:?usage: restore.sh SNAPSHOT_DIR TARGET_DIR}"
IMAGE="${STALWART_IMAGE:-stalwartlabs/stalwart@sha256:79ea09d25baad7e074d8df53db474571c5dc62621298e35e09e9cfd764333ed8}"

[ -d "$SNAP" ] || { echo "snapshot dir not found: $SNAP" >&2; exit 1; }
( cd "$SNAP" && sha256sum -c SHA256SUMS ) \
  || { echo "snapshot checksum verification FAILED — refusing to restore" >&2; exit 1; }
echo "[restore] snapshot checksums OK"

mkdir -p "$TARGET"
tar -xf "$SNAP/data.tar"   -C "$TARGET"
tar -xf "$SNAP/config.tar" -C "$TARGET"
if [ -f "$SNAP/keys.tar" ]; then tar -xf "$SNAP/keys.tar" -C "$TARGET"; fi

cat > "$TARGET/docker-compose.scratch.yml" <<EOF
name: suzumail-scratch
services:
  stalwart:
    image: $IMAGE
    container_name: suzumail-scratch-stalwart
    restart: "no"
    environment:
      STALWART_RECOVERY_ADMIN: "${STALWART_RECOVERY_ADMIN:-}"
    ports:
      - "127.0.0.1:${SCRATCH_HTTP_PORT:-29080}:8080"
      - "127.0.0.1:${SCRATCH_HTTPS_PORT:-28443}:443"
      - "127.0.0.1:${SCRATCH_IMAPS_PORT:-28993}:993"
    volumes:
      - ./stalwart/etc:/etc/stalwart
      - ./stalwart/data:/var/lib/stalwart
    networks:
      - scratch
# Explicit subnet: on hosts running many Compose projects, Docker's
# predefined address pools can be exhausted ("all predefined address
# pools have been fully subnetted" — hit in the P2 restore drill);
# a scratch restore must not depend on pool allocation.
networks:
  scratch:
    ipam:
      config:
        - subnet: "${SCRATCH_SUBNET:-10.253.0.0/24}"
EOF

cd "$TARGET"
docker compose -f docker-compose.scratch.yml up -d
echo "[restore] scratch instance starting; waiting for JMAP port"
for i in $(seq 1 36); do
  if curl -sk -o /dev/null "http://127.0.0.1:${SCRATCH_HTTP_PORT:-29080}/jmap/session" \
     || curl -sk -o /dev/null "https://127.0.0.1:${SCRATCH_HTTPS_PORT:-28443}/jmap/session"; then
    echo "[restore] scratch instance is answering"
    break
  fi
  sleep 5
done
docker compose -f docker-compose.scratch.yml ps
cat <<EOF
[restore] scratch instance up from snapshot $SNAP
  http  127.0.0.1:${SCRATCH_HTTP_PORT:-29080}   https 127.0.0.1:${SCRATCH_HTTPS_PORT:-28443}   imaps 127.0.0.1:${SCRATCH_IMAPS_PORT:-28993}
Verify per RUNBOOK.md (login / counts / sampled content / settings /
keys), then tear down with:
  docker compose -f "$TARGET/docker-compose.scratch.yml" down
EOF
