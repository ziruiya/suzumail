-- SALES-01 R1 返工（GPT 裁决 M-01～M-07）

-- M-04：address_inventory 改复合主键（地址＋来源），内部占用与 Stalwart 占用并存取并集
CREATE TABLE IF NOT EXISTS address_inventory_new (
    normalized_address TEXT NOT NULL,
    occupancy_type     TEXT NOT NULL,
    occupancy_status   TEXT NOT NULL,
    source_ref         TEXT NOT NULL,
    source_version     TEXT,
    synced_at          TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (normalized_address, source_ref)
);
INSERT OR IGNORE INTO address_inventory_new
    (normalized_address, occupancy_type, occupancy_status, source_ref, source_version, synced_at, updated_at)
    SELECT normalized_address, occupancy_type, occupancy_status,
           COALESCE(source_ref, 'unknown'), source_version, synced_at, updated_at
    FROM address_inventory;
DROP TABLE address_inventory;
ALTER TABLE address_inventory_new RENAME TO address_inventory;

-- M-01：锁名增加「资金未决」持久化标志（未决时不得过期释放/复用）
ALTER TABLE address_claims ADD COLUMN funds_unresolved INTEGER NOT NULL DEFAULT 0;

-- M-05：规则型乘数纳入版本化定义（纯数字/连续/重复）
CREATE TABLE IF NOT EXISTS pricing_rules (
    pricing_version TEXT NOT NULL,
    rule_code       TEXT NOT NULL,  -- pure_numeric / sequence / repeat
    multiplier_bps  INTEGER NOT NULL,
    PRIMARY KEY (pricing_version, rule_code)
);

-- M-05：报价快照补齐套餐/币种/配额绑定
ALTER TABLE pricing_quotes ADD COLUMN plan_code TEXT;
ALTER TABLE pricing_quotes ADD COLUMN plan_version INTEGER;
ALTER TABLE pricing_quotes ADD COLUMN quota_bytes INTEGER;
ALTER TABLE pricing_quotes ADD COLUMN currency TEXT;
