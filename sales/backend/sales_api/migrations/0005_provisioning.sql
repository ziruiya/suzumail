-- SALES-02 开户链 schema（契约 §D 数据模型子集 / §E 自动开通与凭据安全）
-- 金额一律整数分（minor）；配额一律字节整数；时间一律 UTC ISO8601 文本。
-- 本批只建本批拥有的表：customers / orders / credential_presets /
-- recovery_identities / verification_tokens / notification_outbox /
-- mail_accounts / subscriptions / entitlement_ledger / provisioning_jobs /
-- provisioning_steps / audit_events。
-- payment_attempts / payment_events / refunds 归 SALES-03，不在此建。

CREATE TABLE IF NOT EXISTS customers (
    id         TEXT PRIMARY KEY,          -- 独立 UUID，邮箱地址不作永久主键（§D）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recovery_identities (
    id          TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    email       TEXT NOT NULL,            -- 恢复邮箱（规范化小写）
    verified_at TEXT,                     -- NULL = 未验证；无验证不得绑账户/找回
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_email ON recovery_identities (email);

CREATE TABLE IF NOT EXISTS verification_tokens (
    id                  TEXT PRIMARY KEY,
    recovery_identity_id TEXT NOT NULL REFERENCES recovery_identities(id),
    purpose             TEXT NOT NULL,    -- RECOVERY_EMAIL_VERIFY
    token_hash          TEXT NOT NULL,    -- 只存 SHA-256 摘要，原文只出现在待发邮件里
    expires_at          TEXT NOT NULL,
    consumed_at         TEXT,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vtok_hash ON verification_tokens (token_hash);

CREATE TABLE IF NOT EXISTS orders (
    order_no             TEXT PRIMARY KEY,  -- SM＋32 位大写十六进制（§D）
    order_type           TEXT NOT NULL,     -- PURCHASE / RENEWAL
    customer_id          TEXT NOT NULL REFERENCES customers(id),
    normalized_address   TEXT NOT NULL,     -- 本地名（不含域名）
    account_id           TEXT,              -- 开通后回填 mail_accounts.id
    plan_code            TEXT NOT NULL,     -- 计划快照（下单时冻结）
    plan_version         INTEGER NOT NULL,
    duration_months      INTEGER NOT NULL,
    amount_minor         INTEGER NOT NULL,
    currency             TEXT NOT NULL,
    quota_bytes          INTEGER NOT NULL,
    order_status         TEXT NOT NULL,     -- §D 订单主状态机
    payment_status       TEXT NOT NULL,     -- UNPAID / UNKNOWN / PAID / REFUND_PENDING / PARTIALLY_REFUNDED / REFUNDED
    fulfillment_status   TEXT NOT NULL,     -- NOT_STARTED / PROVISIONING / COMPLETED / PROVISION_FAILED / MANUAL_REVIEW
    refund_status        TEXT NOT NULL,     -- NONE / PENDING / REFUNDED / FAILED
    idempotency_key      TEXT NOT NULL UNIQUE,
    checkout_session_id  TEXT,
    recovery_identity_id TEXT REFERENCES recovery_identities(id),
    capacity_reservation_id TEXT,
    terms_version        TEXT,
    privacy_version      TEXT,
    terms_accepted_at    TEXT,
    payment_deadline     TEXT,
    paid_at              TEXT,
    activated_at         TEXT,
    completed_at         TEXT,
    version              INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_address ON orders (normalized_address);

CREATE TABLE IF NOT EXISTS credential_presets (
    order_id     TEXT PRIMARY KEY REFERENCES orders(order_no),
    phc_hash     TEXT,                    -- PHC 字符串（强盐哈希）；销毁后置 NULL
    algorithm    TEXT NOT NULL,           -- argon2id / pbkdf2-sha256
    state        TEXT NOT NULL,           -- STORED / CONSUMED / DESTROYED
    created_at   TEXT NOT NULL,
    consumed_at  TEXT,
    destroyed_at TEXT
);

CREATE TABLE IF NOT EXISTS mail_accounts (
    id                   TEXT PRIMARY KEY,  -- Sales 侧 UUID
    normalized_address   TEXT NOT NULL UNIQUE,
    stalwart_principal_id TEXT NOT NULL,
    customer_id          TEXT NOT NULL REFERENCES customers(id),
    order_id             TEXT NOT NULL REFERENCES orders(order_no),
    recovery_identity_id TEXT REFERENCES recovery_identities(id),
    quota_bytes          INTEGER NOT NULL,
    capacity_generation  INTEGER,           -- 本账户承诺进入 committed 记账时的交接代次
    ownership_epoch      INTEGER NOT NULL DEFAULT 1,
    sending_tier         TEXT NOT NULL DEFAULT 'L1',  -- §H 冷启动档位（执行接线归 SALES-07）
    status               TEXT NOT NULL,     -- ACTIVE
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id),
    order_id        TEXT NOT NULL REFERENCES orders(order_no),
    plan_code       TEXT NOT NULL,
    plan_version    INTEGER NOT NULL,
    quota_bytes     INTEGER NOT NULL,
    starts_at       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    status          TEXT NOT NULL,          -- ACTIVE
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entitlement_ledger (
    id              TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL REFERENCES mail_accounts(id),
    order_id        TEXT NOT NULL REFERENCES orders(order_no),
    entry_type      TEXT NOT NULL,          -- PROVISION
    quota_bytes     INTEGER NOT NULL,
    starts_at       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,   -- '<order_no>:PROVISION'，权益只记一次
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provisioning_jobs (
    job_id                TEXT PRIMARY KEY,
    order_id              TEXT NOT NULL UNIQUE REFERENCES orders(order_no),
    operation_id          TEXT NOT NULL,
    target_address        TEXT NOT NULL,    -- 本地名
    expected_account_ref  TEXT,             -- 开通后回填 mail_accounts.id
    stalwart_principal_id TEXT,
    current_step          TEXT NOT NULL DEFAULT 'QUEUED',
    job_status            TEXT NOT NULL,    -- PENDING / RUNNING / RETRY_WAIT / SUCCEEDED / FAILED / UNKNOWN / MANUAL_REVIEW
    attempt_count         INTEGER NOT NULL DEFAULT 0,
    next_retry_at         TEXT,
    lease_owner           TEXT,
    lease_expires_at      TEXT,
    execution_epoch       INTEGER NOT NULL DEFAULT 0,
    last_error_code       TEXT,
    last_error_at         TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provisioning_steps (
    job_id     TEXT NOT NULL REFERENCES provisioning_jobs(job_id),
    step_no    INTEGER NOT NULL,
    step_name  TEXT NOT NULL,
    status     TEXT NOT NULL,               -- OK / FAILED / SKIPPED
    detail     TEXT,                        -- JSON 摘要（脱敏：不含密码/哈希/令牌）
    at         TEXT NOT NULL,
    PRIMARY KEY (job_id, step_no)
);

CREATE TABLE IF NOT EXISTS notification_outbox (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,             -- RECOVERY_VERIFY / PROVISIONED_WELCOME
    recipient    TEXT NOT NULL,
    payload_json TEXT NOT NULL,             -- 发送后由调度器抹除其中的一次性令牌
    status       TEXT NOT NULL,             -- PENDING / SENT / FAILED
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    sent_at      TEXT
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          TEXT PRIMARY KEY,
    actor       TEXT NOT NULL,              -- system / worker:<id> / operator:<id>
    event_type  TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_subject ON audit_events (subject_ref);
