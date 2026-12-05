# SALES-08 R4 supplement (R5) evidence index — the 300-second in-flight boundary

This directory supplements `sales/evidence/sales08-r4/` (same review
round). It answers the one question Dot left open on the R4 package:

> "What mechanism stops a submission that is still in flight after
> the 300-second grace period from succeeding after reconcile has
> already refunded it?"

## Answer in one paragraph

On the R4 code: **nothing stopped it** — the gap was real, and it is
reproduced live below on the unmodified R4 hooks binary. The R5 fix
adds the missing mechanism inside the queue batch itself: at debit
time the caller reads back the pending-debit journal record and
captures its xxh3 hash; `MessageWrapper::queue` asserts that exact
hash (`AssertValue::Hash` on the journal key) in the same store
batch that writes the queue record and the commit fact. If
reconciliation has already refunded the debit, the journal record is
gone, the assertion fails, the whole batch is rejected, and the
submission is refused with a retryable SMTP 451 — a refunded debit
can no longer turn into a sent message. The sender's fresh retry is
debited and delivered normally.

## Candidate

- Code: commit `29b782c` (parent `9f911ad`, the R4 evidence commit;
  code parent line `36152f1`). Diff of the three touched files:
  `logs/code-diff-r5.patch`.
  - `crates/common/src/send_quota.rs`: new `journal_hash()`; 
    `pending_class` made public.
  - `crates/smtp/src/inbound/data.rs`: after a successful debit,
    capture the journal hash; if it cannot be read back, refund and
    reject 451 (fail closed, never queue unasserted). Test-hooks
    pause gained a one-shot token file (test builds only).
  - `crates/smtp/src/queue/spool.rs`: `QueueParams::suzu_quota_commit`
    now carries `(account_id, journal_hash)`; `queue()` asserts the
    journal hash in the queue batch before writing the commit fact.
- Server image: `suzumail/stalwart:1.2.0-sales08r5`
  (image id `sha256:7048a7b6e8c2...`), binary sha256
  `e53679a016e467ad25eb431eeb40c633d7cff389b26011d26fec004980b5a9e8`,
  built FROM `suzumail/stalwart:1.2.0-sales08r4` with only
  `/usr/local/bin/stalwart` replaced; hash read back inside the
  image and matching. Feature set unchanged (Dockerfile set minus
  `enterprise`).
- Live cells ran on test-hooks builds of the respective sources
  (identical except the `suzu-quota-test-hooks` feature):
  control = the R4 hooks binary `3387033f...` (the same binary that
  produced the R4 evidence), fixed = the R5 hooks binary
  `0b58e6fdb0db82f5f7f9a7f881f65d5a5208ca2940934ce9e985d1b81db7b35e`.
- `cargo check` full package exit 0 (`logs/check-r5.log`); Rust
  unit tests `send_quota` 9/9 (`logs/cargo-test-r5.log`); release
  and hooks builds exit 0 (`logs/build-r5.log`,
  `logs/build-hooks-r5.log`).
- Sales-side regression (backend unchanged by this supplement):
  py3.12 **576 passed** (`logs/pytest312-r5.log`), py3.13
  **576 passed** (`logs/pytest313-r5.log`) — baseline held.

## The cell (scripts/orchestrate5.sh, driver scripts/crash5.py)

One scenario, run twice (results: `logs/results5.jsonl`):

Submission A (account crash1, 1 external + 1 local recipient) is
held in the debit → queue window for 330 s by the test-hooks pause.
At T0+315 s, submission B (same account) runs its pre-debit
`reconcile_pending`: A's journal entry is older than the 300 s
grace and has no commit fact, so reconcile refunds it while A is
still executing. A then resumes and attempts to queue.

### Control — R4 code (cells gapC.*): the gap, reproduced

| cell | result | evidence |
|---|---|---|
| gapC.e1.a-inflight-journaled | PASS | A debited + journaled, no commit fact, day_count=1 (`logs/gapC-dump-E1.txt`) |
| gapC.e2.refunded-while-inflight | PASS | A's pending key gone after B's reconcile; day_count=1 (B only); B's journal pending (`logs/gapC-dump-E2.txt`) |
| gapC.e3.gap-reproduced | PASS | A resumed, was **accepted (250) and delivered** to the local mailbox after the refund — refunded-and-sent |
| gapC.e4.two-sent-one-charged | PASS | Final: A and B both accepted and delivered, day_count=1 (only B charged), no journal rows (`logs/gapC-dump-E4.txt`) |

### Fixed — R5 code (cells gapF.*): the boundary, closed

| cell | result | evidence |
|---|---|---|
| gapF.e1.a-inflight-journaled | PASS | Same precondition as control (`logs/gapF-dump-E1.txt`) |
| gapF.e2.refunded-while-inflight | PASS | Same refund while A in flight; day_count=1 (B only) (`logs/gapF-dump-E2.txt`) |
| gapF.e3.late-queue-refused | PASS | A's queue batch failed the journal assertion → **SMTP 451** "Unable to accept message at this time", message **not delivered**, refund stands |
| gapF.e3b.state-clean-after-refusal | PASS | day_count=1 (B only), no pending journal, no commit fact (`logs/gapF-dump-E3.txt`) |
| gapF.e4.retry-charged-once | PASS | Fresh retry of A: accepted (250), delivered, charged exactly once — day_count=2 (B + retry), no journal rows (`logs/gapF-dump-E4.txt`) |

## Transparency notes

- The first control attempt (kept as
  `logs/results5-run1-control.jsonl`) was invalidated by the driver
  itself: crash4.py's 120 s SMTP client timeout disconnected both
  senders mid-pause, collapsing the orchestration timeline. The
  driver was re-issued as crash5.py with a 900 s client timeout and
  wall-clock-gated result reads; the rerun above is the valid one.
  In that first run the refund half (e1/e2) already behaved exactly
  as in the valid rerun.
- In the fixed run, only A pauses: the R5 hooks build's pause reads
  a one-shot token file (`SUZU_QUOTA_TEST_PAUSE_ONCE_FILE`), consumed
  by the first caller, so B proceeds immediately. This is a
  test-harness affordance in the `suzu-quota-test-hooks` feature
  only; the release candidate contains no pause code, as before.
- No full-matrix rerun was performed, per Dot's instruction; M-03 /
  M-04 stand on the R4 package as assessed. Production Sakura:
  zero changes.
