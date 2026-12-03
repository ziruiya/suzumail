-- 契约 §F / SALES-06：生命周期、续租锁价与删除审批。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

-- 保留历史主体及其外键，同一地址只允许一个在役账户。
CREATE TABLE mail_accounts_new (
    id TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL,
    stalwart_principal_id TEXT NOT NULL,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    order_id TEXT NOT NULL REFERENCES orders(order_no),
    recovery_identity_id TEXT REFERENCES recovery_identities(id),
    quota_bytes INTEGER NOT NULL,
    capacity_generation INTEGER,
    ownership_epoch INTEGER NOT NULL DEFAULT 1,
    sending_tier TEXT NOT NULL DEFAULT 'L1',
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    credential_generation INTEGER NOT NULL DEFAULT 0,
    password_reset_state TEXT NOT NULL DEFAULT 'IDLE',
    password_reset_executor TEXT
);
INSERT INTO mail_accounts_new
SELECT id, normalized_address, stalwart_principal_id, customer_id, order_id,
       recovery_identity_id, quota_bytes, capacity_generation, ownership_epoch,
       sending_tier, status, created_at, updated_at, credential_generation,
       password_reset_state, password_reset_executor
FROM mail_accounts;
DROP TABLE mail_accounts;
ALTER TABLE mail_accounts_new RENAME TO mail_accounts;
CREATE UNIQUE INDEX idx_mail_accounts_live_address
    ON mail_accounts(normalized_address) WHERE status <> 'DELETED';

ALTER TABLE orders ADD COLUMN quote_id TEXT;
ALTER TABLE subscriptions ADD COLUMN lifecycle_status TEXT NOT NULL DEFAULT 'ACTIVE';
ALTER TABLE subscriptions ADD COLUMN lifecycle_changed_at TEXT;

CREATE TABLE price_locks (
    account_id TEXT PRIMARY KEY REFERENCES mail_accounts(id),
    original_pricing_version TEXT NOT NULL,
    locked_base_monthly_minor INTEGER NOT NULL,
    locked_feature_multiplier_bps INTEGER NOT NULL,
    locked_monthly_minor INTEGER NOT NULL,
    price_lock_started_at TEXT NOT NULL,
    price_lock_expires_at TEXT NOT NULL,
    continuous_since TEXT NOT NULL,
    price_lock_status TEXT NOT NULL,
    renewal_quote_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE renewal_jobs (
    job_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE REFERENCES orders(order_no),
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    job_status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    execution_epoch INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    last_error_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE deletion_cases (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    normalized_address TEXT NOT NULL,
    stalwart_principal_id TEXT NOT NULL,
    status TEXT NOT NULL,
    blocked_reason TEXT,
    created_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    executed_at TEXT,
    purge_verified_at TEXT
);
CREATE INDEX idx_deletion_cases_account_status ON deletion_cases(account_id, status);

CREATE TABLE tombstones (
    normalized_address TEXT PRIMARY KEY,
    former_account_id TEXT NOT NULL,
    former_principal_id TEXT NOT NULL,
    ownership_epoch INTEGER NOT NULL,
    deleted_at TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reuse_allowed INTEGER NOT NULL DEFAULT 1,
    purged_at TEXT NOT NULL,
    purge_verified_at TEXT NOT NULL,
    release_approved_at TEXT,
    deletion_case_id TEXT
);

COMMIT;
PRAGMA foreign_keys=ON;
