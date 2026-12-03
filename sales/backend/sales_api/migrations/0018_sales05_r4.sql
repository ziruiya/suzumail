-- SALES-05 R4（GPT R3 裁决 M-01-R1-R1）：撤销责任状态集增加
-- UNKNOWN——租约过期只证明领取者失联，不证明其远端操作已停；
-- 过期 RUNNING 转 UNKNOWN 保护态，须运营核实后释放（复用
-- SALES-03 未知执行保护思路），自动重跑永不直接接管。

CREATE TABLE password_reset_revocations_new (
    id                   TEXT PRIMARY KEY,
    account_id           TEXT NOT NULL REFERENCES mail_accounts(id),
    token_id             TEXT NOT NULL,
    ownership_epoch      INTEGER NOT NULL,
    credential_generation INTEGER NOT NULL,
    status               TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED',
                          'SUPERSEDED', 'UNKNOWN')),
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
     claimed_by, claimed_at, created_at, updated_at)
SELECT id, account_id, token_id, ownership_epoch,
       credential_generation, status, detail_json, attempts,
       claimed_by, claimed_at, created_at, updated_at
FROM password_reset_revocations;
DROP TABLE password_reset_revocations;
ALTER TABLE password_reset_revocations_new
    RENAME TO password_reset_revocations;
CREATE INDEX idx_revocations_status
    ON password_reset_revocations (status, created_at);
CREATE INDEX idx_revocations_account
    ON password_reset_revocations (account_id, created_at);
