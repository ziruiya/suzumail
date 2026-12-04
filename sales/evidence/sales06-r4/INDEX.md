# SALES-06 R4 — Evidence Index

Candidate: this commit (parent = R3 candidate 7955afec).
Scope: ONLY the seven R3 residuals' remaining closing conditions
(M-02 / M-07 stay CLOSED and are untouched). The Stalwart server
binary is unchanged from the R3 candidate image
`suzumail/stalwart:1.2.0-sales06r3`; every R4 change is in the sales
backend (Python) plus one SQLite migration (0023).

How to verify independently: every artifact below is a raw log,
dump, screenshot or page readback committed in this tree — no
summary-only evidence. Test counts were cross-checked two ways
(pytest summary line in the raw logs + per-file reruns).

## Residual → closure → evidence

### M-01 (live evidence: Passkey / pre-existing SMTP session / actual send-receive)
- Code side unchanged in R4 (the gap was evidence, per the verdict).
- `m01-live/live-matrix-r4.log` — 39 cells, 0 FAIL, against a fresh
  candidate instance (harness: `m01-live/live_matrix_r4.py`):
  - Passkey LIVE ceremony (software authenticator, Ed25519,
    fmt=none): registration via `x:Passkey/registrationOptions` +
    `x:Passkey/set`; login via OAuth device flow +
    `authDevicePasskey` — PASS at BASELINE, REJECTED at SUSPENDED
    (freeze marker), PASS again at RESTORED.
  - Pre-existing SMTP submission session authenticated at BASELINE
    cannot send after SUSPENDED — PASS.
  - Actual delivery: submission→inbox and port-25 inbound→inbox
    verified by JMAP readback at BASELINE / GRACE / RESTORED.
  - All 27 R3 matrix cells re-run and PASS (no regression).
- SUSPENDED reception semantics (flagged for judgement):
  `SUSPENDED_PERMISSIONS` includes `emailReceive` by design
  (sales/backend/sales_api/lifecycle.py:26; GRACE disables only
  `emailSend`). The SMTP listener accepts the message, but ingest is
  refused at the delivery gate (Permission::EmailReceive,
  crates/email/src/message/delivery.rs:215) and the message never
  lands — reproduced twice (`m01-live/repro.log`,
  `m01-live/repro_suspended_inbound.py`: SMTP REFUSED={} ,
  MARKER FOUND: False after restore + 150s polling). The matrix
  asserts this designed behaviour; whether accept-then-refuse (vs
  reject at RCPT) is acceptable is left to the reviewer.

### M-03-R1 (MANUAL unique index + evidence-bound release)
- `sales/backend/sales_api/migrations/0023_sales06_r4.sql` rebuilds
  `idx_account_remote_ops_pending` including MANUAL.
- `remote_ops.resolve_manual`: release is bound to the recorded
  executor + execution_epoch and requires structured terminal-state
  evidence with a readback reference; every refusal is audited and
  changes nothing.
- Tests: `tests/test_sales06_rework_r4.py`
  (test_0023_unique_index_covers_manual,
  test_m03_manual_blocks_at_database_level,
  test_m03_resolve_manual_hard_gate,
  test_m03_resolve_manual_applied_converges_done).

### M-04-R1 (deletion unresolved: controlled evidence release)
- `lifecycle.resolve_deletion_case`: same hard-gate pattern
  (operator + executor + epoch + structured evidence), always
  cross-checked against a fresh principal readback; ABSENT confirms
  the deletion through the normal path, PRESENT + termination
  evidence releases the protection so the case can re-execute.
- Tests: test_m04_release_gate_and_reexecution,
  test_m04_absent_evidence_confirms_deletion.

### M-05-R1 (48 live items as independently readable artifacts)
- Re-run against the R4 backend (p0 stack, official binary —
  deletion semantics are server-patch independent):
  `m05-live/runR4-A.log` = Phase A 23 PASS / 0 FAIL (exit 0),
  `m05-live/runR4-B.log` = Phase B 25 PASS / 0 FAIL (exit 0).
  Harness: `m05-live/m05_evidence.py`. Raw JSON-per-assertion logs,
  not summaries.

### M-06-R1 (non-locked renewal separated from public inventory policy)
- `pricing.quote` / `pricing.compute_monthly` gained
  `tenant_renewal=True`: RESERVED / PREMIUM_INQUIRY visibility no
  longer blocks a sitting tenant; manual-price binding and minimum
  terms still apply. Public paths unchanged. Storefront renewal
  display + order creation use the tenant path.
- Tests: test_m06_nonlocked_tenant_renewal_ignores_public_policy,
  test_m06_storefront_renewal_works_for_reserved_address.

### M-08-R1 (payment deadline inherits quote validity; deal bound to original quote)
- Storefront purchase + renewal order creation:
  `payment_deadline = min(checkout TTL, quote.quote_expires_at)`.
- `lifecycle._apply_renewal`: a payment at/after the ORIGINAL
  quote's expiry goes to MANUAL_REVIEW (QUOTE_VALIDITY_CROSSED)
  before any remote write, regardless of lock state.
- Tests: test_m08_renewal_order_deadline_inherits_capped_quote_validity,
  test_m08_payment_after_quote_expiry_goes_manual,
  test_m08_payment_within_quote_validity_applies.

### M-09-R1 (GRACE restore must not clear independent credential expiries)
- Restriction records now track freeze provenance
  (freeze_applied / expiry_before): GRACE targets never write
  credential expiries; a no-freeze restore issues no expiry write
  at all; a SUSPENDED freeze snapshot survives a GRACE transition
  and is restored verbatim; divergence (overlapping admin
  restriction) still routes to MANUAL.
- Tests: test_m09_grace_restore_never_touches_credential_expiry
  (spy asserts ZERO set_credentials_expiry_map calls across the
  GRACE→restore cycle; independent main-credential expiry at +400d
  survives verbatim), test_m09_overlapping_restriction_during_grace_blocks_restore.

### SALES06_UI_REVIEW (five states, real pages)
Screenshots (full page, desktop viewport) + rendered innerText +
the exact API JSON the page rendered, captured with Playwright
(system Chrome) against the R4 backend serving the R4 frontend
build. Drivers: `ui/seed_ui.py`, `ui/shoot_r4.mjs`, `ui/run.log`.
- `ui/ui01-locked.*` — Renew page, ACTIVE price lock: 按锁定价格.
- `ui/ui02-pending-verification.*` — Renew page, lock
  PENDING_VERIFICATION: 锁价待核验，按现行价格续租.
- `ui/ui03-grace-recovery.*` — Renew page in GRACE: 宽限期 notice,
  renewal as the recovery path.
- `ui/ui04-deletion-pending.*` — Renew page, DELETION_PENDING:
  邮箱正在等待删除审批。删除前续租可恢复服务。
- `ui/ui05-crossed-payment-manual.*` — Result page for the M-08
  crossed-quote order (paid_at 03:05 > deadline 03:00,
  fulfillment MANUAL_REVIEW, state provision_failed):
  邮箱暂未开通 / 付款已确认…请勿再次付款 (manual handling copy).
  The ui05 order was produced by the real R4 gate, not by flag
  editing (seed_ui.py asserts the gate outcome).

## Full test suite
- `tests/pytest-py313.log` — 438 passed (py3.13).
- `tests/pytest-py312.log` — 438 passed (py3.12).
- R3 baseline was 425; +13 new R4 tests. Two pre-existing migration
  bookkeeping assertions (test_0021 / test_0022 applied-list
  equality) were extended to include 0023, following the R3
  precedent; no other existing test was modified.
