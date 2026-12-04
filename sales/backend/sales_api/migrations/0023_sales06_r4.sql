BEGIN IMMEDIATE;

-- SALES-06 R4 / M-03-R1: the partial unique index created by 0021
-- covers only ('INTENT', 'RUNNING', 'UNKNOWN'), so at the database
-- level a MANUAL remote op did NOT actually block a second pending op
-- on the same account — the R3 fix only widened the Python-side
-- PENDING set. Rebuild the index with the full mutual-exclusion set,
-- 'MANUAL' included, so the invariant is enforced by the database.
DROP INDEX idx_account_remote_ops_pending;
CREATE UNIQUE INDEX idx_account_remote_ops_pending ON account_remote_ops(account_id)
    WHERE state IN ('INTENT', 'RUNNING', 'UNKNOWN', 'MANUAL');

COMMIT;
