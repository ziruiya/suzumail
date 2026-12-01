# SuzuMail deployment checklist （部署检查单）

Frozen-spec gates that a fresh deployment must pass, in order. Items
marked [P0 定案] come from measured P0/P1/P2 results, not preference.

## Host & stack （双宿主，P0 定案 D2)

- [ ] Two hosts: mail host (this checklist's machine) + scan host (UMIDORI) joined by the WireGuard link (`link/LINK.md`); scan services answer ONLY on the link address (milter 7357 / clamd 3310 / ssh) and on no public interface.
- [ ] Host firewall opens exactly 22/25/465/587/993/443/4190 (install.sh does this). POP3 (110/995), plaintext IMAP (143) and management (8080) are NOT reachable from the internet; 8080 answers on localhost only.
- [ ] Mail-host resource caps sum ≤ the 2GB host class (host-mail compose: 1920MiB); scan-host ClamAV caps ≥ the measured 1.80GiB signature-reload peak (2560MiB each).
- [ ] Stalwart runs the CANDIDATE image built from this repository (`candidate/candidate-image.env`; binary sha256 recorded), not the upstream image.
- [ ] `docker compose config` renders with every third-party image pinned by digest; sidecars built from this repo.
- [ ] HTTPS topology closed: host 443 is owned by the proxy (`proxy/Caddyfile`) — mail hostname → Stalwart, webmail hostname → Bulwark; Stalwart's own 443 is internal-only; management paths are not routed (probe per `proxy/README.md`).
- [ ] `python3 config/apply-settings.py` (dry-run) shows no unexplained diffs; then `--apply` and a second dry-run shows zero changes.
- [ ] Listener readback (`x:NetworkListener`) matches the minimal-open set: smtp 25, submission 465 + 587, imaps 993, https 443, managesieve 4190, management http bound to localhost only. No POP3 listener provisioned (the upstream default set includes one on 995 — remove it, and it is never published), no plaintext IMAP listener, no Exchange/EAS listener. [P0 测试栈读回：默认监听集含 pop3/995、无独立 587——部署时按本条调整并读回]
- [ ] Milter wiring read back from the management API: two `x:MtaMilter` objects, both `tempFailOnError=true`; attachment milter (port 7360) `dataTimeout=120000`; AV milter (port 7357) `dataTimeout=60000`; `clamav-milter.conf` carries `OnInfected Reject` + `OnFail Defer` [P0 第三批：镜像默认不启 milter 且默认只记录放行，这两行缺一不可].
- [ ] Changing any MTA-side setting is followed by a Stalwart restart and a real send/receive test [P0 第三批实测：MTA 侧改值不重启不生效].

## Certificates & webmail trust [P0 定案]

- [ ] Stalwart's HTTPS listener carries a real certificate for the mail hostname (public CA, or the host CA whose `ca.pem` is mounted into Bulwark at `certs/ca.pem`).
- [ ] Bulwark environment has `NODE_EXTRA_CA_CERTS=/certs/ca.pem` and does NOT have `NODE_TLS_REJECT_UNAUTHORIZED=0` anywhere [P0 第二批实测：自签且不信任时 Bulwark 会话存不下；测试栈的 `=0` 是测试专用，生产禁用].
- [ ] Webmail login works end-to-end in a real browser (session persists across reload).

## Offline mail — first-run guidance [P0 定案]

- [ ] Bulwark "Keep mail on this device" is OFF by default; with it off, message bodies do NOT open offline [P0 第八批实测].
- [ ] First-run guidance for every account says: open webmail → Settings → enable "Keep mail on this device" if offline reading is wanted, and note the retention window shown there.
- [ ] After enabling, an offline spot check passes: go offline, a retained message body opens; sign out and confirm local copies are removed (product promise; re-verify per release, P0 第九批只验到 localStorage 层).

## Accounts & security baseline

- [ ] Per-account baseline set at creation: 20GB quota; Trash/Junk retention 30 days; outbound 500 external recipients/day + 100/hour (SPEC §3 M-12).
- [ ] TOTP offered to every account; users are told there are NO recovery codes in this product — the recovery path is the admin emergency procedure (RUNBOOK.md), which is the M-16 contract as amended with the owner's approval (2026-12-01).
- [ ] App passwords are the only way for IMAP/SMTP clients on TOTP accounts (verified behavior: main password is rejected with an MFA notice).
- [ ] Scanner service accounts (`scanner@…` reader + notifier) exist; their passwords are in `.env` only.
- [ ] `STALWART_RECOVERY_ADMIN` removed from `.env` after bootstrap (or rotated into the vault); management access is SSH-tunnel only.

## Go-live operations

- [ ] ClamAV watchdog systemd units + dead-man timer installed ON THE SCAN HOST and `av-state.json` is fresh (< 60s old) in its `state/av/`; the mail host's view of AV state arrives via the scanner's deferred/rescan behavior and link checks.
- [ ] Storage scanner is cycling (300s) and `scanner-status.json` is fresh in `state/scanner/`.
- [ ] Backup cron installed per `backup/README.md` (increments every 2h, daily 02:30, `backup.sh check` every 30 min); `backup-status.json` shows `rpo_ok: true` with an offsite-landed newest point; one full backup drill AND one scratch restore drill have been run on THIS host and logged (RUNBOOK.md procedures).
- [ ] Blacklist patrol cron installed (`patrol/blacklist_check.py`); server IP checked clean before the first production send.
- [ ] DNS remains the owner's explicit gate: `dns/cloudflare_mail_dns.py` dry-run output reviewed; `--apply` only on the owner's word; PTR set at the provider.
