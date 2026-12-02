-- SALES-05 R2 返工（GPT R1 裁决 M-01/M-03/M-04）：
-- 1) password_reset_revocations：改密成功后持久化的撤销责任
--    （M-01）——与改密收敛同一事务登记，进程重启后可发现未完成
--    撤销并安全重跑；重跑不依赖用户明文密码。
-- 2) recovery_cases 重建：状态集增加 AWAITING_REVOCATION
--    （M-04：改密完成但撤销未完成时不得完整关案），并增加
--    verification_evidence_ref 列（M-03：人工核验批准必须关联
--    可追溯的核验证据引用）。

CREATE TABLE IF NOT EXISTS password_reset_revocations (
    id                   TEXT PRIMARY KEY,
    account_id           TEXT NOT NULL REFERENCES mail_accounts(id),
    token_id             TEXT NOT NULL,
    ownership_epoch      INTEGER NOT NULL,
    credential_generation INTEGER NOT NULL,
    status               TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'DONE', 'FAILED')),
    detail_json          TEXT,   -- 撤销腿结果＋登录核验分类（分开记录）
    attempts             INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revocations_status
    ON password_reset_revocations (status, created_at);
CREATE INDEX IF NOT EXISTS idx_revocations_account
    ON password_reset_revocations (account_id, created_at);

CREATE TABLE IF NOT EXISTS recovery_cases_new (
    case_id                   TEXT PRIMARY KEY,
    account_id                TEXT NOT NULL REFERENCES mail_accounts(id),
    ownership_epoch           INTEGER NOT NULL,
    contact_email             TEXT NOT NULL,
    evidence_types            TEXT NOT NULL,
    verification_result       TEXT,
    verification_evidence_ref TEXT,
    operator_id               TEXT,
    approved_at               TEXT,
    executed_at               TEXT,
    token_id                  TEXT,
    session_revocation_result TEXT,
    status                    TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'APPROVED', 'EXECUTED',
                           'AWAITING_REVOCATION', 'COMPLETED', 'REJECTED')),
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);
INSERT INTO recovery_cases_new (
    case_id, account_id, ownership_epoch, contact_email, evidence_types,
    verification_result, verification_evidence_ref, operator_id,
    approved_at, executed_at, token_id, session_revocation_result,
    status, created_at, updated_at
)
SELECT case_id, account_id, ownership_epoch, contact_email, evidence_types,
       verification_result, NULL, operator_id,
       approved_at, executed_at, token_id, session_revocation_result,
       status, created_at, updated_at
FROM recovery_cases;
DROP TABLE recovery_cases;
ALTER TABLE recovery_cases_new RENAME TO recovery_cases;
CREATE INDEX IF NOT EXISTS idx_recovery_cases_account
    ON recovery_cases (account_id, created_at);
