# SALES-07 R4 证据索引（可独立读回正本）

基线：2e05bfc3（R3）　候选 SHA 见送审包与工作日志（本文件随候选同批提交）。
范围：R3 裁决冻结的 4 个 P0 子残余——M02_PREEXISTING_
RESTRICTION_PROVENANCE、M05_AUTHORITY_WRITE_FAIL_CLOSED、
M05_UNPROVEN_PURGE_GATE、M06_QUOTA_UNCERTAIN_EXECUTION。

## 测试日志（原始输出，未删改）

- `pytest-py313-full.log`：Python 3.13 全量——562 passed
  （R3 基线 553＋R4 新增 9）。
- `pytest-py312-full.log`：Python 3.12 全量——562 passed。

## 新增专项测试（tests/test_sales07_r4.py，9 项）

- M-02：test_abuse_demand_does_not_claim_preexisting_
  restriction（R3 反例原文：远端既存 emailSend 禁用→ABUSE
  同禁→LIFT 后既存限制保留、台账归属断言、plan 前后态断言）；
  test_preexisting_pruned_after_external_release（外部自行解
  除＋无人需要→台账修剪、无关新需求不凭台账重禁）。
- M-05a：test_record_append_never_creates_ledger；
  test_record_append_replaced_file_fails_closed；
  test_record_append_after_init_and_ledger_loss（初始化后追
  加/幂等照旧、账本丢失后 fail-closed 不重建）。
- M-05b：test_verify_restore_blocked_by_unproven_purge
  （复活空、权威无误、ok 仍被未证明清除阻断并逐条列出；清
  除证明落账后放行）。
- M-06：test_quota_uncertain_write_holds_until_resolved_
  applied（R3 反例原文全链：迟到写落地→UNKNOWN 保持→B 被
  互斥拦下→reconcile 只停 MANUAL→无证据裁决被拒→终止记录
  ＋新鲜读回 APPLIED 收敛→B 执行且终值 2000）；
  test_quota_write_never_landed_resolves_not_applied（写未落
  地→reconcile 保 UNKNOWN→NOT_APPLIED 收敛→台账仍
  PENDING_REMOTE→重跑成功）；
  test_quota_prewrite_failure_still_failed（写前失败维持
  FAILED＋op DONE 的既有口径）。

## 既有测试差分逐条说明（D6 口径）

口径变更只落在四项残余自身范围；除下列各条外，既有测试零
改动、无断言删除/弱化。

1. 迁移期望清单（仓库惯例，新迁移必须同步）：test_sales06_
   r2.py、test_sales06_rework_r3.py、test_sales06_rework_
   r4.py、test_sales06_rework_r5.py 的 migrate() 期望列表尾
   部追加 "0032_sales07_r4"。
2. test_sales07_r2.py::test_authority_record_catches_pre_
   deletion_backup：record 前新增 initialize_authority 一行
   （追加不再建账）；末断言按 M05_UNPROVEN_PURGE_GATE 改写
   ——原 `assert result["ok"]` 改为：resurrections == []、
   ok is False、unproven_purges == [acct-victim]（过滤墓碑
   清除未证明，硬门必须阻断；这是本批被裁决点名补的门，不
   是断言弱化）。
3. test_sales07_r2.py::test_deletion_completion_registers_
   authority：env 指向的账本在删除流前新增 initialize_
   authority 一行（部署初始化），登记断言不变。
4. test_sales07_r2.py::test_e3_enqueued_on_renewal_manual_
   review：删除前置前新增默认账本 initialize_authority
   （部署口径），M-07 行为断言不变；文件头新增 pathlib 导入。
5. test_sales07_r3.py::test_deletion_registers_authority_
   by_default：整体改写为 R4 口径——未初始化默认账本时
   execute_deletion 抛 FileNotFoundError、账户不落定
   DELETED、账本文件不被顺带创建；显式 initialize 后经
   settle_deletion 收敛、登记 1 条断言不变。
6. test_sales06_lifecycle.py::active 夹具：新增权威账本部
   署初始化（默认路径）；test_sales06_r2.py 与 test_sales06_
   rework_r4.py 自其导入该夹具，故首轮全量暴露的 7 个
   SALES-06 删除流失败（lifecycle ×2、r2 ×3、rework_r4 ×2）
   在此一处修复，删除行为断言零改动。

## 实现落点（供独立读回差分）

- sales_api/migrations/0032_sales07_r4.sql（新表
  account_preexisting_restrictions）。
- sales_api/enforcement.py：load_preexisting/
  _save_preexisting；apply_source_restrictions 的台账计算与
  desired_total 并入；plan 的 preexisting_before/after；
  _converge_plan 收敛台账（旧 plan 无键不动）。
- sales_api/backup.py：record_authoritative_deletion 改
  create=False；verify_restore 新增 unproven_purges 收集与
  ok 硬门。
- sales_api/ops_admin.py：apply_quota_grant 的 plan/owns/
  UNKNOWN 纪律；新增 reconcile_quota_grant_op。
- sales_api/lifecycle.py：reconcile_remote_ops 的
  QUOTA_GRANT 分发；resolve_remote_op 对 QUOTA_GRANT 的配
  额口径双重验证（APPLIED/NOT_APPLIED）与 APPLIED 同事务
  收敛（quota_grants=APPLIED＋op DONE＋审计）。
