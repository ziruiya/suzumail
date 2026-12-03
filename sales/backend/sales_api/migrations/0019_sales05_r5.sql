-- SALES-05 R5（GPT R4 裁决 M-01-R1-R1-R1）：UNKNOWN 撤销责任
-- 释放的证据登记——与既有 executor_termination_records（改密
-- 执行锁）同构的撤销责任专用终止/隔离记录：记录绑定责任、账
-- 户与失联执行者，释放 REQUEUE 时同事务消费（consumed_at），
-- 未登记/错绑/已消费的证明一律不成立。
CREATE TABLE IF NOT EXISTS revocation_termination_records (
    id            TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL REFERENCES mail_accounts(id),
    obligation_id TEXT NOT NULL,
    executor      TEXT NOT NULL,  -- 记录针对的失联领取者 claimed_by
    kind          TEXT NOT NULL CHECK (kind IN ('TERMINATED', 'ISOLATED')),
    detail        TEXT NOT NULL,
    recorded_by   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    consumed_at   TEXT  -- REQUEUE 释放成功时同一事务内标记消费
);
CREATE INDEX IF NOT EXISTS idx_revocation_termination_obligation
    ON revocation_termination_records (obligation_id);

-- DONE 释放的撤销范围读回证据消费登记：同一份读回证据只许
-- 用于一次释放，落账后重复提交即拒绝。
CREATE TABLE IF NOT EXISTS revocation_release_evidence (
    evidence_ref  TEXT PRIMARY KEY,
    obligation_id TEXT NOT NULL,
    account_id    TEXT NOT NULL,
    executor      TEXT NOT NULL,
    resolution    TEXT NOT NULL
        CHECK (resolution IN ('REQUEUE', 'DONE', 'SUPERSEDED')),
    operator_id   TEXT NOT NULL,
    consumed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revocation_release_evidence_obligation
    ON revocation_release_evidence (obligation_id);
