-- SALES-01 R2 返工（GPT 裁决 M-04-R1 / M-05-R1 / M-07-R1）

-- M-04-R1：同步尝试健康（失败须毒化新鲜度，superseded 除外）
ALTER TABLE inventory_sync_state ADD COLUMN last_attempt_at TEXT;
ALTER TABLE inventory_sync_state ADD COLUMN last_attempt_ok INTEGER;

-- M-05-R1：人工价绑定价格版本（列在 0001 已存在，存量 NULL 行回填当前版本）
UPDATE premium_inventory SET pricing_version='2026-12-02.1'
 WHERE pricing_version IS NULL;

-- M-05-R1：普通档位最低租期纳入价格版本定义
CREATE TABLE IF NOT EXISTS pricing_tier_policies (
    pricing_version     TEXT NOT NULL,
    tier_code           TEXT NOT NULL,
    minimum_term_months INTEGER NOT NULL,
    PRIMARY KEY (pricing_version, tier_code)
);

-- M-07-R1：升级强制重关销售（旧库 sales_enabled=true 不得沿袭，运营重新开启）
UPDATE capacity_config SET value='false' WHERE key='sales_enabled';

-- M-07-R1：容量交接原语（已付预留 → 账户承诺）
ALTER TABLE capacity_reservations ADD COLUMN handover_account_id TEXT;
