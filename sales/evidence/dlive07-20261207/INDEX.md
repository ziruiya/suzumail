# D-LIVE-07 lock regeneration record (2026-12-07)

## Why

Production image `suzumail/sales:1.0.0-r10` lacked the `python-multipart`
package. In `sales_api.app._cilipay_notify`, the POST-form branch calls
`await request.form()`; without python-multipart Starlette raises, the
exception was swallowed by the fallback path and the request returned
"fail" without ever entering `handle_notify` and without recording a
payment event. GET notifications were unaffected. GPT graded this
P1 (D-LIVE-07, POST_FORM_NOTIFY_UNREACHABLE) and authorized a minimal
rework: add python-multipart to the locked dependencies and the
production image build system. No business code changes.

## What changed

- `sales/deploy/requirements.lock`: exactly **+1 package line**
  (`python-multipart==0.0.34`, inserted in sorted position). Header
  comment extended with this note. No other package line changed.
- Nothing else. `sales/backend/pyproject.toml` intentionally not
  touched in this batch (frozen scope); the lock header records that
  a future full regeneration from the pyproject ranges must add
  python-multipart to the install set.

## How the version was resolved

Inside the pinned base image
`python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`
(the same image the Dockerfile builds from), on UMIDORI:

```sh
pip install --no-cache-dir -r requirements.lock   # the pre-change lock
pip install --no-cache-dir python-multipart
pip freeze
```

`pip freeze` output diffed against the pre-change lock (both sorted):
exactly one added line, `python-multipart==0.0.34`. python-multipart
has no transitive dependencies, so no other line moved.
Raw diff: `logs/freeze-diff.txt`.

## Verification

Performed against the newly built image `suzumail/sales:1.0.0-r11`
(APP and WORKER run the identical image):

- Correctly signed POST form notify -> APPLIED
- Same POST replayed -> DUPLICATE
- Bad-signature POST -> rejected, no paid state created
- GET notify path -> unchanged behaviour
- Full backend regression suite -> no regression vs the 641 baseline

(Commands and outputs recorded in the batch work log,
research/dlive07-fix-log-20261207.md.)
