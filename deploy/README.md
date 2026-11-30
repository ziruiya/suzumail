# SuzuMail deploy/ — our own outer layer (core is upstream Stalwart, see ../SUZUMAIL.md)

| Piece | What it does |
|---|---|
| `install.sh` | Fresh-instance bootstrap on Ubuntu 24.04: updates, Docker, firewall, first start |
| `docker-compose.yml` | Stalwart pinned to the mirrored code version (`IMAGE_TAG`, default v1.2.0); config/data as bind mounts for easy backup |
| `.env.example` | Domain/hostname/tag settings; copy to `.env` on the server, never commit `.env` |
| `dns/cloudflare_mail_dns.py` | Writes the mail DNS set (A/MX/SPF/DKIM/DMARC) to Cloudflare. **Dry-run by default**; `--plan` prints the set with no network; writes only with `--apply`. PTR is KAGOYA-side, the script only reminds |
| `backup/backup.sh` | Nightly backup: brief stop → tar config+data → integrity check → restart (trap-guaranteed), keeps 7 |
| `patrol/blacklist_check.py` | DNSBL check for the server IP (Spamhaus/SpamCop/Barracuda/UCEPROTECT/Mailspike); exit 1 when listed, cron-friendly `--quiet` |

Order of use: install → configure Stalwart + export DKIM → DNS (owner's go required before `--apply`; the nopei.com zone stays untouched until then) → PTR at KAGOYA → send/receive acceptance tests → backup cron + patrol cron.

First start: `docker logs stalwart` shows the initial admin credentials — save them to the vault immediately.
