# SALES-06 R5 evidence index

Candidate: see the commit that adds this tree (parent = R4 candidate
9cfef667). Scope: exactly the five residuals of the R4 verdict
(sales06-gpt-verdict-r4-20261204.txt). Maker-side raw artifacts only;
conclusions live in the review package, not here.

## tests/

- `pytest-3.13.log` / `pytest-3.12.log` — full backend suite,
  449 passed in each environment (R4 baseline 438 + 11 new R5 tests
  in `tests/test_sales06_rework_r5.py`; R2/R3/R4 migration ledgers
  extended by 0024; the R2 READY-convergence test and the R4 M-03 /
  M-04 tests rewritten to the R5 evidence discipline).

## m01-live/ (M-01 residual: SUSPENDED inbound failure semantics)

- `dsn_probe.py` — provisions two real accounts through the sales
  flow against a fresh candidate-server instance (image
  suzumail/stalwart:1.2.0-sales06r3, recovery-admin bootstrap),
  drives the target to SUSPENDED via the sales lifecycle, sends
  from a LOCAL sender via port 25 and the submission listener, and
  polls the sender mailbox for a DSN.
- `probe1.log` — run transcript: SMTP accepted both arms
  (sendmail refused={}), DSN "Failed to deliver message" arrived.
- `dsn_probe2.py` + `probe2.log` — submission arm via the working
  implicit-TLS listener (465; the fresh bootstrap instance's 587
  STARTTLS listener does not complete a handshake — default TLS
  config of a bare bootstrap, unrelated to delivery semantics),
  raw DSN capture, then a real renewal restoring the target:
  target inbox EMPTY afterwards (neither marker ingested).
- `dsn-raw.eml` — the full DSN: multipart/report with a
  message/delivery-status part, Action: failed, Status: 5.5.0,
  Diagnostic-Code quoting "This account is not authorized to
  receive email."
- `README.md` — method and findings summary.

## ui/ (UI review residuals)

Seed/shoot scripts plus, for each state, the full-page PNG, the
page innerText, the renewal API JSON, and a machine-readable
layout manifest (element bounding boxes + disabled flags) so the
PNG claims can be verified without trusting the maker.

- `r5ui01-deletion-executing` / `r5ui02-deletion-unknown` /
  `r5ui03-deletion-manual` — deletion case in flight: block notice
  rendered; every term button and the pay button disabled=true in
  the layout manifest; API deletion_blocked=true with the state.
- `r5ui04-suspended-restore-start` — SUSPENDED renewal page shows
  the expected restore start （预计恢复起算 + JST timestamp);
  API restore_starts_jst matches; payment stays enabled.
