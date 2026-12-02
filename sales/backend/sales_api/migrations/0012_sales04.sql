-- SALES-04 前端批：首页展示池、Web 会话、账户访问令牌、限流事件。
--
-- featured_inventory（契约 §I-05）：首页靓号展示池。状态
-- FEATURED / TEMP_HELD / RENTED / DISABLED / INELIGIBLE；定案为
-- 自动下架＋人工指定补位（不自动补位）。价格不落本表——卡片价格
-- 一律实时取正式价格引擎（pricing.compute_monthly / quote）。
CREATE TABLE IF NOT EXISTS featured_inventory (
    id                TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL UNIQUE,
    display_status    TEXT NOT NULL,   -- FEATURED / TEMP_HELD / RENTED / DISABLED / INELIGIBLE
    display_priority  INTEGER NOT NULL DEFAULT 0,
    feature_category  TEXT,            -- 展示标签（简短特征说明，如「吉利组合」）
    enabled_at        TEXT,
    disabled_at       TEXT,
    disabled_reason   TEXT,
    created_by        TEXT,
    updated_by        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 1
);

-- Web 会话（售卖站独立会话，不设宽域 Cookie；只存结账/验证/续租
-- 授权等流程状态，不存密码与支付凭据）。
CREATE TABLE IF NOT EXISTS web_sessions (
    id          TEXT PRIMARY KEY,
    data_json   TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 账户访问令牌（契约 §G 找回密码 + §F 续租身份确认）：与
-- verification_tokens（恢复邮箱验证专用）分开——本表令牌绑定
-- account_id + ownership_epoch + 恢复身份，原文只出现在待发邮件
-- payload 里，库里只存 SHA-256 摘要；一次性、15 分钟有效。
CREATE TABLE IF NOT EXISTS account_access_tokens (
    id                   TEXT PRIMARY KEY,
    account_id           TEXT NOT NULL REFERENCES mail_accounts(id),
    recovery_identity_id TEXT NOT NULL REFERENCES recovery_identities(id),
    purpose              TEXT NOT NULL,  -- PASSWORD_RESET / RENEWAL_ACCESS
    ownership_epoch      INTEGER NOT NULL,
    token_hash           TEXT NOT NULL,
    expires_at           TEXT NOT NULL,
    consumed_at          TEXT,
    failed_attempts      INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_aat_hash ON account_access_tokens (token_hash);
CREATE INDEX IF NOT EXISTS idx_aat_account ON account_access_tokens (account_id, purpose);

-- 限流事件（契约 §G-05 / §H 的 HTTP 层计数依据）：只记桶+主体+时刻，
-- 不记请求内容。
CREATE TABLE IF NOT EXISTS rate_limit_events (
    id         TEXT PRIMARY KEY,
    bucket     TEXT NOT NULL,
    subject    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rle_lookup ON rate_limit_events (bucket, subject, created_at);
