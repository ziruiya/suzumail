#!/usr/bin/env bash
# SuzuMail server bootstrap (Ubuntu Server 24.04 LTS).
# Idempotent: safe to re-run. Run as root on a fresh instance.
# This script prepares the host and starts the stack; the gates that
# need a human decision (DNS writes, certificate issuance) are NOT done
# here — see DEPLOY-CHECKLIST.md.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
cd "$(dirname "$0")"

echo "== system update =="
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y upgrade

echo "== docker + firewall tools =="
apt-get -y install docker.io docker-compose-v2 ufw curl ca-certificates python3
systemctl enable --now docker

echo "== hostname / timezone =="
hostnamectl set-hostname mail.nopei.com || true
timedatectl set-timezone Asia/Tokyo || true

echo "== firewall (ufw): exactly the frozen published set =="
ufw allow 22/tcp    # SSH (key-only, enforced in sshd config separately)
ufw allow 25/tcp    # SMTP inbound
ufw allow 465/tcp   # SMTPS submission
ufw allow 587/tcp   # SMTP submission
ufw allow 993/tcp   # IMAPS
ufw allow 443/tcp   # JMAP / DAV / HTTPS
ufw allow 4190/tcp  # ManageSieve
# NOT opened: 110/995 (POP3 off), 143 (plaintext IMAP off), 8080
# (management is localhost-only in docker-compose.yml).
ufw --force enable

echo "== env file =="
[ -f .env ] || cp .env.example .env
chmod 600 .env

echo "== layout =="
mkdir -p stalwart/etc stalwart/data bulwark/data certs keys state/scanner state/av clamav snapshots
[ -f storage-scanner.json ] || cp storage-scanner/config.example.json storage-scanner.json
# The milter config ships with the test-stack-proven values
# (OnInfected Reject / OnFail Defer); install the repo copy if absent.
[ -f clamav/clamav-milter.conf ] || echo "WARN: clamav/clamav-milter.conf missing — create it from the P0-proven config before first start" >&2

echo "== build sidecars & pull images =="
docker compose build attachlimit storage-scanner
docker compose pull

echo "== start =="
docker compose up -d
docker compose ps

cat <<'EOF'

Next steps (manual gates — DEPLOY-CHECKLIST.md has the full list):
  1. Bootstrap the admin account (STALWART_RECOVERY_ADMIN is set in
     .env for the first boot), then remove it from .env.
  2. Apply the frozen settings:  python3 config/apply-settings.py --apply
     (dry-run first; it prints every change it will make)
  3. Create the domain, accounts, DKIM key; put a real certificate on
     the HTTPS listener and the CA into certs/ca.pem for Bulwark.
  4. DNS records: python3 dns/cloudflare_mail_dns.py (dry-run first;
     writing to the nopei.com zone requires the owner's explicit go —
     the zone stays untouched until then).
  5. PTR (reverse DNS) is set at the host provider, not in Cloudflare.
  6. Install the ClamAV watchdog units (clamav-watchdog/*.service,
     *.timer) and the backup cron (README.md), then run one backup
     drill and one restore drill before accepting production mail.
EOF
