# SALES-07 R3 Evidence Index

Batch: SALES-07 R3 rework (R2 verdict residuals M-01..M-06 + D6).
Baseline: 4c01d5e2 (GitHub) / local tree parent 390ae3f (tree-identical).

## Files

- pytest-py313-full.log — full suite, Python 3.13: 553 passed, 0 failed.
- pytest-py312-full.log — full suite, Python 3.12: 553 passed, 0 failed.
- ../sales07-r2/d6-test-diff-20261204.md — D6 original test-diff memo,
  filed in-repo this batch (sha256
  5435505d703791fd0e13248937b7b060aad184dd7b277f9809e0a8f2153ac809);
  in R2 it existed only on the reviewer-inaccessible VM, causing the
  D6 404.

## Targeted tests

tests/test_sales07_r3.py (19 tests) maps 1:1 to the six residual
groups; see the review package for the per-item mapping.
