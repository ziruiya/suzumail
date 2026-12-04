# SALES-08 联合验收 — 回归与硬门部分 SUMMARY（s08b 线，2026-12-04）

候选：UMIDORI /root/sales07-work HEAD 9ab2ad1（与 GitHub main 6a244df7 内容等价，任务给定）。
执行：全部在 s08b- 前缀容器（127.0.0.1 绑定/容器内端口），未动生产 Sakura、未动 s08a- 与既有栈。

## 1. 双环境全量回归 — PASS（基线未破）
- full-py312/pytest-full.log：**562 passed**，rc=0（基线 562，差分 0）
- full-py313/pytest-full.log：**562 passed**，rc=0（基线 562，差分 0）
- 无新增/删改测试，既有断言未动（git status 仅 __pycache__/egg-info 噪声）。

## 2. §J-03 三条强制异常链 — 全 PASS
- 支付失败链（j03-payfail/）：活体 test_stack 收银台 /fail → 订单 PENDING_PAYMENT、fulfillment NOT_STARTED、APPLIED 事件 0、开通任务 0、账户 0（live-results.json: payfail_cashier_fail）。网关拒单/超时/对账释放由 targeted-py313.log 中 test_sales03_payments（test_attempt_gateway_reject_then_new_attempt_new_trade_no、test_reconcile_expires_after_deadline_then_late_payment、test_notify_non_success_status_acked_without_effect 等）覆盖。
- 重复通知链（j03-duplicate/）：活体同一合法付款事件先单发 1 次＋并发 20 次（共 21 次）全回 200 "success"；APPLIED 事件恰 1、开通任务恰 1、账户恰 1、订单 COMPLETED（live-results.json: duplicate_notify_concurrent_20）。另 targeted 中 test_sales03_concurrency 三场并发×20 与 test_notify_replay_20x_idempotent 通过。
- 开通失败链（j03-provision-fail/）：targeted 中 test_provisioning 的 test_transport_failure_then_retry_succeeds、test_lost_create_response_adopted_not_rebuilt、test_retry_exhaustion_fails_with_alert、test_foreign_account_never_overwritten 全过；kill-9 租约恢复见 §J-04（j04/inproc-results.json: kill9_lease_recovery）。

## 3. §J-04 硬门（测试栈可证部分）— 全 PASS
- 靓号并发预锁：活体 20 并发 POST /preclaims 同址 888 → 恰 1 个 200、19 个 409、ACTIVE 锁恰 1（live-results.json: featured_preclaim_concurrency_20）。付款后下架/预锁过期恢复展示：targeted test_sales04_featured（test_rented_auto_delists_and_no_auto_refill、test_temp_held_hides_and_restores）通过。
- 迟到付款：targeted test_sales03_payments::test_reconcile_expires_after_deadline_then_late_payment 与 test_sales03_payments.py:337 LATE_PAYMENT_REVIEW 断言通过（全量 562 内含）。
- 伪造支付：活体错签名/错金额/错 pid/零元金额四种（均用真实登记交易号隔离单一缺陷）全回 "fail"、订单未付、任务/账户 0（live-results.json: forged_notify_rejected）。构造教训：自造 trade_no 会先撞 REJECTED_CONFLICT（与 mapi 登记交易号不一致，live-run.log 首跑 DEBUG 有据）——属契约正确拒绝，非缺陷。
- kill -9 恢复：子进程领取开通任务后被 SIGKILL，任务停 RUNNING（租约人 s08b-dead-worker）；租约过期后 run_due_jobs 接管 → SUCCEEDED，远端账户恰 1、订阅 1、权益台账 1，重跑不重复（j04/inproc-results.json: kill9_lease_recovery）。
- 找回不枚举/令牌不可重用/旧会话处置：引用 SALES-05 已签收证据；本轮抽验 = targeted test_sales05_recovery.py 全过（在 83 passed 内）。
- 到期/续租边界：引用 SALES-06 已签收；本轮抽验 = targeted test_sales06_lifecycle.py 全过。
- 独立数据库：j04/code-scan.log — sales_api/ 内 "xboard" 命中 0、用户同步类命中 0；销售库为自有 SQLite（db.connect/migrate 独立迁移链至 0032）。
- 无免费原则：code-scan.log — trial/gift 命中 0（唯一 "试用" 命中为 payments.py 注释「测试用假网关」的子串误报）；价表地板 len5plus ¥9.90 起、len1_digit ¥199 起，无零元档；活体零元金额通知被拒（forged zero_amount）。
- 内部账户免疫：j04/inproc-results.json: internal_account_immune — INTERNAL 账户（400 天龄、无商业订阅）经 run_lifecycle 后仍 ACTIVE、tier evaluate=skipped、生命周期计数全 0。
- 商业数据备份恢复（销售库侧）：j04/inproc-results.json: backup_restore_consistency — create_snapshot + verify_snapshot_file=True + verify_restore ok=True、resurrections=[]；恢复库 orders=1、recovery_identities=1 与清单台账一致。
- 宿主资源闸门：j04/inproc-results.json: capacity_disk_threshold — 磁盘近满（100GB 总/剩 1B）admit 被拒（DISK_THRESHOLD），正常盘放行；另压测中实证：测试栈 200GB 假盘在约 9 单×20GB 已承诺后建单被 CAPACITY 准入拒绝（live-run.log 首轮 pressure 记录）。

## 4. 压力测试（pressure/，测试栈规模）
- 可用性查询：300 请求 / 30 并发，错误 0，吞吐 50.2 rps，p95 2.65s，mean 0.54s（2 CPU 容器＋同进程后台 worker 条件下的保守值）。
- 建单接口：全新栈 6 并发建单 6/6 成功，p95 1.52s。
- 投影新鲜度门：j04/inproc-results.json: projection_staleness_gate — 同步回拨 300 秒后 availability 由 AVAILABLE 转 UNKNOWN_STALE，锁名被拒（INVENTORY_STALE），符合 120 秒门。

## 证据文件
- full-py312/pytest-full.log、full-py313/pytest-full.log（原始全量日志）
- targeted-py313.log（定向 9 文件 83 passed 原始日志）
- live-run.log、live-results.json（活体链原始输出与结构化结果；含首轮脚本缺陷的 DEBUG 记录，未删改）
- live-stack/sales.db、live-stack/mailbox.jsonl、live-stack2/（活体栈数据快照）
- j04/inproc-run.log、j04/inproc-results.json、j04/code-scan.log
- scripts/s08b_inproc.py、scripts/s08b_live.py（本轮自写验收脚本，非产品代码，未提交）

## 缺陷
- 产品缺陷：无。
- 验收脚本自身缺陷 3 处（均已修正重跑，原始失败记录保留在 live-run.log 历史与工作日志）：①provisioning_jobs 列名 order_id 误写 order_no；②自造 trade_no 撞交易号一致性拒绝；③限流配置 UPDATE 不存在的行（改 INSERT OR REPLACE）＋压测配额被 CAPACITY 准入先行拦截（改全新栈测建单）。
