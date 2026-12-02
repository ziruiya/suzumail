# SuzuMail deploy/ — our own outer layer (core is upstream Stalwart, see ../SUZUMAIL.md)

Frozen-spec production set (SPEC v0.3; P0 selection, P1 hardening,
P2 operations, P2 rework for the GPT close-out review, P3 webmail
i18n overlay). Everything
below was drilled on the UMIDORI test bench before being frozen
here — the dual-host set in its simulation form (two compose
projects + link bridge + WAN client), the single-host tools
against the P0 test stack.

## Topology: dual-host (P0 determination D2)

| Host | Runs | Definition |
|---|---|---|
| Mail host (2GB-class VPS) | Stalwart (candidate image), Bulwark, attachment milter, storage scanner, HTTPS proxy | `host-mail/` |
| Scan host (UMIDORI) | ClamAV (milter + scan engines), watchdog + dead-man, gate endpoint, restic repository | `host-scan/` |
| Private link | WireGuard; milter 7357, clamd 3310, ssh for gate + backup | `link/` |

There is intentionally **no top-level docker-compose.yml**: the
old single-host compose contradicted D2 (ClamAV on the 2GB host,
caps below the measured signature-reload peak). `install.sh`
copies `host-mail/docker-compose.yml` to the deploy root, which
is where the tools operate.

| Piece | What it does |
|---|---|
| `install.sh` | Mail-host bootstrap on Ubuntu 24.04: Docker, firewall (exactly the frozen port set), pinned restic, WireGuard tools, layout, first start |
| `host-mail/` | Mail-host compose (caps sum 1920MiB ≤ 2GB class) + env template |
| `host-scan/` | Scan-host compose (ClamAV caps 2560MiB each ≥ 1.80GiB reload peak) + `gate-ctl.sh` (the remote gate endpoint) |
| `link/` | WireGuard templates + the link contract: flows, authentication, fail-closed failure matrix |
| `proxy/` | Caddy owns host 443: mail hostname → Stalwart, webmail hostname → Bulwark; management surface is never routed |
| `candidate/` | Builds the deployable Stalwart image from THIS tree (M-20-reviewed) and pins it: source commit + binary sha256 + image id |
| `config/settings-manifest.json` + `config/apply-settings.py` | Every frozen `x:*` value （限额表， MtaStageData 41,943,044, authBan 10/1h + 1200s, throttles 200/h, milter timeouts) as an idempotent manifest; dry-run by default. In dual-host the AV milter object points at the link address (matched by port) |
| `clamav/clamav-milter.conf` | The proven milter config (`OnInfected Reject` / `OnFail Defer` — the image defaults do neither) |
| `milter-attachment-limit/` | Attachment-total (≤25MiB) DATA-stage milter, fail-closed (P1) |
| `bulwark-custom-overlay/` | Bulwark 1.22.1 overlay image (BRAND-02): Suzu branding (runtime config + asset replacement + targeted patches), zh default locale, and the four untranslated `settings.language_region.time_zone.*` keys (zh/ja); idempotent, fail-loud, self-checking |
| `storage-scanner/` | Storage-entry periodic scanner: 300s cycle, quarantine + keywords + notifications, deferred rescan while AV signatures are stale (P2) |
| `clamav-watchdog/` | Signature-freshness watchdog + dead-man switch (scan-host systemd): stale DB ⇒ milter made unavailable ⇒ SMTP tempfails 451 (P2). Respects the gate hold (see below) |
| `lib/gate.sh` + `lib/probe_smtp.py` | The write gate: tempfail on/off via the AV milter, always probe-verified. Production transport is SSH to the scan host's `gate-ctl.sh`; `local` is for the single-host test stack |
| `lib/isolation.sh` | nftables production write isolation for upgrades: drops mail-port traffic to the host's public addresses except the allowlist; established and probe-verified by upgrade.sh |
| `lib/ops.sh` | The ops lock (backup/upgrade/restore mutual exclusion) + the gate hold (stops the watchdog fighting a deliberate milter stop) |
| `backup/backup.sh` + `backup/README.md` | The full M-18 lifecycle on restic: stop-write consistent points, offsite encrypted repository, measured RPO (`check` subcommand + violation log), retention 48h/30d/3mo, capacity guard |
| `restore/restore.sh` + `restore/verify_restore.py` | Clean-room restore (empty target enforced, production target refused), outbound-isolated scratch network, extended verification (counts, samples, attachments, auth, contacts, calendar, settings, keys), defined RTO timing |
| `upgrade/upgrade.sh` | Upgrade under verified network isolation: snapshot → trial → verification → commit persists the image into the baseline compose → isolation release. Whole-directory rollback; abnormal exit leaves isolation HELD for `recover`; post-commit rollback refused |
| `dns/cloudflare_mail_dns.py` | Writes the mail DNS set (A/MX/SPF/DKIM/DMARC) to Cloudflare. **Dry-run by default**; writes only with `--apply` and only on the owner's explicit go. PTR is provider-side |
| `patrol/blacklist_check.py` | DNSBL check for the server IP (Spamhaus/SpamCop/Barracuda/UCEPROTECT/Mailspike); exit 1 when listed |
| `DEPLOY-CHECKLIST.md` | Go-live gates, incl. the P0-proven certificate-trust and offline-mail first-run items |
| `RUNBOOK.md` | Daily inspection, backup/restore, upgrade + isolation recovery, admin emergency recovery (M-16 amended contract), timeliness/stale-DB/authBan procedures, mutual-exclusion map, alert file interfaces |

Order of use: scan host up (host-scan + watchdog + repository) →
link up (WireGuard, verify) → mail host install → bootstrap admin
→ `apply-settings.py --apply` → domain/accounts/DKIM/certificate →
DNS (owner's go) → PTR → send/receive acceptance → backup cron +
patrol cron → one backup drill and one restore drill on the host.

First start: set `STALWART_RECOVERY_ADMIN` in `.env` for the first
boot, create the real admin account, then remove the variable
(RUNBOOK.md §4 covers the same lever for emergency recovery).
