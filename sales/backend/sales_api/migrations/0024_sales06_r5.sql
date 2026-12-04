BEGIN IMMEDIATE;

-- SALES-06 R5 / M-03-R1-R1-R1 + M-04-R1-R1-R1: remote-op termination
-- evidence registry, isomorphic to the SALES-05
-- executor_termination_records discipline. A record is the ONLY
-- admissible evidence for resolving an UNKNOWN/MANUAL remote op and
-- for releasing a deletion case whose principal is still PRESENT:
-- it binds one concrete operation, its executor and its execution
-- generation (execution_epoch); a resolution consumes it in the
-- same transaction (consumed_at), so one proof can never release
-- two operations. Self-filled readback text is not evidence.
CREATE TABLE remote_op_termination_records (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id),
    op_id           TEXT NOT NULL REFERENCES account_remote_ops(id),
    executor        TEXT NOT NULL,
    execution_epoch INTEGER NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('TERMINATED', 'ISOLATED')),
    detail          TEXT NOT NULL,
    recorded_by     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    consumed_at     TEXT  -- resolution consumes it in the same transaction
);
CREATE INDEX idx_remote_op_termination_op
    ON remote_op_termination_records (op_id, created_at);

COMMIT;
