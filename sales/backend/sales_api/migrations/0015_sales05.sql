-- SALES-05：改密执行锁的人工解除证据收紧 + 无恢复邮箱人工核验案件。
--
-- executor_termination_records：人工解除改密执行锁的唯一有效证据。
-- 一条记录 = 一次受控的终止/隔离处置，绑定具体账户与当时的执行者
-- （令牌 id）；解除事务内被消费（consumed_at），不得复用。任意文本
-- 不再构成证据（GPT SALES-03 R6 附言的运营纪律落代码）。
CREATE TABLE IF NOT EXISTS executor_termination_records (
    id            TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL REFERENCES mail_accounts(id),
    executor      TEXT NOT NULL,  -- 记录针对的 password_reset_executor（令牌 id）
    kind          TEXT NOT NULL CHECK (kind IN ('TERMINATED', 'ISOLATED')),
    detail        TEXT NOT NULL,
    recorded_by   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    consumed_at   TEXT  -- 解除成功时同一事务内标记消费
);
CREATE INDEX IF NOT EXISTS idx_termination_account
    ON executor_termination_records (account_id, created_at);

-- recovery_cases：账户无（可用）恢复邮箱时的人工核验找回登记。
-- 字段口径按契约 SUZUMAIL-SALES-V1.0 §G：证据类型、核验结论、操作者、
-- 批准/执行时间与会话撤销结果全部落盘；执行 = 向联系邮箱签发普通
-- PASSWORD_RESET 令牌走既有确认链，不另开后门。
CREATE TABLE IF NOT EXISTS recovery_cases (
    case_id                   TEXT PRIMARY KEY,
    account_id                TEXT NOT NULL REFERENCES mail_accounts(id),
    ownership_epoch           INTEGER NOT NULL,
    contact_email             TEXT NOT NULL,
    evidence_types            TEXT NOT NULL,  -- JSON 数组：运营核验的证据类型
    verification_result       TEXT,           -- NULL=未核验；VERIFIED / REJECTED
    operator_id               TEXT,
    approved_at               TEXT,
    executed_at               TEXT,
    token_id                  TEXT,
    session_revocation_result TEXT,           -- JSON：执行后回填的撤销结果
    status                    TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'APPROVED', 'EXECUTED', 'COMPLETED', 'REJECTED')),
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_cases_account
    ON recovery_cases (account_id, created_at);
