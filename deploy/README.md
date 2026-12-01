# SuzuMail deploy/ — our own outer layer (core is upstream Stalwart, see ../SUZUMAIL.md)

Frozen-spec production set (SPEC v0.3; P0 selection, P1 hardening,
P2 operations). Everything below was drilled on the UMIDORI P0 test
stack before being frozen here.

| Piece | What it does |
|---|---|
| `install.sh` | Fresh-instance bootstrap on Ubuntu 24.04: updates, Docker, firewall (exactly the frozen port set), layout, first start |
| `docker-compose.yml` | The full stack: Stalwart + Bulwark + ClamAV (milter) + attachment milter + scanner-side ClamAV + storage scanner. Third-party images pinned by digest |
| `.env.example` | Secrets & site settings; copy to `.env` on the server (chmod 600, never commit) |
| `config/settings-manifest.json` + `config/apply-settings.py` | Every frozen `x:*` value （限额表， MtaStageData 41,943,044, authBan 10/1h + 1200s, throttles 200/h, milter timeouts) as an idempotent manifest; dry-run by default |
| `clamav/clamav-milter.conf` | The proven milter config (`OnInfected Reject` / `OnFail Defer` — the image defaults do neither) |
| `milter-attachment-limit/` | Attachment-total (≤25MiB) DATA-stage milter, fail-closed (P1) |
| `storage-scanner/` | Storage-entry periodic scanner: 300s cycle, quarantine + keywords + notifications, deferred rescan while AV signatures are stale (P2) |
| `clamav-watchdog/` | Signature-freshness watchdog + dead-man switch (host systemd): stale DB ⇒ milter made unavailable ⇒ SMTP tempfails 451, nothing is lost (P2) |
| `lib/gate.sh` + `lib/probe_smtp.py` | The shared write-gate: tempfail-on/off via the AV milter, always probe-verified |
| `backup/backup.sh` | Stop-write-window snapshot (data/blob/config/keys + sha256 manifest). RPO ≤ 6h via cron below; retention 28 |
| `restore/restore.sh` | Verify + materialize a snapshot into a scratch instance for restore drills / incident recovery |
| `upgrade/upgrade.sh` | Stop-write-window upgrade with isolated verification and a hardcoded commit point; post-commit unconditional rollback is refused by design |
| `dns/cloudflare_mail_dns.py` | Writes the mail DNS set (A/MX/SPF/DKIM/DMARC) to Cloudflare. **Dry-run by default**; writes only with `--apply` and only on the owner's explicit go. PTR is provider-side |
| `patrol/blacklist_check.py` | DNSBL check for the server IP (Spamhaus/SpamCop/Barracuda/UCEPROTECT/Mailspike); exit 1 when listed |
| `DEPLOY-CHECKLIST.md` | Go-live gates, incl. the P0-proven certificate-trust and offline-mail first-run items |
| `RUNBOOK.md` | Daily inspection, backup/restore, upgrade, admin emergency recovery (M-16 amended contract), timeliness/stale-DB/authBan procedures, alert file interfaces |

Order of use: install → bootstrap admin → `apply-settings.py --apply`
→ domain/accounts/DKIM/certificate → DNS (owner's go) → PTR →
send/receive acceptance → watchdog units + backup cron + patrol cron
→ one backup drill and one restore drill on the host.

Backup cron (RPO ≤ 6h):

```cron
17 */6 * * *  cd /srv/suzumail/deploy && ./backup/backup.sh --label cron >> backup.log 2>&1
```

First start: set `STALWART_RECOVERY_ADMIN` in `.env` for the first
boot, create the real admin account, then remove the variable
(RUNBOOK.md §4 covers the same lever for emergency recovery).
