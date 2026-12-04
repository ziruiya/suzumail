# SALES-06 R6 evidence index

Scope: the two residuals frozen by the R5 verdict
(SUZUMAIL-SALES06-R5-VERDICT-20261204) — M-03-R1-R1-R1-R1 (P0) and
M-09-R1-R1-R1-R1 (P1). Everything below is an independently readable
raw artifact; the review package only indexes and claims.

## tests/

- `pytest-3.13.log` — full backend suite on Python 3.13:
  **457 passed** (R5 baseline 449 + 8 new R6 tests in
  `sales/backend/tests/test_sales06_rework_r6.py`).
- `pytest-3.12.log` — full backend suite on Python 3.12:
  **457 passed**.

## What proves what

- M-03 dual verification: `test_sales06_rework_r6.py` —
  `test_m03_counterexample_applied_claim_rejected_record_survives`
  (the R5 counterexample verbatim: valid termination record, write
  never landed, APPLIED rejected REMOTE_RESULT_MISMATCH, record
  unconsumed, no business convergence; the same record then carries
  a truthful NOT_APPLIED), `test_m03_applied_binds_verified_remote_evidence`
  (APPLIED verified against the fresh readback; the verified
  permissions projection + credential fingerprint are bound into
  `manual_resolution.remote_verification`),
  `test_m03_not_applied_rejected_when_write_actually_landed`,
  `test_m03_readback_unavailable_rejected_record_survives`.
  Implementation: `sales/backend/sales_api/lifecycle.py`
  `resolve_remote_op` (signature now mirrors `resolve_deletion_case`:
  `(conn, client, op_id, ...)`; verification runs after the
  convergence-context checks and before
  `consume_op_termination_record`). The only changes to existing
  tests are the added `client` argument at the 14 pre-existing
  `resolve_remote_op` call sites (test_sales06_r2.py ×1,
  test_sales06_rework_r4.py ×9, test_sales06_rework_r5.py ×4) — no
  assertion was changed or removed.
- M-09(A) mandatory registration: `sales/docs/admin-restriction-holds-runbook.md`
  (the controlled ops procedure the R5 verdict accepted), plus the
  in-flight refusal in code —
  `test_m09_registration_refused_while_write_in_flight`.
- M-09(B) race closure: ledger `holds_version` (no schema migration;
  the version lives inside the restriction ledger JSON) —
  `test_m09_holds_version_bookkeeping`,
  `test_m09_hold_registered_after_plan_aborts_restore_write`
  (the R5 timing reproduced deterministically: hold registered
  after planning, before the write → write aborted, op MANUAL with
  reason ADMIN_HOLD_CHANGED_DURING_EXECUTION, remote untouched;
  after a dual-verified NOT_APPLIED resolution the re-drive plans
  with the hold and the held permission survives the restore),
  `test_m09_hold_released_after_plan_aborts_restore_write`
  (the symmetric release direction).

No server binary change, no migration, no frontend change in R6.
