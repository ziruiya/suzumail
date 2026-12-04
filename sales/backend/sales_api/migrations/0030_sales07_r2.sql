-- SALES-07 R2 返工（R1 裁决 M-01/M-02/M-04/M-06）：
-- 1) account_freeze_holds：主凭据冻结的「独立需求并集」台账。
--    冻结不再由单个模块用自己的快照维护：每个来源（LIFECYCLE 由
--    lifecycle 自身簿记承载，本表承载 TIER/ABUSE 两来源）在本表
--    登记自己的冻结需求与共同的原始过期快照（original_expiry＝
--    首个冻结者捕获的冻结前值，后来者采纳同一值，永不覆盖）。
--    远端冻结的存续＝任一需求仍在（含 lifecycle 簿记）；解除顺序
--    因此与来源无关（M-02）。
-- 2) account_risk_sources：冷启动风险阻断的来源独立保存（M-04）。
--    risk_status='BLOCKED' 是全部未清来源的卷积：登记一个来源只
--    增不清，解除一个来源只清该来源，全部来源清完才置 OK；
--    中继警告/异常退信/滥用案件互不代偿。
-- 3) quota_grants：人工提额台账（M-06）。提额不是改一个字段：
--    登记（PENDING_REMOTE）→ 权益账本（订阅 quota_bytes）与
--    mail_accounts 同步 → Stalwart 实际配额写入并读回核验后才
--    APPLIED；无远端执行时只登记、不冒称完成。
CREATE TABLE IF NOT EXISTS account_freeze_holds (
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id),
    source          TEXT NOT NULL,   -- TIER / ABUSE
    original_expiry TEXT,            -- 冻结前主凭据过期值（并集共享，NULL＝原本无过期）
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, source)
);

CREATE TABLE IF NOT EXISTS account_risk_sources (
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    source_key TEXT NOT NULL,        -- 如 ABUSE_CASE:<case_id> / RELAY_WARNING / BOUNCE_SPIKE
    reason     TEXT,
    created_at TEXT NOT NULL,
    cleared_at TEXT,
    cleared_by TEXT,
    PRIMARY KEY (account_id, source_key)
);
CREATE INDEX IF NOT EXISTS idx_risk_sources_active
    ON account_risk_sources (account_id, cleared_at);

CREATE TABLE IF NOT EXISTS quota_grants (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id),
    delta_bytes     INTEGER NOT NULL,
    old_quota_bytes INTEGER NOT NULL,
    new_quota_bytes INTEGER NOT NULL,
    actor           TEXT NOT NULL,
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL,   -- PENDING_REMOTE / APPLIED / FAILED
    created_at      TEXT NOT NULL,
    applied_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_quota_grants_account
    ON quota_grants (account_id, created_at);
