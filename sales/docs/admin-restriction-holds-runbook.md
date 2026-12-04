# Controlled Ops Procedure: Administrator Restriction Holds

Status: MANDATORY for every administrator restriction change on a
sales-managed mail account. Established by SALES-06 R6
(M-09-R1-R1-R1-R1(A)): the review accepted mandatory registration
through this procedure in place of a permission-management system.

## Why this procedure exists

The lifecycle (expiry, grace, suspension, renewal) automatically
applies and lifts account restrictions. It can only preserve an
administrator's independent restriction if it knows the restriction
is the administrator's. Provenance lives in ONE place: the sales
restriction ledger (`account_lifecycle_restrictions`, field
`admin_holds`).

An administrator who changes a restriction directly in Stalwart
Admin WITHOUT registering it first creates state the lifecycle
cannot attribute: a later restore may lift the administrator's
restriction as if it were lifecycle-owned (the R3 counterexample —
lifecycle and administrator disable the same permission, the remote
disabled set never visibly changes, the restore lifts it). The
remote-state fingerprint is a safety net that parks such accounts
in MANUAL for operator review; it is NOT a substitute for
registration.

## The rules

1. **Register before you change.** Before disabling (or keeping
   disabled) any permission on a sales-managed account in Stalwart
   Admin, register the hold in the sales ledger:
   `lifecycle.add_admin_restriction_hold(conn, account_id, permission, actor=<you>, now=...)`.
   Only then make the Admin change.
2. **Release through the ledger.** To lift an administrator
   restriction, FIRST release the hold
   (`lifecycle.release_admin_restriction_hold(...)`), then make the
   Admin change (or let the next lifecycle restore lift it if the
   lifecycle also owns it). Never lift it in Admin while the hold
   still stands.
3. **In-flight refusal is normal.** Registration and release are
   refused with `RESTRICTION_WRITE_IN_FLIGHT` while a restriction
   operation with a committed plan is unresolved for the account:
   RUNNING (a write is executing), and equally UNKNOWN or MANUAL —
   an unresolved operation does not prove its remote write
   terminated, so the exclusion lasts until the operation safely
   converges (it completes, or is resolved with termination
   evidence and a fresh readback). Wait for the operation to settle
   (RUNNING leases are 300 seconds; UNKNOWN/MANUAL first need an
   operator resolution) and retry. Do not work around the refusal by
   editing the ledger or the database directly — a hold that lands
   between planning and writing aborts the write by design
   (holds_version check; the op parks in MANUAL with reason
   `ADMIN_HOLD_CHANGED_DURING_EXECUTION` and is re-driven from the
   fresh ledger).
4. **The freeze marker is lifecycle state.** The main credential's
   `expiresAt` is the lifecycle freeze marker (M-01). Administrators
   must not set or clear it directly in Admin. If an account needs an
   independent credential expiry, register the intent with the
   operations lead instead; expect the account to route to MANUAL
   (fingerprint divergence) until an operator resolves it.
5. **Every registration is audited.** Registrations and releases
   write `ADMIN_RESTRICTION_HOLD_ADDED` / `ADMIN_RESTRICTION_HOLD_RELEASED`
   audit events with the actor identity. Use your real operator
   identity as `actor`; anonymous or shared identities are not
   acceptable.

## Procedure (checklist)

To impose an independent restriction:

1. Identify the account and the permission.
2. Register the hold (rule 1). On `RESTRICTION_WRITE_IN_FLIGHT`,
   wait and retry (rule 3).
3. Apply the change in Stalwart Admin.
4. Read the account back and confirm the restriction is in effect.

To lift an independent restriction:

1. Release the hold in the ledger (rule 2).
2. Apply the change in Stalwart Admin (skip if the lifecycle owns
   the restriction too and a restore is already scheduled — the
   restore will lift it once the hold is gone).
3. Read the account back and confirm.

## What happens if this procedure is not followed

The unregistered change is unattributable. On the next restore the
account either loses the administrator's restriction silently, or —
when the state fingerprint catches a divergence — parks in MANUAL
with every restriction preserved until an operator resolves it.
Both outcomes are treated as procedure violations, not product
defects.
