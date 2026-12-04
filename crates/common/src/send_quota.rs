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
//! The account's tier is carried by marker permissions granted by the
//! sales plane through the account permissions object
//! (`suzuTierL2` / `suzuTierL3` / `suzuTierExempt`). No marker means
//! L1, so a freshly provisioned account is limited from its first
//! submission; `suzuTierExempt` marks internal accounts that the
//! contract exempts from the commercial cold-start tiers.

use registry::schema::enums::Permission;
use store::{
    Store, Subspace,
    write::{AnyClass, AnyKey, BatchBuilder, ValueClass, assert::AssertValue},
};
use store::write::serialize::RawValue;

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
/// `AccessToken::has_permission`). Exempt wins over tier markers so
/// that fully privileged internal accounts are never metered.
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

const STATE_MAGIC: &[u8; 4] = b"SQ1\0";
const STATE_LEN: usize = 40;
const MAX_CAS_ATTEMPTS: usize = 16;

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

fn state_key(account_id: u32) -> Vec<u8> {
    format!("suzu-send-quota:v1:{account_id}").into_bytes()
}

fn class(account_id: u32) -> ValueClass {
    ValueClass::Any(AnyClass {
        subspace: Subspace::System,
        key: state_key(account_id),
    })
}

/// Atomically check all tier limits for one submission of
/// `external_recipients` external envelope recipients by `account_id`
/// and, when every limit admits it, debit all of them in the same
/// store transaction (compare-and-swap on the previous state value,
/// retried on contention). `now` is seconds since the Unix epoch.
pub async fn check_and_debit(
    store: &Store,
    account_id: u32,
    tier: SendTier,
    external_recipients: u32,
    now: u64,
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
    let cost_milli = i64::from(external_recipients) * 1_000;
    let capacity_milli = i64::from(limits.minute_burst) * 1_000;
    // Sustained refill, milli-tokens per second.
    let refill_per_sec = i64::from(limits.minute_sustained) * 1_000 / 60;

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
        let (mut state, previous) = match &raw {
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

        // Roll fixed windows.
        if state.day_index != day_index {
            state.day_index = day_index;
            state.day_count = 0;
        }
        if state.hour_index != hour_index {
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
            return DebitOutcome::Exceeded {
                kind: LimitKind::PerMinute,
                retry_after_secs: ((missing + refill - 1) / refill) as u64,
            };
        }
        if state.hour_count + external_recipients > limits.hourly {
            return DebitOutcome::Exceeded {
                kind: LimitKind::Hourly,
                retry_after_secs: 3_600 - now % 3_600,
            };
        }
        if state.day_count + external_recipients > limits.daily {
            return DebitOutcome::Exceeded {
                kind: LimitKind::Daily,
                retry_after_secs: 86_400 - now % 86_400,
            };
        }

        // Debit and persist under a compare-and-swap assertion on
        // the exact previous value (or its absence).
        state.bucket_milli -= cost_milli;
        state.hour_count += external_recipients;
        state.day_count += external_recipients;
        let mut batch = BatchBuilder::new();
        match &previous {
            Some(bytes) => batch.assert_value(
                class(account_id),
                AssertValue::Hash(store::xxhash_rust::xxh3::xxh3_64(bytes)),
            ),
            None => batch.assert_value(class(account_id), ()),
        };
        batch.set(class(account_id), state.encode());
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

#[cfg(test)]
mod tests {
    use super::*;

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
}
