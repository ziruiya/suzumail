/*
 * SPDX-FileCopyrightText: 2020 Stalwart Labs LLC <hello@stalw.art>
 *
 * SPDX-License-Identifier: AGPL-3.0-only OR LicenseRef-SEL
 */

//! SuzuMail SALES-08 R2 (defect D-1): server-side per-account sending
//! quotas implementing the frozen cold-start tiers (sales contract
//! section H / SPEC M-12). Until this module existed, the tiers were
//! sales-plane bookkeeping only and the server accepted any volume
//! from any authenticated account.
//!
//! Semantics (frozen by the contract, do not change here):
//! - Metering unit is the *external* envelope recipient. Local-domain
//!   recipients are not metered (M-12).
//! - Four limits apply simultaneously; the first one hit rejects the
//!   submission: per-day and per-hour fixed UTC windows, a per-message
//!   recipient cap, and a per-minute token bucket (sustained refill,
//!   burst capacity) as decided for M-12.
//! - A submission is metered exactly once, atomically, at the
//!   acceptance decision point (SMTP DATA/BDAT completion and JMAP
//!   EmailSubmission creation share that point). Queue delivery
//!   retries are never re-metered; rejected submissions meter
//!   nothing.
//! - Counters live in the data store and survive restarts. Any store
//!   read/write failure rejects the submission (fail-closed): the
//!   quota path must never degrade into unlimited sending.
//!
//! SALES-08 R3 (M-02): the debit is *recoverable*. The debit write
//! and a pending-debit journal record (keyed by the queue id the
//! caller is about to use) commit in the same store batch. The
//! caller then either confirms the debit once the message is queued
//! (journal record deleted) or refunds it when queueing fails
//! (counters restored under CAS, journal record deleted in the same
//! batch). If the process crashes between debit and queueing, the
//! journal record survives and `reconcile_pending` settles it before
//! the account's next metered submission.
//!
//! SALES-08 R4 (M-02): settlement no longer consults the queue
//! record. R3 settled by queue presence, but a queue record is
//! deleted when its message leaves the queue, so a message that was
//! queued, delivered and dequeued before reconciliation ran was
//! misread as never submitted and its debit was refunded. The
//! settlement basis is now a *persistent commit fact*: the queue
//! layer writes `suzu-send-quota:committed:{account}:{queue_id}`
//! in the very batch that creates the queue record, so the fact
//! exists if and only if the message was queued, and it survives
//! the queue record's deletion. Reconciliation confirms a journaled
//! debit when its commit fact exists and refunds only when no fact
//! exists *and* the entry cannot still be in flight: entries
//! journaled by this process within the in-flight grace window are
//! skipped, never settled under a request that is still executing.
//! `refund_debit` likewise refuses to restore counters for a debit
//! whose commit fact exists — a committed debit is never refunded.
//!
//! SALES-08 R5 (M-02): the grace window is a heuristic, not a
//! guarantee — a submission can still be executing when its entry
//! ages past it, and reconciliation will then refund the entry
//! under it. The queue layer therefore asserts the journal
//! record's exact bytes inside the queue batch itself (see
//! `journal_hash` and `MessageWrapper::queue`): if the record is
//! gone or changed, the batch fails and nothing is queued. A
//! refunded debit can never turn into a sent message.
//!
//! Fixed windows only ever roll *forward*: a submission carrying an
//! older clock value never resets a stored window (R3 / M-02) — its
//! recipients are charged against the stored window instead.
//!
//! The account's tier is carried by marker permissions granted by the
//! sales plane through the account permissions object
//! (`suzuTierL2` / `suzuTierL3` / `suzuTierExempt`). No marker means
//! L1, so a freshly provisioned account is limited from its first
//! submission; `suzuTierExempt` marks internal accounts that the
//! contract exempts from the commercial cold-start tiers. The tier is
//! always resolved from the *account's* permissions (R3 / M-01);
//! credential permissions only decide whether the credential may
//! submit at all, never which tier applies.

use registry::schema::enums::Permission;
use store::{
    IterateParams, Store, Subspace,
    write::{
        AnyClass, AnyKey, BatchBuilder, ValueClass,
        assert::AssertValue, serialize::RawValue,
    },
};

/// Sending tier resolved from an account's effective permissions.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SendTier {
    L1,
    L2,
    L3,
    Exempt,
}

#[derive(Debug, Clone, Copy)]
pub struct TierLimits {
    pub daily: u32,
    pub hourly: u32,
    pub per_message: u32,
    pub minute_sustained: u32,
    pub minute_burst: u32,
}

impl SendTier {
    pub fn limits(self) -> Option<TierLimits> {
        // Frozen table (sales contract section H; L3 = SPEC M-12 base
        // values). Age gates live on the sales plane; the server only
        // enforces the numbers for the tier it is told about.
        match self {
            SendTier::L1 => Some(TierLimits {
                daily: 50,
                hourly: 20,
                per_message: 20,
                minute_sustained: 5,
                minute_burst: 20,
            }),
            SendTier::L2 => Some(TierLimits {
                daily: 200,
                hourly: 50,
                per_message: 50,
                minute_sustained: 10,
                minute_burst: 50,
            }),
            SendTier::L3 => Some(TierLimits {
                daily: 500,
                hourly: 100,
                per_message: 50,
                minute_sustained: 20,
                minute_burst: 50,
            }),
            SendTier::Exempt => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            SendTier::L1 => "L1",
            SendTier::L2 => "L2",
            SendTier::L3 => "L3",
            SendTier::Exempt => "EXEMPT",
        }
    }
}

/// Resolve the sending tier from a permission predicate (normally
/// `AccessToken::has_permission` over the *account's* token).
/// Exempt wins over tier markers so that fully privileged internal
/// accounts are never metered.
pub fn tier_for(has: impl Fn(Permission) -> bool) -> SendTier {
    if has(Permission::SuzuTierExempt) {
        SendTier::Exempt
    } else if has(Permission::SuzuTierL3) {
        SendTier::L3
    } else if has(Permission::SuzuTierL2) {
        SendTier::L2
    } else {
        SendTier::L1
    }
}

/// Which limit rejected a submission (for responses and telemetry).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LimitKind {
    PerMessage,
    PerMinute,
    Hourly,
    Daily,
}

impl LimitKind {
    pub fn name(self) -> &'static str {
        match self {
            LimitKind::PerMessage => "per-message",
            LimitKind::PerMinute => "per-minute",
            LimitKind::Hourly => "hourly",
            LimitKind::Daily => "daily",
        }
    }
}

#[derive(Debug)]
pub enum DebitOutcome {
    /// The submission was metered and may proceed.
    Allowed,
    /// A limit rejects the submission; nothing was metered.
    Exceeded {
        kind: LimitKind,
        retry_after_secs: u64,
    },
    /// The metering store could not be read or written. Callers must
    /// fail closed (reject the submission).
    StoreUnavailable,
}

/// Outcome of settling one pending-debit journal record.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SettleOutcome {
    /// The journal record was settled by this call.
    Settled,
    /// No journal record existed (already settled or never debited).
    AlreadySettled,
    /// The store could not complete the settlement; the journal
    /// record (if any) remains for reconciliation.
    StoreUnavailable,
}

/// Aggregate result of a `reconcile_pending` pass.
#[derive(Debug, Default, Clone, Copy)]
pub struct ReconcileReport {
    pub confirmed: u32,
    pub refunded: u32,
    pub unsettled: u32,
    /// Journal entries left untouched because their submission may
    /// still be executing in this process (R4 / M-02).
    pub skipped_inflight: u32,
}

const STATE_MAGIC: &[u8; 4] = b"SQ1\0";
const STATE_LEN: usize = 40;
const PENDING_MAGIC: &[u8; 4] = b"SQJ1";
const PENDING_LEN: usize = 16;
const PENDING_MAGIC_V2: &[u8; 4] = b"SQJ2";
const PENDING_LEN_V2: usize = 24;
const COMMIT_MAGIC: &[u8; 4] = b"SQC1";
const COMMIT_LEN: usize = 12;
const MAX_CAS_ATTEMPTS: usize = 16;
/// A journaled debit with no commit fact is refunded only once it
/// is older than this many seconds (or predates this process):
/// younger entries may belong to a submission still executing in
/// this process and must not be settled under it (R4 / M-02).
const IN_FLIGHT_GRACE_SECS: u64 = 300;

/// Wall-clock second at which this process first touched the quota
/// module. Journal entries created before it were left behind by a
/// previous (dead) process, so none of them can still be in flight.
static BOOT_EPOCH: std::sync::OnceLock<u64> = std::sync::OnceLock::new();

fn boot_epoch(now: u64) -> u64 {
    *BOOT_EPOCH.get_or_init(|| now)
}

#[derive(Debug, Clone, Copy, Default)]
struct QuotaState {
    day_index: u32,
    day_count: u32,
    hour_index: u32,
    hour_count: u32,
    bucket_milli: i64,
    bucket_ts: u64,
    /// Sub-second refill remainder (milli-token-seconds, < 60) so the
    /// sustained rate is exact over any whole number of minutes.
    refill_rem: u32,
}

impl QuotaState {
    fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(STATE_LEN);
        out.extend_from_slice(STATE_MAGIC);
        out.extend_from_slice(&self.day_index.to_be_bytes());
        out.extend_from_slice(&self.day_count.to_be_bytes());
        out.extend_from_slice(&self.hour_index.to_be_bytes());
        out.extend_from_slice(&self.hour_count.to_be_bytes());
        out.extend_from_slice(&self.bucket_milli.to_be_bytes());
        out.extend_from_slice(&self.bucket_ts.to_be_bytes());
        out.extend_from_slice(&self.refill_rem.to_be_bytes());
        out
    }

    fn decode(bytes: &[u8]) -> Option<Self> {
        if bytes.len() != STATE_LEN || &bytes[0..4] != STATE_MAGIC {
            return None;
        }
        let u32_at = |i: usize| -> u32 {
            u32::from_be_bytes(bytes[i..i + 4].try_into().unwrap())
        };
        let i64_at = |i: usize| -> i64 {
            i64::from_be_bytes(bytes[i..i + 8].try_into().unwrap())
        };
        let u64_at = |i: usize| -> u64 {
            u64::from_be_bytes(bytes[i..i + 8].try_into().unwrap())
        };
        Some(QuotaState {
            day_index: u32_at(4),
            day_count: u32_at(8),
            hour_index: u32_at(12),
            hour_count: u32_at(16),
            bucket_milli: i64_at(20),
            bucket_ts: u64_at(28),
            refill_rem: u32_at(36),
        })
    }
}

/// One not-yet-confirmed debit, journaled in the same batch as the
/// debit itself so a crash can never leave an untracked charge.
/// The v2 layout adds the debit's wall-clock second so
/// reconciliation can tell an entry left by a dead process (or long
/// since stale) from one whose submission may still be executing in
/// this process (R4 / M-02). v1 records decode with `created_ts`
/// zero — older than any boot epoch, hence settleable.
#[derive(Debug, Clone, Copy)]
struct PendingDebit {
    recipients: u32,
    day_index: u32,
    hour_index: u32,
    created_ts: u64,
}

impl PendingDebit {
    fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(PENDING_LEN_V2);
        out.extend_from_slice(PENDING_MAGIC_V2);
        out.extend_from_slice(&self.recipients.to_be_bytes());
        out.extend_from_slice(&self.day_index.to_be_bytes());
        out.extend_from_slice(&self.hour_index.to_be_bytes());
        out.extend_from_slice(&self.created_ts.to_be_bytes());
        out
    }

    fn decode(bytes: &[u8]) -> Option<Self> {
        let u32_at = |i: usize| -> u32 {
            u32::from_be_bytes(bytes[i..i + 4].try_into().unwrap())
        };
        if bytes.len() == PENDING_LEN_V2 && &bytes[0..4] == PENDING_MAGIC_V2 {
            let created_ts =
                u64::from_be_bytes(bytes[16..24].try_into().unwrap());
            return Some(PendingDebit {
                recipients: u32_at(4),
                day_index: u32_at(8),
                hour_index: u32_at(12),
                created_ts,
            });
        }
        if bytes.len() == PENDING_LEN && &bytes[0..4] == PENDING_MAGIC {
            return Some(PendingDebit {
                recipients: u32_at(4),
                day_index: u32_at(8),
                hour_index: u32_at(12),
                created_ts: 0,
            });
        }
        None
    }
}

fn committed_key(account_id: u32, queue_id: u64) -> Vec<u8> {
    format!("suzu-send-quota:committed:{account_id}:{queue_id}").into_bytes()
}

/// Store class of the persistent commit fact for one metered
/// submission. The queue layer writes this key in the same batch as
/// the queue record (see `MessageWrapper::queue`), so the fact
/// exists if and only if the message was actually queued — and,
/// unlike the queue record, it is not deleted when the message is
/// delivered and dequeued. Settlement keys off this fact alone.
pub fn committed_class(account_id: u32, queue_id: u64) -> ValueClass {
    ValueClass::Any(AnyClass {
        subspace: Subspace::System,
        key: committed_key(account_id, queue_id),
    })
}

/// Value of a commit fact: magic plus the queueing wall-clock
/// second (kept for forensics; existence is the settlement fact).
pub fn commit_fact_value(now: u64) -> Vec<u8> {
    let mut out = Vec::with_capacity(COMMIT_LEN);
    out.extend_from_slice(COMMIT_MAGIC);
    out.extend_from_slice(&now.to_be_bytes());
    out
}

/// Read the commit fact for one journaled debit. A present but
/// malformed value is a store anomaly and reports `Err`, so callers
/// fail closed instead of treating the debit as uncommitted.
async fn has_commit_fact(
    store: &Store,
    account_id: u32,
    queue_id: u64,
) -> Result<bool, ()> {
    match store
        .get_value::<RawValue>(AnyKey {
            subspace: Subspace::System,
            key: committed_key(account_id, queue_id),
        })
        .await
    {
        Ok(Some(raw)) => {
            if raw.0.len() == COMMIT_LEN && &raw.0[0..4] == COMMIT_MAGIC {
                Ok(true)
            } else {
                Err(())
            }
        }
        Ok(None) => Ok(false),
        Err(_) => Err(()),
    }
}

/// Hash of the raw journal record for one pending debit (R5 /
/// M-02). The caller captures this right after `check_and_debit`
/// and the queue layer asserts it inside the queue batch
/// (`AssertValue::Hash`), so the batch commits only if the journal
/// record still exists byte for byte. `Ok(None)` when no journal
/// record exists; `Err` on a store failure (callers fail closed).
pub async fn journal_hash(
    store: &Store,
    account_id: u32,
    queue_id: u64,
) -> Result<Option<u64>, ()> {
    match store
        .get_value::<RawValue>(AnyKey {
            subspace: Subspace::System,
            key: pending_key(account_id, queue_id),
        })
        .await
    {
        Ok(Some(raw)) => Ok(Some(store::xxhash_rust::xxh3::xxh3_64(&raw.0))),
        Ok(None) => Ok(None),
        Err(_) => Err(()),
    }
}

/// How reconciliation must settle one journaled debit (R4 / M-02).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SettleDecision {
    /// The commit fact exists: the message was queued; the charge
    /// stands regardless of the queue record's fate.
    Confirm,
    /// No commit fact, and the entry cannot still be in flight:
    /// the message was never queued; restore the charge.
    Refund,
    /// No commit fact yet, but the entry was journaled by this
    /// process moments ago: its submission may still be executing.
    /// Leave it for a later pass.
    SkipInFlight,
}

fn settle_decision(
    has_fact: bool,
    created_ts: u64,
    boot: u64,
    now: u64,
) -> SettleDecision {
    if has_fact {
        return SettleDecision::Confirm;
    }
    if created_ts < boot || now.saturating_sub(created_ts) >= IN_FLIGHT_GRACE_SECS {
        SettleDecision::Refund
    } else {
        SettleDecision::SkipInFlight
    }
}

fn state_key(account_id: u32) -> Vec<u8> {
    format!("suzu-send-quota:v1:{account_id}").into_bytes()
}

fn class(account_id: u32) -> ValueClass {
    ValueClass::Any(AnyClass {
        subspace: Subspace::System,
        key: state_key(account_id),
    })
}

fn pending_prefix(account_id: u32) -> Vec<u8> {
    format!("suzu-send-quota:pending:{account_id}:").into_bytes()
}

fn pending_key(account_id: u32, queue_id: u64) -> Vec<u8> {
    format!("suzu-send-quota:pending:{account_id}:{queue_id}").into_bytes()
}

pub fn pending_class(account_id: u32, queue_id: u64) -> ValueClass {
    ValueClass::Any(AnyClass {
        subspace: Subspace::System,
        key: pending_key(account_id, queue_id),
    })
}

enum Transition {
    Debited(QuotaState),
    Exceeded {
        kind: LimitKind,
        retry_after_secs: u64,
    },
}

/// Pure state transition: roll windows, refill the bucket, check the
/// window/bucket limits and debit. The per-message cap is checked by
/// the caller (it needs no state). Fixed windows roll forward only —
/// a `now` behind the stored window index leaves the stored window
/// untouched and the charge lands in it (R3 / M-02).
fn transition(
    mut state: QuotaState,
    limits: &TierLimits,
    external_recipients: u32,
    now: u64,
) -> Transition {
    let day_index = (now / 86_400) as u32;
    let hour_index = (now / 3_600) as u32;
    let cost_milli = i64::from(external_recipients) * 1_000;
    let capacity_milli = i64::from(limits.minute_burst) * 1_000;
    // Sustained refill, milli-tokens per second.
    let refill_per_sec = i64::from(limits.minute_sustained) * 1_000 / 60;

    // Roll fixed windows forward only. An old clock value must never
    // reset a stored window and thereby erase its counts.
    if day_index > state.day_index {
        state.day_index = day_index;
        state.day_count = 0;
    }
    if hour_index > state.hour_index {
        state.hour_index = hour_index;
        state.hour_count = 0;
    }
    // Refill the token bucket (monotonic in `now`; a clock step
    // backwards never drains or over-fills the bucket). The
    // remainder keeps the sustained rate exact: sustained tokens
    // per 60 seconds, no rounding loss.
    if now > state.bucket_ts {
        let elapsed = (now - state.bucket_ts) as i64;
        let total = elapsed * i64::from(limits.minute_sustained) * 1_000
            + i64::from(state.refill_rem);
        state.bucket_milli = (state.bucket_milli + total / 60).min(capacity_milli);
        state.refill_rem = (total % 60) as u32;
        state.bucket_ts = now;
    }

    // Limit checks, in contract order (any hit rejects).
    if state.bucket_milli < cost_milli {
        let missing = cost_milli - state.bucket_milli;
        let refill = refill_per_sec.max(1);
        return Transition::Exceeded {
            kind: LimitKind::PerMinute,
            retry_after_secs: ((missing + refill - 1) / refill) as u64,
        };
    }
    if state.hour_count + external_recipients > limits.hourly {
        return Transition::Exceeded {
            kind: LimitKind::Hourly,
            retry_after_secs: ((u64::from(state.hour_index) + 1) * 3_600)
                .saturating_sub(now),
        };
    }
    if state.day_count + external_recipients > limits.daily {
        return Transition::Exceeded {
            kind: LimitKind::Daily,
            retry_after_secs: ((u64::from(state.day_index) + 1) * 86_400)
                .saturating_sub(now),
        };
    }

    state.bucket_milli -= cost_milli;
    state.hour_count += external_recipients;
    state.day_count += external_recipients;
    Transition::Debited(state)
}

/// Atomically check all tier limits for one submission of
/// `external_recipients` external envelope recipients by `account_id`
/// and, when every limit admits it, debit all of them in the same
/// store transaction (compare-and-swap on the previous state value,
/// retried on contention). The same batch journals a pending-debit
/// record under `queue_id`; the caller must settle it with
/// `confirm_debit` (message queued) or `refund_debit` (queueing
/// failed). `now` is seconds since the Unix epoch.
pub async fn check_and_debit(
    store: &Store,
    account_id: u32,
    tier: SendTier,
    external_recipients: u32,
    now: u64,
    queue_id: u64,
) -> DebitOutcome {
    let Some(limits) = tier.limits() else {
        return DebitOutcome::Allowed;
    };
    if external_recipients == 0 {
        return DebitOutcome::Allowed;
    }
    // The per-message cap needs no store round-trip.
    if external_recipients > limits.per_message {
        return DebitOutcome::Exceeded {
            kind: LimitKind::PerMessage,
            retry_after_secs: 0,
        };
    }

    let day_index = (now / 86_400) as u32;
    let hour_index = (now / 3_600) as u32;
    let capacity_milli = i64::from(limits.minute_burst) * 1_000;

    for _ in 0..MAX_CAS_ATTEMPTS {
        let raw = match store
            .get_value::<RawValue>(AnyKey {
                subspace: Subspace::System,
                key: state_key(account_id),
            })
            .await
        {
            Ok(value) => value,
            Err(_) => return DebitOutcome::StoreUnavailable,
        };
        let (state, previous) = match &raw {
            Some(raw) => match QuotaState::decode(&raw.0) {
                Some(state) => (state, Some(raw.0.clone())),
                // A present but unreadable state is a store anomaly:
                // fail closed rather than resetting the counters.
                None => return DebitOutcome::StoreUnavailable,
            },
            None => (
                QuotaState {
                    day_index,
                    day_count: 0,
                    hour_index,
                    hour_count: 0,
                    bucket_milli: capacity_milli,
                    bucket_ts: now,
                    refill_rem: 0,
                },
                None,
            ),
        };

        let debited = match transition(state, &limits, external_recipients, now) {
            Transition::Debited(state) => state,
            Transition::Exceeded {
                kind,
                retry_after_secs,
            } => {
                return DebitOutcome::Exceeded {
                    kind,
                    retry_after_secs,
                }
            }
        };

        // Debit, journal the pending debit, and persist under a
        // compare-and-swap assertion on the exact previous value
        // (or its absence) — all in one batch.
        let mut batch = BatchBuilder::new();
        match &previous {
            Some(bytes) => batch.assert_value(
                class(account_id),
                AssertValue::Hash(store::xxhash_rust::xxh3::xxh3_64(bytes)),
            ),
            None => batch.assert_value(class(account_id), ()),
        };
        batch.set(class(account_id), debited.encode());
        batch.set(
            pending_class(account_id, queue_id),
            PendingDebit {
                recipients: external_recipients,
                day_index: debited.day_index,
                hour_index: debited.hour_index,
                created_ts: now,
            }
            .encode(),
        );
        match store.write_batch(&mut batch).await {
            Ok(_) => return DebitOutcome::Allowed,
            Err(err) => {
                if err.is_assertion_failure() {
                    // Lost a race against a concurrent submission of
                    // the same account: re-read and re-check.
                    continue;
                }
                return DebitOutcome::StoreUnavailable;
            }
        }
    }
    // Contention did not settle: fail closed, never over-admit.
    DebitOutcome::StoreUnavailable
}

async fn read_pending(
    store: &Store,
    account_id: u32,
    queue_id: u64,
) -> Result<Option<(PendingDebit, Vec<u8>)>, ()> {
    match store
        .get_value::<RawValue>(AnyKey {
            subspace: Subspace::System,
            key: pending_key(account_id, queue_id),
        })
        .await
    {
        Ok(Some(raw)) => match PendingDebit::decode(&raw.0) {
            Some(pending) => Ok(Some((pending, raw.0.clone()))),
            // An unreadable journal record is a store anomaly: leave
            // it in place and report unavailability (fail closed).
            None => Err(()),
        },
        Ok(None) => Ok(None),
        Err(_) => Err(()),
    }
}

/// Confirm a journaled debit: the message was queued, so the charge
/// stands; the journal record and the commit fact are removed in
/// one batch (the fact has served its purpose once the caller
/// itself settles). Idempotent.
pub async fn confirm_debit(store: &Store, account_id: u32, queue_id: u64) -> SettleOutcome {
    let mut batch = BatchBuilder::new();
    batch.clear(pending_class(account_id, queue_id));
    batch.clear(committed_class(account_id, queue_id));
    match store.write_batch(&mut batch).await {
        Ok(_) => SettleOutcome::Settled,
        Err(_) => SettleOutcome::StoreUnavailable,
    }
}

/// SuzuMail SALES-08 test hook (feature `suzu-quota-test-hooks`,
/// never enabled in release candidates): pause inside
/// `refund_debit` after the commit-fact pre-check and before the
/// refund batch is built, so the reverse commit/refund race can be
/// staged deterministically (the refund-side check completes, then
/// the queue side commits, then the refund batch runs). Only the
/// first caller pauses when
/// SUZU_QUOTA_TEST_PAUSE_IN_REFUND_ONCE_FILE names a file; the
/// token is consumed before sleeping.
#[cfg(feature = "suzu-quota-test-hooks")]
fn suzu_quota_test_pause_in_refund() {
    if let Ok(raw) = std::env::var("SUZU_QUOTA_TEST_PAUSE_IN_REFUND_MS")
        && let Ok(ms) = raw.parse::<u64>()
        && ms > 0
    {
        if let Ok(path) = std::env::var("SUZU_QUOTA_TEST_PAUSE_IN_REFUND_ONCE_FILE")
            && std::fs::remove_file(&path).is_err()
        {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(ms));
    }
}

/// Re-read the commit fact after a refund batch assertion
/// failure (SALES-08 R5 rework, M-02 residual): the queue side may
/// have committed after `refund_debit`'s pre-check read the fact
/// as absent — the reverse race. If the fact now exists, the
/// debit settles as a confirmation and `Some` carries that
/// outcome; a store error is likewise terminal
/// (`Some(StoreUnavailable)`). Only a still-absent fact yields
/// `None`, leaving the caller to retry its CAS loop.
async fn settle_if_now_committed(
    store: &Store,
    account_id: u32,
    queue_id: u64,
) -> Option<SettleOutcome> {
    match has_commit_fact(store, account_id, queue_id).await {
        Ok(true) => {
            #[cfg(feature = "suzu-quota-test-hooks")]
            eprintln!(
                "suzu-quota-test: commit fact present on re-read; settling as confirmation (account {account_id} queue {queue_id})"
            );
            Some(confirm_debit(store, account_id, queue_id).await)
        }
        Ok(false) => None,
        Err(()) => Some(SettleOutcome::StoreUnavailable),
    }
}

/// Refund a journaled debit: the message was never queued, so the
/// charge is restored under CAS and the journal record removed in
/// the same batch. If the debit's commit fact exists the message
/// *was* queued after all, and this settles as a confirmation
/// instead (R4 / M-02). Window counts are restored only into the window
/// they were charged against (a window that has since rolled forward
/// no longer holds the charge); bucket tokens are restored up to
/// the current tier's capacity. The refund batch also asserts
/// the commit fact is still absent, closing the reverse race
/// against a queue commit that lands after the pre-check below
/// (R5 rework / M-02 residual REFUND_COMMIT_FACT_ATOMIC_ASSERTION):
/// on assertion failure the fact is re-read, and a now-present
/// fact settles as a confirmation instead of refunding.
/// Idempotent.
pub async fn refund_debit(
    store: &Store,
    account_id: u32,
    tier: SendTier,
    queue_id: u64,
) -> SettleOutcome {
    let Some(limits) = tier.limits() else {
        // An exempt tier never debits; just drop any journal record.
        return confirm_debit(store, account_id, queue_id).await;
    };
    // R4 / M-02 hard invariant: a debit whose commit fact exists
    // was queued, so it is settled as a confirmation — counters are
    // never restored for it, whatever path reaches this function.
    match has_commit_fact(store, account_id, queue_id).await {
        Ok(true) => return confirm_debit(store, account_id, queue_id).await,
        Ok(false) => {}
        Err(()) => return SettleOutcome::StoreUnavailable,
    }
    // SALES-08 test hook: stage the reverse commit/refund race by
    // parking here — pre-check done, refund batch not yet built.
    #[cfg(feature = "suzu-quota-test-hooks")]
    suzu_quota_test_pause_in_refund();
    let capacity_milli = i64::from(limits.minute_burst) * 1_000;

    for _ in 0..MAX_CAS_ATTEMPTS {
        let (pending, pending_bytes) = match read_pending(store, account_id, queue_id).await {
            Ok(Some(pair)) => pair,
            Ok(None) => return SettleOutcome::AlreadySettled,
            Err(()) => return SettleOutcome::StoreUnavailable,
        };
        let raw = match store
            .get_value::<RawValue>(AnyKey {
                subspace: Subspace::System,
                key: state_key(account_id),
            })
            .await
        {
            Ok(value) => value,
            Err(_) => return SettleOutcome::StoreUnavailable,
        };
        let (mut state, previous) = match &raw {
            Some(raw) => match QuotaState::decode(&raw.0) {
                Some(state) => (state, Some(raw.0.clone())),
                None => return SettleOutcome::StoreUnavailable,
            },
            // The state row vanished: nothing left to restore into.
            None => {
                let mut batch = BatchBuilder::new();
                batch.assert_value(
                    pending_class(account_id, queue_id),
                    AssertValue::Hash(store::xxhash_rust::xxh3::xxh3_64(&pending_bytes)),
                );
                // SALES-08 R5 rework (M-02 residual): the refund
                // must not commit if the queue side committed in
                // the meantime — assert the commit fact is still
                // absent, atomically with the refund.
                batch.assert_value(committed_class(account_id, queue_id), ());
                batch.clear(pending_class(account_id, queue_id));
                match store.write_batch(&mut batch).await {
                    Ok(_) => return SettleOutcome::Settled,
                    Err(err) => {
                        if err.is_assertion_failure() {
                            #[cfg(feature = "suzu-quota-test-hooks")]
                            eprintln!(
                                "suzu-quota-test: refund batch assertion failure (account {account_id} queue {queue_id}); re-reading commit fact"
                            );
                            if let Some(outcome) =
                                settle_if_now_committed(store, account_id, queue_id).await
                            {
                                return outcome;
                            }
                            continue;
                        }
                        return SettleOutcome::StoreUnavailable;
                    }
                }
            }
        };

        if state.day_index == pending.day_index {
            state.day_count = state.day_count.saturating_sub(pending.recipients);
        }
        if state.hour_index == pending.hour_index {
            state.hour_count = state.hour_count.saturating_sub(pending.recipients);
        }
        state.bucket_milli =
            (state.bucket_milli + i64::from(pending.recipients) * 1_000).min(capacity_milli);

        let mut batch = BatchBuilder::new();
        match &previous {
            Some(bytes) => batch.assert_value(
                class(account_id),
                AssertValue::Hash(store::xxhash_rust::xxh3::xxh3_64(bytes)),
            ),
            None => batch.assert_value(class(account_id), ()),
        };
        batch.assert_value(
            pending_class(account_id, queue_id),
            AssertValue::Hash(store::xxhash_rust::xxh3::xxh3_64(&pending_bytes)),
        );
        // SALES-08 R5 rework (M-02 residual): as in the cleanup
        // path above, the refund must not commit if the queue side
        // committed in the meantime — assert the commit fact is
        // still absent, atomically with the refund.
        batch.assert_value(committed_class(account_id, queue_id), ());
        batch.set(class(account_id), state.encode());
        batch.clear(pending_class(account_id, queue_id));
        match store.write_batch(&mut batch).await {
            Ok(_) => return SettleOutcome::Settled,
            Err(err) => {
                if err.is_assertion_failure() {
                    #[cfg(feature = "suzu-quota-test-hooks")]
                    eprintln!(
                        "suzu-quota-test: refund batch assertion failure (account {account_id} queue {queue_id}); re-reading commit fact"
                    );
                    if let Some(outcome) =
                        settle_if_now_committed(store, account_id, queue_id).await
                    {
                        return outcome;
                    }
                    continue;
                }
                return SettleOutcome::StoreUnavailable;
            }
        }
    }
    SettleOutcome::StoreUnavailable
}

/// Settle every journaled debit of an account against its
/// persistent commit fact (R4 / M-02): a debit whose commit fact
/// exists was queued and is confirmed — even if its message has
/// long been delivered and the queue record deleted. A debit with
/// no commit fact is refunded only once it cannot still be in
/// flight (it predates this process, or it is older than the
/// in-flight grace window); fresher entries are left untouched so a
/// submission still executing is never settled under itself. Runs
/// before the account's next metered submission so crash remnants
/// converge without operator action. `now` is seconds since the
/// Unix epoch.
pub async fn reconcile_pending(
    store: &Store,
    account_id: u32,
    tier: SendTier,
    now: u64,
) -> ReconcileReport {
    let mut report = ReconcileReport::default();
    if tier.limits().is_none() {
        return report;
    }
    let boot = boot_epoch(now);
    let prefix = pending_prefix(account_id);
    let mut end = prefix.clone();
    let last = end.len() - 1;
    end[last] += 1;
    let mut queue_ids: Vec<u64> = Vec::new();
    let scanned = store
        .iterate(
            IterateParams::new(
                AnyKey {
                    subspace: Subspace::System,
                    key: prefix,
                },
                AnyKey {
                    subspace: Subspace::System,
                    key: end,
                },
            )
            .no_values(),
            |key, _| {
                if let Some(tail) = key.rsplit(|b| *b == b':').next()
                    && let Ok(text) = std::str::from_utf8(tail)
                    && let Ok(queue_id) = text.parse::<u64>()
                {
                    queue_ids.push(queue_id);
                }
                Ok(true)
            },
        )
        .await;
    if scanned.is_err() {
        report.unsettled = 1;
        return report;
    }
    for queue_id in queue_ids {
        let pending = match read_pending(store, account_id, queue_id).await {
            Ok(Some((pending, _))) => pending,
            // Settled concurrently between the scan and this read.
            Ok(None) => continue,
            Err(()) => {
                report.unsettled += 1;
                continue;
            }
        };
        let has_fact = match has_commit_fact(store, account_id, queue_id).await {
            Ok(has_fact) => has_fact,
            Err(()) => {
                report.unsettled += 1;
                continue;
            }
        };
        match settle_decision(has_fact, pending.created_ts, boot, now) {
            SettleDecision::Confirm => {
                match confirm_debit(store, account_id, queue_id).await {
                    SettleOutcome::Settled | SettleOutcome::AlreadySettled => {
                        report.confirmed += 1
                    }
                    SettleOutcome::StoreUnavailable => report.unsettled += 1,
                }
            }
            SettleDecision::Refund => {
                match refund_debit(store, account_id, tier, queue_id).await {
                    SettleOutcome::Settled | SettleOutcome::AlreadySettled => {
                        report.refunded += 1
                    }
                    SettleOutcome::StoreUnavailable => report.unsettled += 1,
                }
            }
            SettleDecision::SkipInFlight => report.skipped_inflight += 1,
        }
    }
    report
}

#[cfg(test)]
mod tests {
    use super::*;

    fn state(day_index: u32, hour_index: u32, bucket_milli: i64, ts: u64) -> QuotaState {
        QuotaState {
            day_index,
            day_count: 0,
            hour_index,
            hour_count: 0,
            bucket_milli,
            bucket_ts: ts,
            refill_rem: 0,
        }
    }

    #[test]
    fn state_roundtrip() {
        let state = QuotaState {
            day_index: 20_000,
            day_count: 42,
            hour_index: 480_000,
            hour_count: 7,
            bucket_milli: 12_345,
            bucket_ts: 1_700_000_000,
            refill_rem: 37,
        };
        let bytes = state.encode();
        assert_eq!(bytes.len(), STATE_LEN);
        let back = QuotaState::decode(&bytes).unwrap();
        assert_eq!(back.day_count, 42);
        assert_eq!(back.bucket_milli, 12_345);
        assert_eq!(back.refill_rem, 37);
        assert!(QuotaState::decode(&bytes[..20]).is_none());
        assert!(QuotaState::decode(b"XXXX............").is_none());
    }

    #[test]
    fn pending_roundtrip() {
        let pending = PendingDebit {
            recipients: 7,
            day_index: 20_000,
            hour_index: 480_000,
            created_ts: 1_700_000_123,
        };
        let bytes = pending.encode();
        assert_eq!(bytes.len(), PENDING_LEN_V2);
        let back = PendingDebit::decode(&bytes).unwrap();
        assert_eq!(back.recipients, 7);
        assert_eq!(back.day_index, 20_000);
        assert_eq!(back.created_ts, 1_700_000_123);
        assert!(PendingDebit::decode(&bytes[..8]).is_none());
        // A v1 record (written before R4) still decodes, with a
        // zero creation time: older than any boot epoch, hence
        // settleable rather than stranded.
        let mut v1 = Vec::with_capacity(PENDING_LEN);
        v1.extend_from_slice(PENDING_MAGIC);
        v1.extend_from_slice(&7u32.to_be_bytes());
        v1.extend_from_slice(&20_000u32.to_be_bytes());
        v1.extend_from_slice(&480_000u32.to_be_bytes());
        let back = PendingDebit::decode(&v1).unwrap();
        assert_eq!(back.recipients, 7);
        assert_eq!(back.created_ts, 0);
    }

    #[test]
    fn commit_fact_layout() {
        let value = commit_fact_value(1_700_000_999);
        assert_eq!(value.len(), COMMIT_LEN);
        assert_eq!(&value[0..4], COMMIT_MAGIC);
        assert_eq!(
            u64::from_be_bytes(value[4..12].try_into().unwrap()),
            1_700_000_999
        );
    }

    #[test]
    fn settle_decision_branches() {
        let boot = 1_700_000_000u64;
        let now = boot + 60;
        // A commit fact always confirms — even for a fresh entry,
        // and even after the queue record is gone (the decision
        // never looks at the queue).
        assert_eq!(
            settle_decision(true, now, boot, now),
            SettleDecision::Confirm
        );
        // No fact, entry from a previous process: refund.
        assert_eq!(
            settle_decision(false, boot - 10, boot, now),
            SettleDecision::Refund
        );
        // No fact, legacy v1 entry (created_ts 0): refund.
        assert_eq!(
            settle_decision(false, 0, boot, now),
            SettleDecision::Refund
        );
        // No fact, fresh entry from this process: still possibly in
        // flight — never settled under its own request.
        assert_eq!(
            settle_decision(false, now, boot, now),
            SettleDecision::SkipInFlight
        );
        // No fact, entry older than the grace window: refund.
        assert_eq!(
            settle_decision(false, boot + 10, boot, boot + 10 + IN_FLIGHT_GRACE_SECS),
            SettleDecision::Refund
        );
        // A clock-skewed future entry is skipped, not refunded.
        assert_eq!(
            settle_decision(false, now + 3_600, boot, now),
            SettleDecision::SkipInFlight
        );
    }

    #[test]
    fn tier_resolution_priority() {
        assert_eq!(tier_for(|_| false), SendTier::L1);
        assert_eq!(
            tier_for(|p| p == Permission::SuzuTierL2),
            SendTier::L2
        );
        assert_eq!(
            tier_for(|p| matches!(p, Permission::SuzuTierL2 | Permission::SuzuTierL3)),
            SendTier::L3
        );
        assert_eq!(
            tier_for(|p| matches!(
                p,
                Permission::SuzuTierL2 | Permission::SuzuTierL3 | Permission::SuzuTierExempt
            )),
            SendTier::Exempt
        );
    }

    #[test]
    fn frozen_table() {
        let l1 = SendTier::L1.limits().unwrap();
        assert_eq!(
            (l1.daily, l1.hourly, l1.per_message, l1.minute_sustained, l1.minute_burst),
            (50, 20, 20, 5, 20)
        );
        let l2 = SendTier::L2.limits().unwrap();
        assert_eq!(
            (l2.daily, l2.hourly, l2.per_message, l2.minute_sustained, l2.minute_burst),
            (200, 50, 50, 10, 50)
        );
        let l3 = SendTier::L3.limits().unwrap();
        assert_eq!(
            (l3.daily, l3.hourly, l3.per_message, l3.minute_sustained, l3.minute_burst),
            (500, 100, 50, 20, 50)
        );
        assert!(SendTier::Exempt.limits().is_none());
    }

    #[test]
    fn old_clock_never_resets_windows() {
        // R3 / M-02: a submission stamped with an old time value must
        // not roll the stored windows backwards and erase counts.
        // Coherent indexes: hour H belongs to day D (H / 24 == D).
        let limits = SendTier::L1.limits().unwrap();
        let day = 20_000u32;
        let hour = day * 24 + 13;
        let now = u64::from(hour) * 3_600 + 60;
        let old_now = now - 3_600; // one hour behind the stored window
        // A debit that fits is charged into the STORED window: the
        // day/hour indexes do not move backwards to the stale clock.
        let mut stored = state(day, hour, 20_000, now);
        stored.day_count = 10;
        stored.hour_count = 10;
        match transition(stored, &limits, 5, old_now) {
            Transition::Debited(state) => {
                assert_eq!(state.day_index, day);
                assert_eq!(state.day_count, 15);
                assert_eq!(state.hour_index, hour);
                assert_eq!(state.hour_count, 15);
            }
            Transition::Exceeded { .. } => {
                panic!("debit within stored window must pass")
            }
        }
        // A debit that overflows the stored window is rejected
        // against it (daily 50 + 1 > 50; hourly 19 + 1 == 20 is
        // admitted first): had the old clock reset the windows,
        // this would have been admitted with count 1.
        let mut stored = state(day, hour, 20_000, now);
        stored.day_count = 50;
        stored.hour_count = 19;
        match transition(stored, &limits, 1, old_now) {
            Transition::Exceeded { kind, .. } => {
                assert_eq!(kind, LimitKind::Daily);
            }
            Transition::Debited(state) => {
                panic!("old-clock debit erased a window: {state:?}")
            }
        }
    }
    #[test]
    fn forward_roll_resets_windows() {
        let limits = SendTier::L1.limits().unwrap();
        let now = 20_000 * 86_400 + 500 * 3_600 + 60;
        let mut stored = state(19_999, 19_999 * 24 + 23, 0, now - 90_000);
        stored.day_count = 50;
        stored.hour_count = 20;
        match transition(stored, &limits, 1, now) {
            Transition::Debited(state) => {
                assert_eq!(state.day_count, 1);
                assert_eq!(state.hour_count, 1);
            }
            Transition::Exceeded { .. } => panic!("new window must admit"),
        }
    }

    #[test]
    fn bucket_refill_exact_over_minutes() {
        let limits = SendTier::L1.limits().unwrap();
        let t0 = 1_700_000_000u64;
        let stored = state(19_684, 472_416, 0, t0);
        // 12 minutes at 5/min sustained refills exactly 60 tokens,
        // capped at the burst capacity of 20.
        match transition(stored, &limits, 20, t0 + 720) {
            Transition::Debited(state) => {
                assert_eq!(state.bucket_milli, 0);
            }
            Transition::Exceeded { .. } => panic!("refilled bucket must admit burst"),
        }
    }
}
