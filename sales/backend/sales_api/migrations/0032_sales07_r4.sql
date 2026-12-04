-- SALES-07 R4 返工（R3 裁决 M02_PREEXISTING_RESTRICTION_PROVENANCE）：
-- 远端既存限制来源台账。远端在任何销售侧来源施加之前就已存在的
-- 禁用权限（管理员在 Stalwart 侧独立设置等），不属于任何销售侧
-- 来源（lifecycle owned / TIER / ABUSE marks / admin_holds 均无
-- 登记）：ENFORCE 首次观察到「远端已禁用但无人认领」的权限时
-- 记入本台账，此后任何来源的需求增减都不许把台账内的权限从
-- 远端目标集里减掉；台账条目只在该权限既不在远端现状、也不被
-- 任一来源现行需求要求时才修剪（外部持有者自行解除且无人需要
-- 时不许凭台账把它重新禁用回去）。
CREATE TABLE IF NOT EXISTS account_preexisting_restrictions (
    account_id TEXT PRIMARY KEY,
    disabled_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
