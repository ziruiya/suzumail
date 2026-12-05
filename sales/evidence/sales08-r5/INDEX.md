# SALES-08 R5 rework evidence — M-02 residual REFUND_COMMIT_FACT_ATOMIC_ASSERTION

Scope: the single MUSTFIX left open by the SALES-08 R4 supplement
verdict (research/sales08-gpt-verdict-r4-20261205.txt). No other
item was touched; the full matrix was NOT re-run (per verdict:
FULL_MATRIX_RERUN: NOT_REQUIRED).

Candidate: server image `suzumail/stalwart:1.2.0-sales08r6`
(image id `sha256:35eda33c8e5937515c174a1c0350352cc4f8b71d8c4b6026d04b269e3092ad08`),
built FROM `suzumail/stalwart:1.2.0-sales08r5` with only
`/usr/local/bin/stalwart` replaced; binary sha256
`04c7a7c39d425c4a1dbd3ce00ea33b09dbaf7a7c8d3024f6b963322c518e044a`
(read back from inside the image; matches the release build).
Code commits (local tree, branch sales08-r6):
`d0e2180` test-hooks pause inside refund_debit (staging only),
`ce9c01f` the fix. Feature set unchanged: Dockerfile set minus
`enterprise` (`sqlite postgres mysql rocks foundationdb s3 redis
keep azure nats exchange`).

## The fix (ce9c01f, crates/common/src/send_quota.rs only)

`refund_debit()`'s pre-check (`has_commit_fact`) sits outside the
refund transaction — the window Dot identified. Both refund
batches now carry the atomic assertion Dot prescribed:

- normal path: `batch.assert_value(committed_class(account_id,
  queue_id), ())` alongside the state/pending hash assertions;
- cleanup path (state row absent): the same assertion alongside
  the pending hash assertion.

On any refund-batch assertion failure, the code re-reads the
commit fact (`settle_if_now_committed`): present -> settles via
`confirm_debit` (counters are never restored for a committed
debit); store error -> `StoreUnavailable` (fail closed); still
absent -> the CAS loop retries as before. The pre-check fast path
is unchanged.

## Targeted reverse-race test (REQUIRED by the verdict)

Staging (test-hooks builds only; `scripts/orchestrate6.sh`):
A debits and is held 400 s in the debit->queue window (journal
ages past the 300 s in-flight grace). At T0+320 s, B's reconcile
enters `refund_debit` for A, completes the commit-fact pre-check
(absent) and is parked inside `refund_debit` by the new hook
(`SUZU_QUOTA_TEST_PAUSE_IN_REFUND_MS`, one-shot token) before its
refund batch is built. A resumes at ~T0+404 s and queues — the
queue batch commits the queue record + commit fact while the
journal still exists — then A is parked in the after-queue window
(90 s, re-armed one-shot token) before its own confirm. At
~T0+440 s B resumes and runs its refund batch. Store dumps at
E1–E5 stage the window and the outcome (`logs/rev*-dump-E*.txt`).

Control (hooks build of pre-fix code d0e2180, binary sha256
`2220009a3748a2a01f846080b85f5375728c55b6972aba1ae542f7172a972fa7`):
`results6.jsonl` cells `revrc.*` — 5/5 PASS, i.e. the race
reproduced exactly as the verdict describes: B's refund batch
committed after A queued (E4: journal cleared by refund,
day_count=1), and A was accepted (250) and delivered although its
debit had been refunded (E5: day_count=1, only B charged).

Fixed (hooks build of ce9c01f, binary sha256
`137e555cac9f056dcd4424f16d8f72e4ee271d8df70665bfbdc662ca24b3bb23`):
cells `revrf.*` — 6/6 PASS. E3 proves journal + commit fact
coexisted while B was parked in the refund. E4: B's refund batch
failed the commit-fact assertion; B re-read the fact and settled
A via the confirm path — day_count=2 (A + B), A's journal and
fact cleared by confirm, counters NOT restored. E4b: the server
log (`logs/revrf-serverlog-E4.txt`) contains the hooks markers
`suzu-quota-test: refund batch assertion failure ... re-reading
commit fact` and `suzu-quota-test: commit fact present on
re-read; settling as confirmation (account 1 queue
344411253726248960)` — the assertion-failure -> re-read ->
confirm sequence in the server's own log. E5: both messages
delivered, day_count=2, no journal/fact rows left.

## Regression guards

- R4b gapF cells re-run on the new fixed hooks binary
  (`scripts/orchestrate5-r6.sh fixed`, `results5-r6.jsonl`):
  5/5 PASS — the original 300 s counterexample stays closed
  (late queue refused 451, retry charged exactly once).
- Sales backend pytest: py3.12 **576 passed**, py3.13 **576
  passed** (`logs/pytest312-r6.log`, `logs/pytest313-r6.log`) —
  baseline 576 held (backend untouched by this batch).
- Rust unit tests: `cargo test --release -p common send_quota`
  **9 passed / 0 failed** (`logs/cargo-test-r6.log`) — 9/9 held.
- `cargo check` exit 0 for the release feature set and for the
  hooks feature set (`logs/check-r6-release.log`,
  `logs/check-r6-hooks.log`, `logs/check-r6-hooks2.log`).
- Builds: `logs/build-r6-release.log` (release, BUILD_EXIT=0),
  `logs/build-r6-hooks.log` (fixed hooks, BUILD_EXIT=0),
  `logs/build-r6-hooks-ctl.log` (control hooks, BUILD_EXIT=0).

## Files

- `results6.jsonl` — reverse-race cells (control + fixed).
- `results5-r6.jsonl` — gapF regression cells on the new binary.
- `logs/` — orchestration logs, store dumps for every stage of
  both reverse-race runs (`revrc-*`, `revrf-*`), timestamped
  server logs, gapF dumps and logs, build/check/test logs, both
  pytest logs.
- `scripts/` — `orchestrate6.sh` (reverse race),
  `orchestrate5-r6.sh` (gapF rerun), `crash5.py` (driver),
  `seed4.py` (store dump), `probeh.py` (readiness probe).
