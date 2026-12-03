-- SALES-05 R3（GPT R2 裁决 M-01-R1 / M-03-R1）：
-- 撤销责任状态集放宽（RUNNING 领取态 / SUPERSEDED 旧代次安全
-- 处置）并加执行领取列（claimed_by/claimed_at 租约栅栏）；
-- 人工案件候选恢复身份（确认前不替换账户正式恢复身份）。

CREATE TABLE password_reset_revocations_new (
    id                   TEXT PRIMARY KEY,
    account_id           TEXT NOT NULL REFERENCES mail_accounts(id),
    token_id             TEXT NOT NULL,
    ownership_epoch      INTEGER NOT NULL,
    credential_generation INTEGER NOT NULL,
    status               TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED',
                          'SUPERSEDED')),
    detail_json          TEXT,
    attempts             INTEGER NOT NULL DEFAULT 0,
    claimed_by           TEXT,
    claimed_at           TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
INSERT INTO password_reset_revocations_new
    (id, account_id, token_id, ownership_epoch,
     credential_generation, status, detail_json, attempts,
     created_at, updated_at)
SELECT id, account_id, token_id, ownership_epoch,
       credential_generation, status, detail_json, attempts,
       created_at, updated_at
FROM password_reset_revocations;
DROP TABLE password_reset_revocations;
ALTER TABLE password_reset_revocations_new
    RENAME TO password_reset_revocations;
CREATE INDEX idx_revocations_status
    ON password_reset_revocations (status, created_at);
CREATE INDEX idx_revocations_account
    ON password_reset_revocations (account_id, created_at);

ALTER TABLE recovery_cases ADD COLUMN candidate_identity_id TEXT;
