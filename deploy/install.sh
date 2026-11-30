#!/usr/bin/env bash
# SuzuMail server bootstrap (Ubuntu Server 24.04 LTS, KAGOYA instance).
# Idempotent: safe to re-run. Run as root on a fresh instance.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
cd "$(dirname "$0")"

echo "== system update =="
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y upgrade

echo "== docker + firewall tools =="
apt-get -y install docker.io docker-compose-v2 ufw curl ca-certificates
systemctl enable --now docker

echo "== hostname / timezone =="
hostnamectl set-hostname mail.nopei.com || true
timedatectl set-timezone Asia/Tokyo || true

echo "== firewall (ufw) =="
ufw allow 22/tcp    # SSH (key-only, enforced in sshd config separately)
ufw allow 25/tcp    # SMTP receive
ufw allow 465/tcp   # SMTPS submission
ufw allow 587/tcp   # SMTP submission
ufw allow 993/tcp   # IMAPS
ufw allow 995/tcp   # POP3S
ufw allow 443/tcp   # JMAP / Webmail / Admin
ufw allow 4190/tcp  # ManageSieve
ufw --force enable

echo "== env file =="
[ -f .env ] || cp .env.example .env

echo "== pull image & start =="
mkdir -p config data
docker compose pull
docker compose up -d
docker compose ps

cat <<'EOF'

Next steps (manual gates, see repo SUZUMAIL.md and deploy/README.md):
  1. docker logs stalwart   -> grab the first-run admin credentials
  2. Configure domain nopei.com / hostname mail.nopei.com in the admin UI,
     generate the DKIM key and export its public part.
  3. DNS records: python3 dns/cloudflare_mail_dns.py (dry-run first;
     writing to the zone requires the owner's explicit go).
  4. PTR (reverse DNS) is set on the KAGOYA side, not in Cloudflare.
EOF
