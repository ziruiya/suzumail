# SALES-08 R3 evidence index

Candidate: server image `suzumail/stalwart:1.2.0-sales08r3`
(image id `sha256:83fc0f0067791384526df458b970bdca5b1e0061493a0ac5a7d6ee74759124c1`),
binary sha256 `e8bbdb319329d2f954d119d1a43ad3fa74dc17a3184878617ba7d24eefa325e8`,
built FROM `suzumail/stalwart:1.2.0-sales06r3` with only
`/usr/local/bin/stalwart` replaced (same construction as R2).
Feature set: Dockerfile set minus `enterprise` (the SEL files are
not in this tree): `sqlite postgres mysql rocks foundationdb s3
redis keep azure nats exchange`. The binary was built from the R3
code commit; the only later change is a unit-test correction
(test module only, not compiled into the release binary).
Crash/queue-failure cases ran on a separate test-hooks build of
the same source (binary sha256
`943705c2f6e52f5dc53973620ae2cbfb0aacd7dca12d6a2039ad5d48175a6a99`),
identical except the `suzu-quota-test-hooks` cargo feature adds
two env-controlled pauses inside the submission path. The shipped
candidate was built without that feature.

## M-01 (tier resolves from the account on every credential)

- `results-main.jsonl`: cells `m01.q1.*` (6/6 PASS on the
  candidate): promotion to L2; restricted AppPassword created via
  `x:AppPassword/set` with a Disable scope on `suzuTierL2`
  (server-generated `app_...` token, permissions in Map form);
  landing verified by readback; main password admitted 21
  recipients; the restricted credential also admitted 21; both
  filled the SAME ledger to the joint L2 hourly cap (50); the
  next send was rejected with the L2 hourly text.
- `results-contrast-r2.jsonl`: the identical phase on the R2
  binary (`suzumail/stalwart:1.2.0-sales08r2`): the restricted
  credential was rejected `552 ... tier L1 per-message cap` —
  the exact divergence the R2 verdict described.
- Driver logs: `logs/driver-q1.log`, `logs/driver-contrast-q1.log`.

## M-02 (debit/queue atomicity; windows never roll back)

- Crash after debit, before queue (kill -9 in the after-debit
  pause): `results-hooks.jsonl` cells `m02.crash-a.*` (4/4 PASS);
  state dumps `logs/hooks-dump-A-*.txt`; sends in
  `logs/crash3.log` / `logs/orchestrate3.log`.
- Crash after queue commit, before confirm: cells
  `m02.crash-b.*` (3/3 PASS). Both reconcile branches observed
  live across two runs (confirm when the queue row is still
  present: day_count=2, `logs/hooks-dump-B-post-reconcile.txt`;
  refund when delivery already dequeued it: day_count=1,
  `logs/hooks-dump-B3-post-reconcile.txt`), and the message is
  in the local mailbox after restart (JMAP readback).
- Synchronous queue failure: cells `m02.queue-failure.*`
  (PASS). Deterministic setup in `scripts/hooks-c7.sh`: store on
  a 128MB loop ext4, clean restart (WAL checkpointed), device
  filled to 1MB headroom, 39MB incompressible message.
  `logs/hooks-dump-C7-after-failure.txt` shows the debit of 5
  landed (day_count=5) AND the pending journal persisted while
  the device was full; after freeing space the next submission
  reconciled the refund and the full burst of 20 was available;
  the 21st recipient was rejected per-minute.
  Earlier failed attempts (tmpfs WAL slack, tmpfs wiped by a
  container stop, root bypassing chmod) are documented in the
  worklog; the scripts `hooks-final.sh`/`hooks-c6.sh` are kept
  for the record.
- Old clock values never reset stored windows: unit test
  `old_clock_never_resets_windows` (full log
  `logs/cargo-test-full.log`) + live cells `m02.old-clock.*`
  in `results-main.jsonl` (future-seeded windows charged, not
  reset). Note: the unit test initially contained a
  timestamp-arithmetic error in the TEST itself (incoherent
  day/hour indexes); the first full-log capture exposed it and
  it was fixed in a follow-up commit — production code was not
  changed by that fix.
- Cross-window concurrency: see M-04.

## M-03 (TIER_SYNC manual resolution; real-time lease)

- Sales-side unit evidence only (no live server needed):
  `sales/backend/tests/test_sales08_r3.py`, 4 tests covering
  (1) write landed / response lost -> MANUAL -> APPLIED -> DONE;
  (2) write never landed -> NOT_APPLIED -> FAILED; (3) remote in
  neither state -> both terminals rejected
  REMOTE_RESULT_MISMATCH, record unconsumed; (4) lease expiring
  during the remote call (1s lease, 1.3s call) -> sync returns
  WAIT without closing the op -> MANUAL -> APPLIED -> DONE.
- Full-suite regression: `logs/regression-py313-r3.log` and
  `logs/regression-py312-r3.log` — 575 passed / 0 failed on both
  Python 3.12 and 3.13 (baseline was 570 passed + 1 pre-existing
  failure; +4 new tests, and the pre-existing failure fixed —
  see the submission text for its root cause).
- The R2 readback-race cell, rerun equivalently: phase `p6c` in
  `results-conc.jsonl` (5/5 PASS). The marker was visible 0.5s
  after sync returned APPLIED; the cell polls the readback for
  up to 15s and records the lag. The two earlier attempts are
  in `results-main.jsonl` and `results-rerun.jsonl`
  (`m03.p6b.promoted-l2` FAIL with the marker present in the
  same run's later cells).

## M-04 (matrix gaps)

- L2 complete boundaries: `results-main.jsonl` cells
  `m04.l2.*` (8/8 PASS: last-admitted/next-rejected at
  day=199/hour=49, isolated daily at 200, isolated hourly at
  50, empty-bucket per-minute rejection, one-token refill
  admission after ~7s, burst 50 admitted / 51st rejected).
- L3 complete boundaries: cells `m04.l3.*` (4/4 PASS:
  day=499/hour=99 edge, isolated daily at 500, hourly at 100).
- Parallel-account isolation: `results-conc.jsonl` cells
  `m04.isolation.*` (2/2 PASS) — sends ran from separate source
  containers (the server tarpits a single hammering source IP;
  see the note below), each account admitted exactly its own
  burst of 20 while the other drained concurrently.
- Cross-window concurrency: cell
  `m04.cross-window.exact-burst-admitted` in
  `results-conc.jsonl`, backed by the verbose probe
  `q4e-probe-sends.txt` (per-send log): 52 admissions + 8
  quota rejections of 60 parallel sends against a stale-hour
  seed (hour_count=999); post-run ledger day_count=52,
  hour_count=52 (`logs/dump-probe-after.txt`) — 50 seeded
  bucket tokens + exactly 2 refilled during the 8.2s window
  (L3 sustained 20/min); the stale 999 did not leak and the
  CAS did not over-admit. An earlier tally-only aggregate read
  54 and was superseded by this per-send probe.
- Real crash recovery: see M-02.
- Full e2e chain on the candidate binary: `logs/driver-e2e-final.log`
  — 55 cells, 0 FAIL (run immediately after provisioning, the
  same ordering as R2; when run after extra test accounts were
  provisioned, order creation correctly failed closed with
  CAPACITY against the harness's fake 200GB disk — see
  `logs/driver-rerun-e2e3.log`).

## Environment note (applies to q4d/q4e design)

Rapid connection bursts from a single source IP are tarpitted
by the server's anti-abuse protections (greeting timeouts after
~5 rapid connections, worsening with volume — the same
mechanism that once banned the production proxy IP). The
concurrency phases therefore send from multiple source
containers with light pacing; the quota contention under test
is server-side and unaffected. Probe logs:
`logs/driver-q4d.log`, `logs/driver-q4e.log` (single-source
attempts), `scripts/connprobe.py` was run ad hoc (not kept).

## Files

- `results-main.jsonl` — main matrix run on the candidate
  (44 cells; setup, 587, q1, L2/L3 boundaries, old-clock).
- `results-contrast-r2.jsonl` — q1 contrast on the R2 binary.
- `results-conc.jsonl` — p6c + distributed q4d/q4e run.
- `results-hooks.jsonl` — crash + queue-failure cells
  (reconstructed from the per-run readbacks; the raw dumps and
  send logs below independently show every asserted fact).
- `results-rerun.jsonl` — the intermediate rerun (kept for the
  record; its p6b/q4d/q4e/e2e failures are analyzed in the
  worklog and superseded by the runs above).
- `q4e-probe-sends.txt` — per-send verbose log of the
  cross-window probe.
- `logs/` — driver phase logs, orchestration logs, seed/state
  dumps, build logs (`build-r3.log`, `build-hooks.log`), cargo
  check/test logs, both regression logs.
- `scripts/` — the exact harness used (matrix3.py, crash3.py,
  minisend.py, minisendv.py, seed3.py, seedh.py, orchestrate3.sh,
  hooks-final.sh, hooks-c6.sh, hooks-c7.sh, concurrency3.sh,
  rerun3.sh, contrast3.sh, q4eprobe.sh).
