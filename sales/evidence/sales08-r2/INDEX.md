# SALES-08 R2 — Evidence Index (defect D-1 rework, scope M-01..M-04)

R1 verdict: `research/sales08-gpt-verdict-r1-20261204.txt` (Item 3 FAIL ->
defect D-1: tier limits existed only as a sales-side ledger; the mail
server enforced nothing per-account). This pack is the R2 rework
evidence. All raw logs are in `logs/`, all driver scripts in
`scripts/`; nothing here is a summary-only claim — every cell below
points at a raw log line.

## Candidate identity (SERVER_CANDIDATE_REBINDING record)

- Sales candidate commit: `583d675a8ec630a93c6c3a399416abe0bf1b2c84`
  (parent is the R1 evidence commit 013c2123). This evidence pack is
  committed on top of it.
- Server image: `suzumail/stalwart:1.2.0-sales08r2`
  image id `sha256:a7675df7e531d83cc7ba9e604c7f994d2ff71948c365cd9a5578e243e0c1d5b7`
- Image construction: `FROM suzumail/stalwart:1.2.0-sales06r3` +
  `COPY` of the newly built server binary to
  `/usr/local/bin/stalwart`. Nothing else changed vs sales06r3.
- Binary sha256:
  `6f470db6ccf9b0e59df95e1f7c495ca27617970dbec6223c5dd09083bf59a366`
  (verified identical inside the image via docker create + cp readback,
  and it is byte-identical to the binary the live matrix ran against:
  the live stack mounts this exact file).
- Build: `cargo build --release -p stalwart --no-default-features
  --features "sqlite postgres mysql rocks s3 redis keep azure nats
  exchange"` on UMIDORI, BUILD_EXIT=0 (`logs/build-s08r2.log`);
  `cargo check -p registry -p common -p smtp` clean
  (`logs/check-s08r2.log`); `cargo test --release -p common
  send_quota`: 3 passed (`logs/test-s08r2.log`).

## What the fix is (source diff vs 013c2123)

Server side (community source, modified directly):
- `crates/registry/src/schema/enums.rs` + `enums_impl.rs`: three new
  Permission variants `SuzuTierL2` (684), `SuzuTierL3` (685),
  `SuzuTierExempt` (686); Permission COUNT 684 -> 687. Tier is carried
  on the account object itself via the existing permissions channel —
  no side channel, no webmail/API-layer check.
- `crates/common/src/send_quota.rs` (new): tier resolution
  (Exempt > L3 > L2 > unmarked = L1, so a brand-new account is limited
  from its first delivery), the frozen limit table
  (L1 50/20/20/5/20, L2 200/50/50/10/50, L3 500/100/50/20/50 —
  day/hour/per-message/per-minute-sustained/burst), metering state
  persisted in the data store (`Subspace::System` key
  `suzu-send-quota:v1:<account_id>`, fixed 40-byte encoding), atomic
  compare-and-swap debit (hash-asserted, bounded retries), UTC
  fixed day/hour windows, exact token bucket (millitokens + refill
  remainder, no integer-division loss), and fail-closed behavior:
  any store read/write/decode failure rejects the submission.
- `crates/smtp/src/inbound/data.rs`: enforcement hook inside
  `queue_message`, after the SALES-05 second credential check and
  before queueing — the single choke point shared by SMTP
  465/587/25-authenticated submission and JMAP EmailSubmission.
  Only authenticated submissions meter; only external envelope
  recipients count (local-domain recipients are free); a rejected
  submission debits nothing; queue retries never re-meter.
  Rejections are attributable to the tier policy by their text:
  `552 5.5.3 Too many recipients (SuzuMail sending limit, tier X
  per-message cap)` / `452 4.7.1 Sending limit exceeded (SuzuMail
  tier X <per-minute|hourly|daily> limit), please retry after N
  seconds.` / `451 4.3.5 Sending quota could not be verified,
  please retry later.`

Sales side:
- `sales_api/sending_tier.py`: tier -> permission-marker mapping,
  `sync_account_tier` (new remote op kind `TIER_SYNC`: plan-first,
  claim, write, readback-verify, FAILED/UNKNOWN split, reconcile),
  marker merge that touches only the tier keys in
  enabledPermissions and preserves every other enabled/disabled key;
  INTERNAL accounts are skipped (no commercial tier marker).
- `sales_api/lifecycle.py`: the per-account lifecycle sweep calls
  `sync_account_tier` after the block sync; `reconcile_remote_ops`
  dispatches TIER_SYNC ops.
- Migration `0033_sales08_r2.sql`: widens the
  `account_remote_ops.op_kind` CHECK to include `TIER_SYNC`
  (table-rebuild migration, same pattern as 0031).
- `tests/test_sales08_r2.py`: 9 new tests (marker merge purity,
  promotion lands marker, NOOP, ABUSE block preserved, demotion
  strips marker, INTERNAL skip, write-failure UNKNOWN -> MANUAL
  reconcile, evaluate->sync end to end).

## Live matrix (M-04) — final results

Live stack: candidate binary on UMIDORI (docker network only, no
host ports), SQLite data store, real clock. Window boundaries that
cannot be waited out were exercised by seeding the persisted quota
state directly in the store while the server was stopped
(`scripts/seed.py`) — the server then enforced against that state
with its own code, which is exactly the production read path.
libfaketime was evaluated first and rejected: it deadlocks this
binary at startup (futex wait, zero CPU); the seed method is
deterministic and exercises the real persisted format end to end.

71 cells recorded in `logs/results.jsonl` (every phase attempt,
including superseded ones). Final tally: all substantive assertions
PASS. Three cells show FAIL as their last same-name occurrence; each
is a test-harness artifact with a corrected rerun on record:

1. `m03.suspended-not-lifted-by-sync` (phase p6): the phase drove
   the lifecycle with a simulated clock 11 days in the future; the
   credential freeze is `expiry = lifecycle-now - 1s`, so the freeze
   landed in the future. Rerun as phase p6b with identical
   preconditions (L2 synced + ABUSE block) on the real clock:
   `m03.p6b.suspended-not-lifted-by-sync` PASS (login AUTH_FAILED,
   sync NOOP, marker + abuse block preserved).
2. `m03.p6b.promoted-l2`: sync returned APPLIED (the sync itself
   verifies by readback); the cell's extra immediate marker read
   raced the registry read path. The marker is independently read
   back PASS in the same phase's later cells
   (`m03.p6b.abuse-preserved-by-sync`,
   `m03.p6b.suspended-marker-and-abuse-preserved`) and in p5
   (`m03.l2-marker-on-server`).
3. `m01.extra-credentials-landed` (phase p10b): creating secondary
   credentials through the admin account patch is not a supported
   path (server-set properties). Credentials were instead created
   through the supported user-side methods in p10c/p10d and every
   sharing assertion PASSes there.

Cell map (final, by requirement):

- M-01 server-side per-account enforcement, all protocols:
  `m01.per-message-20-ok`, `m01.per-message-21-rejected` (465),
  `m01.587-submission-works`, `m01.587-per-message-enforced` (587
  STARTTLS), `m02.mixed.jmap-5-ok`, `m02.mixed.jmap-next-rejected`
  (JMAP forbiddenToSend carrying the tier text),
  `m01.alias-debits-same-account`,
  `m01.main-blocked-after-alias-drain`,
  `m01.app-password-shares-quota`, `m01.api-key-shares-quota`
  (alias, main password, app password and API key all debit ONE
  account quota — no side channel).
- M-02 metering semantics: `m04.l1.drain-20-ok` +
  `m04.l1.next-rejected` (bucket), `m04.l1.hourly-boundary`,
  `m04.l1.hour2-20-ok` (hour window rolls), `m04.l1.day-49-ok`,
  `m04.l1.day-50-ok`, `m04.l1.daily-boundary`,
  `m04.l3.burst-50-ok`, `m04.l3.per-minute-boundary`,
  `m04.l3.refill-20-ok`, `m04.l3.refill-next-rejected` (token
  bucket refills at exactly the sustained rate),
  `m02.mixed.smtp-15-ok` + `m02.mixed.smtp-shares-quota`
  (SMTP+JMAP share one quota), `m04.concurrent.exactly-one-wins`
  (preset 19, four concurrent sends: exactly one accepted — CAS),
  `m02.restart-no-reset` (quota survives a server restart),
  `m02.corrupt-state-fails-closed` (corrupted state row -> 451,
  never unlimited, never silently reset).
- M-03 tier/state consistency: `m03.promote-to-l3`,
  `m03.l3-marker-on-server`, `m03.before-promotion-21-rejected`,
  `m03.promotion-syncs`, `m03.l2-marker-on-server`,
  `m03.after-promotion-21-ok`, `m03.after-promotion-51-rejected`
  (promotion changes real server behavior, both directions of the
  boundary), `m03.abuse-applied`,
  `m03.abuse-send-rejected-not-quota`,
  `m03.abuse-not-lifted-by-sync` (tier sync preserves the ABUSE
  emailSend block and vice versa), `m03.grace-*`,
  `m03.p6b.suspended-*` (lifecycle states survive tier sync),
  `m03.sync-outage-not-done` (sync during server outage ends
  UNKNOWN, no DONE op), `m03.sync-converges-after-recovery`
  (reconcile + later tick -> APPLIED, marker lands),
  `m03.internal-sync-skipped`, `m03.internal-exempt-25-ok`,
  `m03.internal-exempt-30singles-ok` (INTERNAL exemption).
- M-04 no collateral damage: `setup.local-delivery`,
  `setup.local-inbox` (local mail unmetered),
  `m04.inbound-accepted-despite-full-quota`,
  `m04.inbound-delivered` (unauthenticated inbound port-25 mail
  still delivered to an account whose outbound quota is exhausted).

Per-phase raw logs: `logs/driver-<phase>.log`; the consolidated
cell stream is `logs/results.jsonl`.

## End-to-end chain (R1 addendum)

`scripts/e2e.py` re-run once from a clean environment against the
candidate (storefront order -> payment notify idempotency ->
provisioning saga -> real login -> bidirectional mail -> GRACE /
SUSPENDED / renewal restore): 53 PASS, 0 FAIL, exit 0
(`logs/e2e-run.log`).

## Regression (sales backend, final code)

- Python 3.12: 570 passed, 1 failed (`logs/regression-py312.log`).
- Python 3.13: 570 passed, 1 failed (same pre-existing failure;
  `logs/regression-py313.log`).
- The single failure is pre-existing and unrelated:
  `test_sales02_rework_r4::test_m01r1r1_default_entry_uses_real_clock`
  fails identically on the untouched SALES-07 baseline tree
  (time-of-day dependent; MANUAL_REVIEW != SUCCEEDED). Baseline was
  562 tests; the suite is now 571 (9 new R2 tests, all passing).
  Existing assertions updated only where R2 intentionally changed
  behavior: migration list (0033 appended) in four files, and the
  exact permissions-object assertions now include the tier marker
  the accounts legitimately carry.

## Observations (not defects in scope)

- Migrations leave SQLite foreign_keys OFF after 0031 (pre-existing
  status quo the whole suite depends on); 0033 preserves that net
  effect deliberately. Recorded here so DEPLOY planning sees it.
- Account identification note: during the run, the hero account's
  internal id was initially mis-mapped (cap1's row was seeded once
  with a full bucket, then restored byte-identical). All hero cells
  were re-verified against the correct row; the hourly-boundary
  cell's PASS rests on the account's genuine state.
