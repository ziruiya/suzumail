-- SALES-07-B 发信冷启动台账（契约 §H）＋来源隔离的限制标记表。
--
-- mail_accounts 增列：
-- - tier_entered_at：进入当前档位的时刻（回填 created_at——存量账户
--   按开户日起算冷启动天数，不因本迁移重置）；
-- - next_eligible_at：下一次升档资格评估时刻（信息列，闸门以实时
--   计算为准）；
-- - risk_status：'OK' / 'BLOCKED'（存在未处理滥用/盗用/异常退信投诉/
--   中继警告或人工冻结时为 BLOCKED，阻断升档并驱动 emailSend 禁用）；
-- - last_abuse_at：最近一次风险事件时刻；
-- - manual_hold：运营人工冻结升档（1=冻结）；
-- - tier_change_reason：最近一次档位/风险状态变更原因；
-- - account_kind：'COMMERCIAL' 商业账户（默认）/ 'INTERNAL' 内部账户；
--   内部账户不套用冷启动、限购与自动封停（§H「内部账户单列」），
--   判定统一经 sending_tier.is_commercial_account。
ALTER TABLE mail_accounts ADD COLUMN tier_entered_at TEXT;
ALTER TABLE mail_accounts ADD COLUMN next_eligible_at TEXT;
ALTER TABLE mail_accounts ADD COLUMN risk_status TEXT NOT NULL DEFAULT 'OK';
ALTER TABLE mail_accounts ADD COLUMN last_abuse_at TEXT;
ALTER TABLE mail_accounts ADD COLUMN manual_hold INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mail_accounts ADD COLUMN tier_change_reason TEXT;
ALTER TABLE mail_accounts ADD COLUMN account_kind TEXT NOT NULL DEFAULT 'COMMERCIAL';

UPDATE mail_accounts SET tier_entered_at = created_at
WHERE tier_entered_at IS NULL;

-- 来源隔离的限制标记：TIER / ABUSE 各记自己实际落到远端的禁用集与
-- 主凭据冻结快照。生命周期（lifecycle）的限制簿记
-- （account_lifecycle_restrictions）只记它自己拥有的部分；本表来源
-- 落的禁用对 lifecycle 而言是「他人禁用」，其计划公式
-- desired=(current-owned)|required 天然保留，不互斗（SALES-07-C 口径）。
CREATE TABLE IF NOT EXISTS account_restriction_marks (
    account_id       TEXT NOT NULL REFERENCES mail_accounts(id),
    source           TEXT NOT NULL,          -- TIER / ABUSE
    disabled_json    TEXT NOT NULL DEFAULT '[]',  -- 本来源当前实际禁用的权限名
    freeze_applied   INTEGER NOT NULL DEFAULT 0,  -- 本来源是否已冻结主凭据
    expiry_before    TEXT,                   -- 冻结前主凭据 expiresAt 快照（ISO 或 NULL）
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (account_id, source)
);
