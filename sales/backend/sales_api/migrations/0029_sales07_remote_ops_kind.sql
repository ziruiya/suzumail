-- SALES-07-B/C：account_remote_ops 的 op_kind CHECK 放宽。
--
-- 0021 建表时 op_kind 只许 RENEWAL_APPLY / LIFECYCLE_ADVANCE /
-- DELETION_EXECUTE 三值。SALES-07 的来源隔离限制执行
-- （enforcement）复用 remote_ops.claim 串行化远端写操作，需要
-- 第四种 op_kind='ENFORCE'（TIER/ABUSE 限制落盘）。SQLite 不能
-- 原地改 CHECK，按 0020 先例整表重建：列集、数据、部分唯一索引
-- （0023 的 INTENT/RUNNING/UNKNOWN/MANUAL 全集）逐一复刻，仅
-- op_kind 的 CHECK 集合扩一值。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;

CREATE TABLE account_remote_ops_new (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id),
    op_kind TEXT NOT NULL CHECK (op_kind IN ('RENEWAL_APPLY', 'LIFECYCLE_ADVANCE', 'DELETION_EXECUTE', 'ENFORCE')),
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
PRAGMA foreign_keys=ON;
