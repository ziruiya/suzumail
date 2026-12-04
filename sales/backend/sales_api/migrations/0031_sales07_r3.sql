-- SALES-07 R3 返工（R2 裁决 M-05-R3 / M-06-R1）：
-- 1) tombstones.purged_at / purge_verified_at 改可空。0021 建表
--    时两列 NOT NULL，恢复过滤（backup.apply_restore_filter）为
--    了落墓碑被迫在远端清除未经证明时就填值——以销售库状态冒充
--    清除证据（M-05-R3）。改可空后：过滤只中和销售侧状态，两列
--    保持 NULL，远端清除验证归 SALES-08。既有行数据原样保留。
-- 2) account_remote_ops.op_kind CHECK 扩 'QUOTA_GRANT'：人工提额
--    的远端执行复用 remote_ops.claim 做账户级串行化（M-06-R1），
--    需要第五种 op_kind。按 0029 先例整表重建，列集、数据、部分
--    唯一索引逐一复刻，仅 CHECK 集合扩一值。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

CREATE TABLE tombstones_new (
    id TEXT PRIMARY KEY,
    normalized_address TEXT NOT NULL,
    former_account_id TEXT NOT NULL,
    former_principal_id TEXT NOT NULL,
    ownership_epoch INTEGER NOT NULL,
    deleted_at TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reuse_allowed INTEGER NOT NULL DEFAULT 1,
    purged_at TEXT,
    purge_verified_at TEXT,
    release_approved_at TEXT,
    deletion_case_id TEXT,
    operator TEXT,
    UNIQUE (normalized_address, ownership_epoch)
);

INSERT INTO tombstones_new
    (id, normalized_address, former_account_id, former_principal_id,
     ownership_epoch, deleted_at, reason_code, reuse_allowed,
     purged_at, purge_verified_at, release_approved_at,
     deletion_case_id, operator)
SELECT id, normalized_address, former_account_id, former_principal_id,
       ownership_epoch, deleted_at, reason_code, reuse_allowed,
       purged_at, purge_verified_at, release_approved_at,
       deletion_case_id, operator
FROM tombstones;

DROP TABLE tombstones;
ALTER TABLE tombstones_new RENAME TO tombstones;

CREATE TABLE account_remote_ops_new (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    op_kind TEXT NOT NULL CHECK (op_kind IN ('RENEWAL_APPLY', 'LIFECYCLE_ADVANCE', 'DELETION_EXECUTE', 'ENFORCE', 'QUOTA_GRANT')),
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
