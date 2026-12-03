PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

-- 保留历史主体及其外键，同一地址只允许一个在役账户。
CREATE TABLE mail_accounts_new (
    id TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL,
    stalwart_principal_id TEXT NOT NULL UNIQUE,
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

ALTER TABLE orders ADD COLUMN term_code TEXT;

ALTER TABLE deletion_cases ADD COLUMN execution_state TEXT NOT NULL DEFAULT 'NONE'
    CHECK (execution_state IN ('NONE', 'EXECUTING', 'UNKNOWN', 'CONFIRMED'));
ALTER TABLE deletion_cases ADD COLUMN executor TEXT;
ALTER TABLE deletion_cases ADD COLUMN execution_epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE deletion_cases ADD COLUMN execution_started_at TEXT;
UPDATE deletion_cases SET execution_state='CONFIRMED' WHERE status='EXECUTED';

CREATE TABLE tombstones_new (
    id TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL,
    former_account_id TEXT NOT NULL,
    former_principal_id TEXT NOT NULL,
    ownership_epoch INTEGER NOT NULL,
    deleted_at TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reuse_allowed INTEGER NOT NULL DEFAULT 1,
    purged_at TEXT NOT NULL,
    purge_verified_at TEXT NOT NULL,
    release_approved_at TEXT,
    deletion_case_id TEXT,
    operator TEXT,
    UNIQUE (normalized_address, ownership_epoch)
);

INSERT INTO tombstones_new
SELECT lower(hex(randomblob(16))), t.*, c.decided_by
FROM tombstones t LEFT JOIN deletion_cases c ON c.id=t.deletion_case_id;
DROP TABLE tombstones;
ALTER TABLE tombstones_new RENAME TO tombstones;

CREATE TABLE account_lifecycle_restrictions (
    account_id TEXT PRIMARY KEY REFERENCES mail_accounts(id),
    applied_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- R1 always replaced permissions with its own Merge on these phases.
INSERT INTO account_lifecycle_restrictions
SELECT id, CASE status WHEN 'GRACE'
    THEN '{"owned":["emailSend"],"required":["emailSend"],"inherited":true}'
    ELSE '{"owned":["emailSend","emailReceive"],"required":["emailSend","emailReceive"],"inherited":true}'
    END, updated_at
FROM mail_accounts WHERE status IN ('GRACE', 'SUSPENDED', 'DELETION_PENDING');

CREATE TABLE account_remote_ops (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    op_kind TEXT NOT NULL CHECK (op_kind IN ('RENEWAL_APPLY', 'LIFECYCLE_ADVANCE', 'DELETION_EXECUTE')),
    op_ref TEXT NOT NULL,
    executor TEXT NOT NULL,
    execution_epoch INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('INTENT', 'RUNNING', 'UNKNOWN', 'DONE', 'FAILED', 'MANUAL')),
    lease_expires_at TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_account_remote_ops_pending ON account_remote_ops(account_id)
    WHERE state IN ('INTENT', 'RUNNING', 'UNKNOWN');

CREATE TABLE price_lock_history (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    event TEXT NOT NULL CHECK (event IN ('STARTED', 'PRESERVED', 'BROKEN', 'EXPIRED', 'RELOCKED', 'PENDING_VERIFICATION')),
    pricing_version TEXT,
    base_monthly_minor INTEGER,
    feature_multiplier_bps INTEGER,
    monthly_minor INTEGER,
    order_id TEXT REFERENCES orders(order_no),
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

COMMIT;
PRAGMA foreign_keys=ON;
