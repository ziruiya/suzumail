PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

-- SALES-06 R3 / M-04-R1: a deletion case resolved to MANUAL is still an
-- unresolved irreversible operation and must keep its protection
-- (blocking renewal binding and re-execution), so 'MANUAL' becomes a
-- legal deletion_cases.execution_state. SQLite cannot alter the CHECK
-- added by 0021, hence the table rebuild (0021 pattern).
CREATE TABLE deletion_cases_new (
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
    purge_verified_at TEXT,
    execution_state TEXT NOT NULL DEFAULT 'NONE'
        CHECK (execution_state IN ('NONE', 'EXECUTING', 'UNKNOWN', 'CONFIRMED', 'MANUAL')),
    executor TEXT,
    execution_epoch INTEGER NOT NULL DEFAULT 0,
    execution_started_at TEXT
);
INSERT INTO deletion_cases_new
SELECT id, account_id, normalized_address, stalwart_principal_id, status,
       blocked_reason, created_at, decided_by, decided_at, executed_at,
       purge_verified_at, execution_state, executor, execution_epoch,
       execution_started_at
FROM deletion_cases;
DROP TABLE deletion_cases;
ALTER TABLE deletion_cases_new RENAME TO deletion_cases;
CREATE INDEX idx_deletion_cases_account_status ON deletion_cases(account_id, status);

COMMIT;
PRAGMA foreign_keys=ON;
