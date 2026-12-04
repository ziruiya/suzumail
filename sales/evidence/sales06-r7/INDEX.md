# SALES-06 R7 evidence index

Scope: the single residual frozen by the R6 verdict
(SUZUMAIL-SALES06-R6-VERDICT-20261204) —
M09_UNRESOLVED_OPERATION_EXCLUSION (M-09-R1-R1-R1-R1, P1).
Everything below is an independently readable raw artifact; the
review package only indexes and claims.

## tests/

- `pytest-3.13.log` — full backend suite on Python 3.13:
  **460 passed** (R6 baseline 457 + 3 new R7 tests in
  `sales/backend/tests/test_sales06_rework_r7.py`).
- `pytest-3.12.log` — full backend suite on Python 3.12:
  **460 passed**.

## What proves what

- The fix: `sales/backend/sales_api/lifecycle.py`
  `_assert_no_restriction_write_in_flight` — the state set of the
  hold-mutation exclusion widens from RUNNING to
  RUNNING/UNKNOWN/MANUAL, still requiring a committed plan in the
  op's detail. No holds_version change, no M-03 rewrite, no Server
  change, no migration. The two callers' docstrings state the new
  scope.
- New tests: `sales/backend/tests/test_sales06_rework_r7.py` —
  `test_m09_unknown_excludes_hold_mutation_until_convergence`
  (the R6 counterexample on a real GRACE flow: plan committed, op
  UNKNOWN; registration AND release refused with
  RESTRICTION_WRITE_IN_FLIGHT; the ledger — admin_holds and
  holds_version — is byte-identical after the refusals; after
  convergence through the real M-03 path — bound termination
  record + fresh-readback APPLIED resolution — both mutations work
  again), `test_m09_manual_excludes_hold_mutation_until_convergence`
  (same exclusion and recovery with the op in MANUAL),
  `test_m09_unresolved_op_without_plan_does_not_block` (an
  unresolved op that never committed a plan has nothing in flight;
  registration stays open — the plan condition is unchanged).
- Revised test: `sales/backend/tests/test_sales06_rework_r6.py`
  `test_m09_registration_refused_while_write_in_flight` — the tail
  the R6 verdict named (it asserted registration-after-UNKNOWN
  succeeds) is reversed per the R7 scope: UNKNOWN and MANUAL now
  assert refusal for both mutations, and success is asserted only
  after the op converges (DONE). No other pre-existing test was
  changed; no assertion elsewhere was removed or weakened.
- Runbook: `sales/docs/admin-restriction-holds-runbook.md` rule 3
  now states the exclusion lasts for the whole unresolved lifetime
  of a plan-carrying op (RUNNING/UNKNOWN/MANUAL) until safe
  convergence, matching the code.
