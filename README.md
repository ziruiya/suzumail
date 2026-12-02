# SuzuMail

Personal / small-family self-hosted mail system. Core mail server is
[Stalwart](https://stalw.art) v1.2.0 (AGPL-3.0, vendored in this repository);
the webmail is Bulwark 1.22.1 with a SuzuMail i18n overlay. Everything SuzuMail
adds lives in the outer layer under `deploy/` — the upstream core is not
modified.

Design priorities (in order): no mail loss; account and data security;
correct, reliable delivery; Gmail/QQ-class webmail fluency; long-term
maintainability and recoverability; then resource/cost optimisation.

## Architecture

| Layer | What | Where |
|---|---|---|
| Mail core | Stalwart v1.2.0 community (SMTP / IMAP / JMAP / POP3-off by default, CalDAV/CardDAV) | this repo (vendored, unmodified) |
| Webmail | Bulwark 1.22.1 + SuzuMail custom overlay image `suzumail/bulwark:1.22.1-suzu.2` (branding, zh default, zh/ja time-zone i18n) | `deploy/bulwark-custom-overlay/` |
| Deployment | Dual-host layout: `host-mail` (Stalwart + Bulwark + Caddy) and `host-scan` (ClamAV), WireGuard link, nft isolation gates | `deploy/host-mail/`, `deploy/host-scan/`, `deploy/link/`, `deploy/proxy/` |
| Attachment guard | Milter enforcing the aggregate attachment limit, fail-closed | `deploy/milter-attachment-limit/` |
| Storage AV | Periodic store scanner (accepted-gap design: 5-minute cycle) + signature watchdog / dead-man switch | `deploy/storage-scanner/`, `deploy/clamav-watchdog/` |
| Backup / restore | restic with two-state recovery-point qualification (local verified vs offsite qualified), isolated restore with nonce-bound nft rules, rollback gate | `deploy/backup/`, `deploy/restore/`, `deploy/lib/` |
| Config | One declarative settings manifest applied idempotently (limits, authBan, protocol surface) | `deploy/config/` |
| DNS | Cloudflare API helper for the mail record set | `deploy/dns/` |
| Patrol | Blacklist patrol for the sending IP/domain | `deploy/patrol/` |

Outbound delivery defaults to an external relay (SMTP2GO; Amazon SES as
fallback) so a fresh host IP is not on the critical path. Inbound port 25 is
direct to the host.

Account baseline: 20 GB quota per account, 25 MiB aggregate raw attachments
per message, 40 MiB whole-message cap, Trash/Junk retention 30 days,
per-account outbound rate limits, login throttling via Stalwart authBan,
TOTP two-factor with admin emergency recovery.

## Deployment entry points

- Start with `deploy/README.md` (layout map), then `deploy/RUNBOOK.md`
  (operations, backup/restore, upgrade, isolation recovery, emergency
  recovery) and `deploy/DEPLOY-CHECKLIST.md` (first-bring-up checklist).
- `SUZUMAIL.md` records the product decisions, exclusions (66 SELv2
  enterprise-only upstream files were not vendored) and project status.

## Status

Repository construction is complete: the outer layer passed its full
review cycle (spec freeze, P0 determinations, P1 feature closure, P2
deploy/backup/restore hardening, P3 client final verification).
**No production deployment has been performed yet** — no host, no DNS
records, no relay account. The live-acceptance items that can only be
verified on a real host (72-hour stability run, DNS red/green self-check,
mail-tester score, real-mailbox inbox placement, three-pass authentication
results, background Web Push, formal three-round login sampling, client
metrics re-measurement) are tracked in `SUZUMAIL.md` §Status and become
due at deployment time.

A public demo with fictional data runs at
https://suzumail-demo.suzu.life (sample accounts are listed on its login
page).

## Known gaps (non-blocking unless noted)

- **Webmail header search returned no results in the P3 bench runs**
  (real key-event typing, Enter, list and message views, before and after
  a full local sync), while server-side JMAP text/subject search answers
  correctly in under a second. Treat in-webmail search as unavailable
  until a Bulwark upgrade fixes it; this is the one P3 item that failed
  its spec gate (search first result ≤1 s) and should be re-tested first
  at deployment.
- External images: blocked by default with a per-message "Load images"
  action (verified); no per-sender always-allow affordance was found in
  Bulwark 1.22.1.
- Stored-mail antivirus coverage is periodic (5-minute scan cycle) rather
  than on-write; messages arriving during a scanner outage are covered by
  the next cycle after recovery. Accepted explicitly by the product owner
  (P0-06a).
- Cold start on the shared bench host: LCP median 2.70 s (LAN, fresh
  profile) against a ≤2.5 s target; hot start median 1.07 s against a
  ≤1 s target — both level with the P0 baselines on the same host and
  expected to improve on a dedicated production host; re-measure at
  deployment. First-ever load over throttled 4G is bundle-bound
  (12.6–14.9 s).

## Licence

AGPL-3.0. The vendored core is upstream Stalwart v1.2.0; its original
readme is preserved at `docs/upstream-readme-stalwart.md`, and all upstream
copyright headers are intact. Files that upstream only licences under the
Stalwart Enterprise Licence (SELv2) were excluded before vendoring; the
list is `docs/excluded-enterprise-files.txt`.
