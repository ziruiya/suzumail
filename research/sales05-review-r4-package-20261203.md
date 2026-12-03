# SALES-05 R4 送审包（已备好，未发送）

> 状态：**GPT 送审挂起待恢复**。用户 2026-12-03 亲令暂停一切
> GPT 使用：本包不得发送至固定对话「SuzuMail 产品规格审查」
> （6b0d51be-83ac-83ec-973a-13a757b91fbd），GPT 恢复通知到达后
> 按原规程发送（MARKER: suzumail-sales05-review-r4-20261203；
> 发送后须以 backend-api JSON 复核落盘，提取三关＋末尾 200 字
> 留档）。

候选：ziruiya/suzumail main @ 859b5a8fc7ed111655e74508333dfbd38f3cbc62
（基线 R3 候选 3774556d；全量 pytest 372 passed，R3 时点 367＋
R4 新增 5，无回归）

复审范围冻结：只验 R3 裁决封顶三项 M-01-R1-R1／M-04-R1-R1／
M-07-R1-R1 及其直接影响链；已 CLOSED 的 M-02／M-03-R1／M-05／
M-06 与 M-01/M-04 已 PASS 子项不重审。

## M-01-R1-R1（P0）逐项关闭对照

- 租约过期接管删除：claim_revocation_obligation 只许从
  PENDING/FAILED 领取；RUNNING 过期行由 run_pending_revocations
  只置 UNKNOWN（迁移 0018 状态集加 UNKNOWN 并重建表），永不
  直接接管执行——「A 恢复删新凭据」反例路径已断（旧执行者的
  迟到结果仍被栅栏结算丢弃，且其领取身份已失效）。
- 执行身份去进程化：每次尝试生成独立 exec-<uuid4hex> 身份，
  测试断言两次尝试 claimed_by 互不相同
  （test_sales05_rework_r4）。
- 无栅栏结算删除：settle_revocation_obligation 的 executor
  改必填，executor=None 旁路已删。
- 执行前复核：领取后、快照落盘后、远端执行前重读
  status/claimed_by，不符即 IN_PROGRESS 中止；快照写入
  rowcount≠1 即中止不继续。
- UNKNOWN 释放：release_revocation_unknown（运营裁决
  REQUEUE/DONE/SUPERSEDED，全程审计）；DONE 在同事务关案＋
  覆盖关案；SUPERSEDED 只置状态不关案；非 UNKNOWN 不可释放、
  不可重复释放（测试覆盖）。

## M-04-R1-R1（P1）逐项关闭对照

- SUPERSEDED 不置 COMPLETED：案件保持 AWAITING_REVOCATION；
  覆盖责任 DONE 的栅栏结算事务内由新增
  complete_covered_cases_in_txn 关案，result 记
  covered_by_obligation；无覆盖时案件保持 AWAITING（测试
  双向覆盖）。
- 同身份案件识别：confirm 改为先按 token_id 查案件绑定
  （token_id+account_id+epoch+EXECUTED），查到再核
  candidate==令牌身份；候选恰等于当前身份时案件照常推进
  （测试全链 COMPLETED）。
- 旧回填函数删除：complete_case_for_token、
  settle_case_after_revocation 已从 recovery.py 移除，结算
  只走三重绑定路径。

## M-07-R1-R1（P0）逐项关闭对照

- 最终入队前复核：data.rs 在 `.queue()` 调用前（queue_quotas
  之后）再做一次 is_access_token_current 复核，失效清认证态
  并以 530 5.7.0 补丁文案拒绝。自有构建镜像
  suzumail/stalwart:1.2.0-suzu-smtp3。
- 受控阻塞点活体（tests/live_evidence_sales05_window.py，
  5 PASS / 0 FAIL）：x:MtaHook（Stage::Data，延迟 10s，
  get 读回核验 stages={"data": true}、timeout 30000ms）——
  对照组延迟 10.1s 后正常 250 入队；实验组入口复核通过后
  在 hook 窗口内（3s）销售路径改密＋撤销，hook 释放后最终
  入队复核以 530＋补丁原文拒绝。
- BDAT 探测修正与分阶段臂（tests/live_evidence_sales05_
  bdat.py，4 PASS / 0 FAIL）：显式 EHLO 后读 esmtp_features，
  465 端口宣告 CHUNKING → BDAT 臂实跑：对照 250（延迟
  10.0s）、窗口内撤销后 BDAT 最终入队同以 530 拒绝。
- 回归（smtp3，hook 删除并重启卸载后）：R2 臂 9/9、R3 臂
  8/8。证据全文：research/sales-05-live-evidence-20261203.md
  R4 段。

## 不在本轮范围（状态不变）

- M-08 剩余（Caddy 访问日志配置、生产 sender 落地含 kind
  路由）仍归 DEPLOY 硬门。
- D-08 六项仍 PENDING_REAL_GATEWAY_ACCEPTANCE（pid 未开）。
- SERVER_CANDIDATE_REBINDING 归 DEPLOY 批：smtp3 为测试栈
  候选，生产部署前须重新绑定 Server 二进制及镜像身份。
- PRODUCT_COMPLETION / PRODUCTION_RELEASE 仍未签收/未授权。
