# SuzuMail operations runbook

Scope: the production stack defined by `docker-compose.yml` in this
directory (Stalwart + Bulwark + two ClamAV paths + attachment milter +
storage scanner + host-side ClamAV watchdog). All procedures were
drilled on the P0 test stack; measured values are cited where the spec
sets a contract.

## 1. Daily inspection （日常巡检）

| Check | Where | Healthy |
|---|---|---|
| Stack up | `docker compose ps` | all services Up; stalwart answering on 443/993 |
| Trader/production neighbours (shared host only) | host monitoring | no SuzuMail action may degrade co-hosted production; if it does, stop the SuzuMail stack first |
| Watchdog state | `state/av/av-state.json` | `sig_status: fresh`, heartbeat < 60s old, `milter_blocked_by_watchdog: false` |
| Scanner state | `state/scanner/scanner-status.json` | last cycle < 10 min ago, `pending: 0` (or draining), no `timeliness_violation` |
| Backup freshness | `snapshots/` newest dir + `backup.log` | newest successful snapshot < 6h old (RPO ≤ 6h) |
| Disk | host | below the 70% first protection threshold (SPEC: 70/80/90/95% escalating actions: warn → block large imports → tempfail inbound → read-only) |
| Blacklist | `patrol/blacklist_check.py` exit code | 0 (cron runs it; exit 1 = listed, act same day) |
| Queue | admin UI / management API | no growing outbound backlog; deferrals explained by §5/§6 events |

## 2. Backup & restore

Backup runs from cron every 6 hours: `backup/backup.sh --label cron`
(RPO ≤ 6h; retention 28 snapshots ≈ 7 days, pruned only after a
successful run). The mechanism is the frozen stop-write window:
gate close (SMTP DATA → 451 via AV-milter stop) → drain → stop →
stopped-state snapshot of data/blob/config/keys → sha256 verify →
restart → gate reopen (probe-verified 250). A snapshot directory with
a `FAILED` marker is never trusted and never pruned automatically.

Restore drill / real restore (RTO ≤ 4h contract; the P2 drill on a
25GB / 100k-message store completed in minutes):

1. Pick the snapshot; verify `sha256sum -c SHA256SUMS` inside it.
2. Scratch first, always: `restore/restore.sh <snapshot> /srv/suzumail-scratch`
   brings up an isolated Stalwart on localhost ports 29080/28443/28993.
3. Verify the scratch instance:
   - service starts, management API answers;
   - an account logs in (JMAP session + IMAP login);
   - per-mailbox message counts equal the source audit, and sampled
     messages match byte-for-byte (subject + body hash);
   - settings readback matches `config/settings-manifest.json`
     (run `apply-settings.py` against the scratch port, dry-run);
   - key material complete: TLS certificate and DKIM signature objects
     present in the readback, `.env`/keys piece restored with 600 perms.
4. Only then plan the production cutover: it is an incident procedure
   — close the write gate (lib/gate.sh), stop, swap the live
   `stalwart/data` + `stalwart/etc` with the snapshot pieces, start,
   verify as in step 3, reopen the gate. Mail that arrived after the
   snapshot is NOT in it; reconcile before reopening (this is why
   scratch-first and gate-first are mandatory).

## 3. Upgrade

`upgrade/upgrade.sh run` with `TARGET_IMAGE=<repo>@sha256:<digest>`.
Frozen flow (p0-determinations-draft.md §一）: precheck → gate close →
stop → snapshot → image swap via compose override → isolated
verification with test accounts only → **commit point = gate reopen**.
Isolation during verification is a network-layer property: the stack
(incl. the AV milter) is fully functional — a stopped milter would
tempfail the verification mail itself — while the host firewall keeps
the public ports closed (on the test stack, all bindings are
localhost/container-only by construction).

- Any failure before the commit point rolls back automatically
  (full-directory snapshot restore, old image, verify, reopen).
- After the commit point, `upgrade.sh rollback` REFUSES — by design.
  Post-commit problems: forward-fix; a restore is only allowed via
  the incident procedure (fresh gate + incremental reconciliation of
  mail accepted since the commit point).
- Record run id, snapshot id, gate-close and commit times from
  `.upgrade/<run>/state.json` in the ops log.

## 4. Admin emergency recovery (M-16, amended contract)

Contract change approved by the owner on 2026-12-01: Stalwart's TOTP
has no user recovery codes; the formal recovery path is this admin
procedure (live-tested in P0 batch 9, where a TOTP-locked test account
was recovered exactly this way). Note the related product fact: once
TOTP is on, Bulwark's own security settings page is unavailable for
that account — all credential surgery happens in the admin surface.

Scenario: a user lost their TOTP device and cannot sign in.

1. Confirm the requester is the account owner through an out-of-band
   channel you already trust. This procedure bypasses the second
   factor; identity proofing is the whole security of it.
2. Open the management surface via SSH tunnel (localhost:8080) with
   the admin account. If the admin account itself is the locked one,
   restart the stalwart service once with `STALWART_RECOVERY_ADMIN`
   set in `.env` (recovery admin), use it, then remove the variable
   and restart again.
3. In the admin account view, open the locked account's credentials:
   replace the account's credential set — set a new temporary password
   and REMOVE the TOTP credential (this is what batch 9 executed via
   the management API: credential replacement; IMAP main-password
   login worked again immediately after).
4. Also revoke the account's app passwords and active sessions in the
   same sitting if device loss (not just TOTP loss) is suspected.
5. Hand the temporary password to the user out-of-band; watch them
   sign in, set their own password, and re-enrol TOTP.
6. Log: date/time, account, who approved, what was replaced (never
   log the temporary password itself).

## 5. Scan timeliness violations （扫描时效违规）

口径 (p0-determinations-r3.md §三）: oldest unscanned > 10 min = warn,
> 15 min = severe + recorded as a scan-timeliness violation. The
15-minute figure is a target under normal operation, not a guaranteed
bound during faults.

1. Read `state/scanner/scanner-status.json` (fields: `pending`,
   `oldest_pending_age_s`, `alerts`) and the scanner log.
2. Usual causes: scanner container down (restart it), scanner-side
   clamd down (see §6), JMAP 429 throttling during a burst (the
   scanner backs off exponentially; a large import drains over
   several cycles — check `pending` is shrinking), host overload.
3. While violations persist, storage-entry mail (IMAP APPEND / drafts
   / imports) is registered unscanned and will be rescanned first
   when service recovers; MTA-path mail is unaffected (realtime
   milter). Do not "fix" a backlog by marking entries scanned.

## 6. Stale signature database （特征库过期 > 72h)

The watchdog handles this automatically; this section is for when it
alerts or the dead-man switch fires.

- Fresh signatures: watchdog leaves the milter running; SMTP normal.
- Stale / clamd down / watchdog state unknown: the watchdog kills
  clamav-milter → the AV milter object fails → Stalwart tempfails
  SMTP DATA with 451 (senders retry; nothing is lost). Storage-entry
  mail is deferred by the scanner (registered, not scanned) and
  rescanned first on recovery.
- Dead-man switch: if the watchdog itself dies, the systemd timer's
  `--deadman-check` treats missing heartbeat (> 180s) as unknown =
  unavailable: milter killed, state rewritten `watchdog_dead`, exit
  code 3. Restart the watchdog service; it auto-resets the milter
  once signatures are fresh and clamd answers PING.
- Manual checks: signature age in `state/av/av-state.json`
  (`sig_age_s`, threshold 259200s); force a freshclam run inside the
  clamav container if the DB is stale; if the DB cannot update
  (network), the tempfail state is the CORRECT state — do not bypass
  it by disabling the AV milter object.

## 7. authBan false positives （误封处置）

Frozen values: `authBanRate {10 failures / 1h}` per source IP,
`authBanPeriod 1200s` (explicit — never leave it null, null means
permanent). The ban is per source IP: the account itself is never
locked, and the same account from a clean IP signs in immediately.

1. Confirm from the admin surface: `x:BlockedIp` entries with
   `reason=authFailure` show the banned IP and `expiresAt`.
2. If the user is behind a shared/NAT address and locked out by
   someone else's failures: they can sign in from any other network
   immediately (e.g. phone on mobile data) — that is the first-line
   answer; the ban expires by itself within 20 minutes.
3. To clear manually: delete the `x:BlockedIp` entry via the
   management API, and note it in the ops log (repeated manual clears
   for the same IP mean the threshold is wrong for that environment —
   raise it in the manifest, not by habit).

## 8. Alert state files (interfaces)

| File | Writer | Key fields | Consumers |
|---|---|---|---|
| `state/av/av-state.json` | ClamAV watchdog (host) | `sig_status` (fresh/stale/unknown), `sig_age_s`, `clamd_up`, `milter_blocked_by_watchdog`, heartbeat timestamp | storage scanner (defers scanning when not fresh), operator, external monitoring |
| `state/scanner/scanner-status.json` | storage scanner | `pending`, `oldest_pending_age_s`, `alerts[]` (backlog / timeliness), last-cycle summary | operator, external monitoring |
| `backup.log` / `upgrade.log` | backup.sh / upgrade.sh (via lib/gate.sh) | gate close/open events with probe results | operator |
| `.upgrade/<run>/state.json` | upgrade.sh | phase history, gate_closed_at, committed_at, snapshot path | `upgrade.sh status`, incident review |
| `snapshots/<id>/meta.json` + `SHA256SUMS` | backup.sh / upgrade.sh | snapshot id, sizes, blob stats, checksums | restore.sh |

Production alert routing wraps these files (a watcher that ships
`alerts[]`, stale heartbeats and `FAILED` snapshot markers to the
operator's channel); the files above are the stable interface —
routing is deployment-specific and intentionally not baked into the
tools.
