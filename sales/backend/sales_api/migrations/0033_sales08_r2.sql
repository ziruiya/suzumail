-- SALES-08 R2 (D-1): account_remote_ops.op_kind CHECK 扩 'TIER_SYNC'：
-- 发信档位标记的远端同步（suzuTierL2 / suzuTierL3 写入账户
-- enabledPermissions）复用 remote_ops.claim 做账户级串行化，需要
-- 第六种 op_kind。按 0029 / 0031 先例整表重建，列集、数据、部分
-- 唯一索引逐一复刻，仅 CHECK 集合扩一值。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

CREATE TABLE account_remote_ops_new (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    op_kind TEXT NOT NULL CHECK (op_kind IN ('RENEWAL_APPLY', 'LIFECYCLE_ADVANCE', 'DELETION_EXECUTE', 'ENFORCE', 'QUOTA_GRANT', 'TIER_SYNC')),
    op_ref TEXT NOT NULL,
    executor TEXT NOT NULL,
    execution_epoch INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('INTENT', 'RUNNING', 'UNKNOWN', 'DONE', 'FAILED', 'MANUAL')),
    lease_expires_at TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT INTO account_remote_ops_new
    (id, account_id, op_kind, op_ref, executor, execution_epoch, state,
     lease_expires_at, detail_json, created_at, updated_at)
SELECT id, account_id, op_kind, op_ref, executor, execution_epoch, state,
       lease_expires_at, detail_json, created_at, updated_at
FROM account_remote_ops;

DROP TABLE account_remote_ops;
ALTER TABLE account_remote_ops_new RENAME TO account_remote_ops;

CREATE UNIQUE INDEX idx_account_remote_ops_pending ON account_remote_ops(account_id)
    WHERE state IN ('INTENT', 'RUNNING', 'UNKNOWN', 'MANUAL');

COMMIT;
-- 注：0031 起迁移后连接的 foreign_keys 保持 OFF（既有现状，
-- 本迁移不改变该净效果，避免改变全库连接级不变量）。
