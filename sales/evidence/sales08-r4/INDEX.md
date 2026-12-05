# SALES-08 R4 evidence index

Candidate: server image `suzumail/stalwart:1.2.0-sales08r4`
(image id `sha256:aeaff35a5f023bc464f1e91d3f1c04b39f7a1ec64380309aa8cde0babc362d41`),
binary sha256 `0f4d60b084d257c1bd2b509cda918e8326ffb198194126a3d0eceb20cddc3ce8`,
built FROM `suzumail/stalwart:1.2.0-sales08r3` with only
`/usr/local/bin/stalwart` replaced (same construction as R2/R3;
the hash was read back from inside the image and matches).
Code candidate: commit `36152f1` (parent `8ed1d95`), this evidence
commit on top. Feature set unchanged: Dockerfile set minus
`enterprise` (`sqlite postgres mysql rocks foundationdb s3 redis
keep azure nats exchange`).
Crash/in-flight cases ran on a separate test-hooks build of the
same source (binary sha256
`3387033f1b4175c75ec69633ff403e1b2ec292e7f3816bca289bd1c90877fc05`),
identical except the `suzu-quota-test-hooks` cargo feature adds
env-controlled pauses inside the submission path. The shipped
candidate was built without that feature.
Sales-side regression: py3.12 and py3.13 each **576 passed /
0 failed** (baseline 575 + 1 new R4 test;
`logs/pytest312-r4.log`, `logs/pytest313-r4.log`).
Rust unit tests: `send_quota` module **9 passed / 0 failed**
(`logs/cargo-test-r4-full.log`); full-package `cargo check`
exit 0 (`logs/check-r4.log`).

## M-02 (settlement must use a persistent commit fact) — CLOSED by this batch

Design (code commit `36152f1`):

- The queue layer writes the commit fact
  `suzu-send-quota:committed:{account}:{queue_id}` (magic `SQC1` +
  timestamp) **in the same store batch as the queue record**
  (`MessageWrapper::queue` in `crates/smtp/src/queue/spool.rs`,
  fed by `QueueParams::suzu_quota_commit`, set only by the metered
  submission path in `crates/smtp/src/inbound/data.rs`). The fact
  exists if and only if the message was queued, and it is not
  deleted when the queue record is deleted after delivery.
- `reconcile_pending` (`crates/common/src/send_quota.rs`) no
  longer consults queue presence at all: commit fact present ->
  confirm; absent -> refund only when the entry cannot still be
  in flight. The pending journal is now v2 (`SQJ2`) and carries
  `created_ts`; entries journaled by the current process within
  the 300 s in-flight grace window are skipped
  (`skipped_inflight`), entries from a previous process or older
  than the grace window settle immediately.
- `refund_debit` hard invariant: if the commit fact exists it
  settles as a confirmation — a committed debit is never refunded,
  whatever path reaches the refund entry point.
- `confirm_debit` clears journal and commit fact in one batch.

Live settlement classes (`results-hooks.jsonl`, dumps in `logs/`):

- **Never committed** (kill -9 after debit, before queue):
  cells `m02.a.*` (4/4 PASS). Journal v2 present pre-kill, no
  commit fact; after restart the next submission's reconcile
  refunded it — `day_count=1` (only the reconciling submission).
- **Committed, delivered + dequeued** (kill -9 after queue commit,
  before confirm; message delivers and the queue record is gone
  before reconcile): cells `m02.b.*` (3/3 PASS). Pre-kill dump
  shows journal **and** commit fact; reconcile confirmed via the
  fact — `day_count=3`, the delivered debit was **not** refunded.
  This is the exact counter-example recorded in the R3 evidence
  (Case B final run: delivered, yet refunded to `day_count=1`);
  under the R4 assertion rule that outcome is a hard FAIL, and it
  did not occur.
- **Committed, still in queue** (kill -9 after queue commit;
  delivery deferred by a 1-byte peer quota so the message is
  still queued at reconcile time): cells `m02.b2.*` (4/4 PASS).
  Confirmed via the fact while still queued (`day_count=5`
  cumulative); after the peer quota was restored the message
  delivered (~88 s), proving it had been queued all along.
- **In-flight protection** (no kill; submission A paused after
  debit while submission B's reconcile pass runs): cells
  `m02.d.*` (4/4 PASS, final rerun). Mid-flight dump: both
  journals present, 0 commit facts, `day_count=2` — B's reconcile
  settled nothing and refunded nothing; after the pauses lapsed
  both submissions queued and confirmed normally.
  Harness note: the first two D runs recorded
  `m02.d.inflight-not-settled` as FAIL because the orchestrator's
  row counter also matched the key lines of the dump (each journal
  prints two lines containing `pending:`). The dumps of all three
  runs (`logs/hooks-dump-D-mid.txt` is the final rerun's) show the
  identical, correct store state; with the counter fixed the cell
  passes. Recorded here rather than silently rerun.

## M-03 (TIER_SYNC post-readback lease recheck) — tail only

One addition in `sales/backend/sales_api/sending_tier.py`
(`sync_account_tier`, APPLIED path): after the readback verifies,
execution ownership is re-checked once more
(`remote_ops.owns(...)` on the real-elapsed tick) before the op is
written DONE; losing it raises `LostExecution` (WAIT, op stays
RUNNING). Nothing else in M-03 was touched — the R3 resolution
branches, reconcile and real-elapsed lease logic stand as signed.
The `resolve_remote_op` manual-adjudication path has no executor
lease (the op is parked in MANUAL and the operator is the
authority), so it is out of this item's scope.

Unit evidence: `sales/backend/tests/test_sales08_r4.py` —
readback stretched past the lease (1 s lease, 1.3 s readback)
returns WAIT and leaves the op RUNNING, then reconcile +
APPLIED resolution converge it to DONE. The same test **fails on
the R3 code** (sync returns APPLIED and closes the op), verified
by running it against the R3 tree. All 4 R3 M-03 tests still pass.

## M-04 (re-verification scope, per verdict) — re-verified only

Per the R3 verdict, only the following were re-run; the rest of
the R3 matrix stands as accepted and was not re-run:

- The three settlement classes above (in-queue / dequeued /
  never-committed) plus the in-flight protection case.
- Promotion marker readback (`results-main.jsonl`, main stack on
  the shipped R4 binary + R4 sales backend, matrix3 phase `p6c`):
  cell `m03.p6b.promoted-l2` PASS with
  `marker_visible_after=1.5s`. As the verdict prescribes, this is
  recorded as **eventual-visibility evidence**: the marker became
  visible ~1.5 s after the sync returned APPLIED; it is **not**
  claimed as an instant readback. The remaining p6c cells
  (abuse-preserved, suspended-reached, suspended-not-lifted,
  marker-and-abuse-preserved) also PASS.

## Files

- `results-hooks.jsonl` — settlement-class cells (hooks build).
- `results-main.jsonl` — main-stack cells incl. p6c (candidate).
- `logs/` — orchestration and driver logs, store dumps for every
  case (`hooks-dump-*.txt`), build logs (`build-r4.log`,
  `build-hooks-r4.log`), `check-r4.log`, `cargo-test-r4-full.log`,
  both pytest logs.
- `scripts/` — `orchestrate4.sh`, `seed4.py` (store dump tool),
  `crash4.py` (crash driver, incl. `setpeerquota`),
  `matrix3.py` / `app_runner.py` / `probe.py` / `probeh.py`
  (main-stack drivers, unchanged from R3 except host names).

## Supplement (R5): the 300-second in-flight boundary

Dots residual M-02 question on this package — a submission still

## Supplement (R5): the 300-second in-flight boundary

Dot's residual M-02 question on this package — a submission still
in flight past the 300 s grace, refunded by reconcile, then
succeeding anyway — is answered in `sales/evidence/sales08-r4b/`:
the gap was real on this R4 code (reproduced live), and is closed
by code commit `29b782c` / image
`suzumail/stalwart:1.2.0-sales08r5` (journal-hash assertion inside
the queue batch). See `sales/evidence/sales08-r4b/INDEX.md` for the
full mapping.
