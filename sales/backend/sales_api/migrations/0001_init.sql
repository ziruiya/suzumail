-- SALES-01 初始 schema（契约 SUZUMAIL-SALES-V1.0 §B/§C/§E）
-- 金额一律整数分（minor）；时间一律 UTC ISO8601 文本。

CREATE TABLE IF NOT EXISTS pricing_tiers (
    pricing_version    TEXT NOT NULL,
    tier_code          TEXT NOT NULL,
    base_monthly_minor INTEGER NOT NULL,
    PRIMARY KEY (pricing_version, tier_code)
);

CREATE TABLE IF NOT EXISTS pricing_features (
    pricing_version TEXT NOT NULL,
    kind            TEXT NOT NULL,  -- dictionary / lucky（名单型特征；规则型特征在 pricing.py）
    value           TEXT NOT NULL,
    multiplier_bps  INTEGER NOT NULL,
    PRIMARY KEY (pricing_version, kind, value)
);

CREATE TABLE IF NOT EXISTS term_discounts (
    pricing_version TEXT NOT NULL,
    term_code       TEXT NOT NULL,  -- month / quarter / half / three_year
    months          INTEGER NOT NULL,
    discount_bps    INTEGER NOT NULL,
    PRIMARY KEY (pricing_version, term_code)
);

CREATE TABLE IF NOT EXISTS premium_inventory (
    normalized_address   TEXT PRIMARY KEY,
    inventory_policy     TEXT NOT NULL,  -- PUBLIC / PREMIUM_INQUIRY / RESERVED
    manual_monthly_minor INTEGER,
    minimum_term_months  INTEGER NOT NULL DEFAULT 1,
    display_enabled      INTEGER NOT NULL DEFAULT 0,
    pricing_version      TEXT,
    approved_by          TEXT,
    approved_at          TEXT,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    code        TEXT NOT NULL,
    version     INTEGER NOT NULL,
    quota_bytes INTEGER NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (code, version)
);

CREATE TABLE IF NOT EXISTS reserved_names (
    normalized_name TEXT NOT NULL,
    match_type      TEXT NOT NULL,  -- exact / prefix
    category        TEXT NOT NULL,
    reason          TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL,
    PRIMARY KEY (normalized_name, match_type)
);

CREATE TABLE IF NOT EXISTS address_inventory (
    normalized_address TEXT PRIMARY KEY,
    occupancy_type     TEXT NOT NULL,  -- account / alias / list / rental / reserved / tombstone / cooldown / premium ...
    occupancy_status   TEXT NOT NULL,
    source_ref         TEXT,
    source_version     TEXT,
    synced_at          TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_sync_state (
    id                      INTEGER PRIMARY KEY CHECK (id = 1),
    last_successful_sync_at TEXT,
    last_source_version     TEXT,
    last_error              TEXT
);

CREATE TABLE IF NOT EXISTS address_claims (
    normalized_address  TEXT PRIMARY KEY,
    claim_type          TEXT NOT NULL,  -- CHECKOUT / PAID_PROVISIONING / ACCOUNT / RESERVED / TOMBSTONE
    claim_phase         TEXT NOT NULL,  -- PRE_CHECKOUT / CHECKOUT
    claim_status        TEXT NOT NULL,  -- ACTIVE / RELEASED / EXPIRED / CONVERTED
    order_id            TEXT,
    account_id          TEXT,
    checkout_session_id TEXT,
    locked_at           TEXT NOT NULL,
    expires_at          TEXT,           -- NULL = 永不过期（已付款）
    updated_at          TEXT NOT NULL,
    version             INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS pricing_quotes (
    quote_id               TEXT PRIMARY KEY,
    normalized_address     TEXT NOT NULL,
    pricing_version        TEXT NOT NULL,
    base_monthly_minor     INTEGER NOT NULL,
    feature_multiplier_bps INTEGER NOT NULL,
    feature_kind           TEXT NOT NULL,  -- none / pure_numeric / dictionary / sequence / repeat / lucky / manual
    monthly_minor          INTEGER NOT NULL,
    term_code              TEXT NOT NULL,
    term_months            INTEGER NOT NULL,
    term_discount_bps      INTEGER NOT NULL,
    quoted_amount_minor    INTEGER NOT NULL,
    created_at             TEXT NOT NULL,
    quote_expires_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capacity_config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capacity_reservations (
    id                 TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL,
    order_id           TEXT,
    quota_bytes        INTEGER NOT NULL,
    status             TEXT NOT NULL,  -- RESERVED / PAID / RELEASED
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_capacity_res_status ON capacity_reservations (status);
CREATE INDEX IF NOT EXISTS idx_claims_status ON address_claims (claim_status);
