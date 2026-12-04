-- SALES-07-C 封停案件（契约 §H 封停状态机＋案件字段全集）。
--
-- abuse_status 与订阅/生命周期状态分开字段：封停不改 subscription
-- 状态、不延长租期、不删数据（§H）。状态机：
-- ACTIVE → SEND_RESTRICTED → SECURITY_LOCKED / ABUSE_SUSPENDED
--        → TERMINATION_PENDING → TERMINATED。
ALTER TABLE mail_accounts ADD COLUMN abuse_status TEXT NOT NULL DEFAULT 'ACTIVE';

CREATE TABLE IF NOT EXISTS abuse_cases (
    case_id           TEXT PRIMARY KEY,
    account_id        TEXT NOT NULL REFERENCES mail_accounts(id),
    trigger_type      TEXT NOT NULL,   -- RELAY_WARNING / BOUNCE_COMPLAINT / ABUSE_REPORT / TAKEOVER_SUSPECT / MANUAL
    evidence_ref      TEXT NOT NULL,   -- 证据引用（报告/警告标识，不含凭据材料）
    severity          TEXT NOT NULL,   -- LOW / MEDIUM / HIGH / CRITICAL
    case_status       TEXT NOT NULL,   -- OPEN / DECIDED / CLOSED
    restriction_scope TEXT NOT NULL,   -- NONE / SEND_RESTRICTED / SECURITY_LOCKED / ABUSE_SUSPENDED / TERMINATION_PENDING / TERMINATED
    restricted_at     TEXT,
    review_deadline   TEXT,            -- 复核期限（限制后 24h 内复核，§H）
    decision          TEXT,            -- UPHOLD / LIFT / TERMINATE
    decision_reason   TEXT,
    decided_by        TEXT,
    resolved_at       TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_abuse_cases_account
    ON abuse_cases (account_id, case_status);
CREATE INDEX IF NOT EXISTS idx_abuse_cases_open
    ON abuse_cases (case_status, review_deadline);
