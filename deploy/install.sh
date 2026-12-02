#!/usr/bin/env bash
# SuzuMail MAIL-host bootstrap (Ubuntu Server 24.04 LTS).
# Idempotent: safe to re-run. Run as root on a fresh instance.
#
# Dual-host topology (P0 determination D2): this script prepares
# the MAIL host only. ClamAV, the watchdog and the backup
# repository live on the scan host (UMIDORI) — see host-scan/ and
# link/. Gates that need a human decision (DNS writes, certificate
# issuance, WireGuard key exchange) are NOT done here — see
# DEPLOY-CHECKLIST.md.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
cd "$(dirname "$0")"

RESTIC_VERSION="0.18.1"
RESTIC_BZ2_SHA256="680838f19d67151adba227e1570cdd8af12c19cf1735783ed1ba928bc41f363d"

echo "== system update =="
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y upgrade

echo "== docker + firewall + link + backup tools =="
apt-get -y install docker.io docker-compose-v2 ufw curl ca-certificates python3 wireguard-tools
systemctl enable --now docker

if ! command -v restic >/dev/null; then
  echo "== restic $RESTIC_VERSION (pinned, checksum-verified) =="
  tmp="$(mktemp -d)"
  curl -sL -o "$tmp/restic.bz2" \
    "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_amd64.bz2"
  echo "$RESTIC_BZ2_SHA256  $tmp/restic.bz2" | sha256sum -c -
  bunzip2 -kf "$tmp/restic.bz2"
  install -m 755 "$tmp/restic" /usr/local/bin/restic
  rm -rf "$tmp"
fi
restic version

echo "== hostname / timezone =="
hostnamectl set-hostname mail.nopei.com || true
timedatectl set-timezone Asia/Tokyo || true

echo "== firewall (ufw): exactly the frozen published set =="
ufw allow 22/tcp    # SSH (key-only, enforced in sshd config separately)
ufw allow 25/tcp    # SMTP inbound
ufw allow 465/tcp   # SMTPS submission
ufw allow 587/tcp   # SMTP submission
ufw allow 993/tcp   # IMAPS
ufw allow 443/tcp   # HTTPS entry (the proxy owns this port)
ufw allow 4190/tcp  # ManageSieve
# NOT opened: 110/995 (POP3 off), 143 (plaintext IMAP off), 8080
# (management is localhost-only), 7357/3310 (those are scan-host
# services that exist only on the private link).
ufw --force enable

echo "== env file =="
[ -f .env ] || cp host-mail/.env.example .env
chmod 600 .env
[ -f .restic-password ] || { umask 077; head -c 32 /dev/urandom | base64 > .restic-password; }
chmod 600 .restic-password

echo "== layout =="
mkdir -p stalwart/etc stalwart/data bulwark/data certs keys \
         state/scanner state/av state/backup caddy/data caddy/config
[ -f storage-scanner.json ] || cp storage-scanner/config.example.json storage-scanner.json
# The mail-host compose is canonical in host-mail/; the tools
# (backup/restore/upgrade) operate on the copy at the deploy root.
[ -f docker-compose.yml ] || cp host-mail/docker-compose.yml docker-compose.yml
# Private-link network placeholder (production: WireGuard host
# routing; the compose `link` network is external by this name).
docker network inspect suzumail-link >/dev/null 2>&1 \
  || docker network create suzumail-link >/dev/null

echo "== build sidecars & local images =="
docker compose build attachlimit storage-scanner
# Bulwark runs the SuzuMail custom overlay image (BRAND-02). It exists
# only as a local build — the compose file references the local tag and
# no registry serves it, so it MUST be built here, before start
# (GPT P3-04: this wiring was missing; a bare `docker compose pull`
# both failed to provide the image and aborted on it).
docker build -t suzumail/bulwark:1.22.1-suzu.2 bulwark-custom-overlay/
# Only the proxy image comes from a registry. The stalwart service
# uses the locally built candidate image (CANDIDATE_IMAGE in .env,
# see candidate/) and bulwark the overlay above — neither is
# pullable, so do NOT `docker compose pull` the whole project.
docker compose pull proxy

echo "== start =="
docker compose up -d
docker compose ps

cat <<'EOF'

Next steps (manual gates — DEPLOY-CHECKLIST.md has the full list):
  1. WireGuard: fill link/wg-mail.conf.tpl with the exchanged keys
     and bring up wg0; verify the scan host answers on 10.8.0.1
     (milter 7357 / clamd 3310 / ssh).
  2. Bootstrap the admin account (STALWART_RECOVERY_ADMIN is set in
     .env for the first boot), then remove it from .env.
  3. Apply the frozen settings:  python3 config/apply-settings.py --apply
     (dry-run first; it prints every change it will make). The AV
     milter object points at the link address (10.8.0.1:7357).
  4. Create the domain, accounts, DKIM key; put a real certificate
     on the HTTPS listener and the CA into certs/ca.pem for Bulwark.
  5. DNS records: python3 dns/cloudflare_mail_dns.py (dry-run first;
     writing to the nopei.com zone requires the owner's explicit
     go — the zone stays untouched until then).
  6. PTR (reverse DNS) is set at the host provider.
  7. Install the backup cron (backup/README.md), then run one
     backup drill and one restore drill before accepting
     production mail. The watchdog lives on the scan host.
EOF
