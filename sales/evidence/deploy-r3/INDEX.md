# DEPLOY R3 补件证据索引（D-M01-R1 / D-M03-R1 / D-M04-R1）

批次：SuzuMail SALES-DEPLOY 授权审查 R3 最小返工（R2 裁决冻结三项）。
授权依据：DEPLOY_R3_PREPARATION: AUTHORIZED（R2 裁决）；UMIDORI 自有
suzumail 工作树/镜像执行类操作经主人本人 2026-12-06 09:12 JST 亲口
放行。执行面：UMIDORI（100.73.177.31）；生产 Sakura 全程零写入零
重启（本批未对其发出任何命令）。部署执行仍 NOT_AUTHORIZED。

## 1. D-M04-R1 生产 sender 装配修复 — CLOSED（本索引核心）

缺陷（R2 裁决原文）：生产装配 `sales/deploy/worker_main.py` 的
`_mail_sender()` 自拼 `?token=` 链接、按 payload 字段猜邮件类型。

修复（只改部署装配层，`sales_api/` 已签收代码零改动）：

- 已签收调度器 `verification.dispatch_outbox` 的 sender 签名只传
  (recipient, payload)，不传 kind——故 kind 路由在装配层实现：
  worker 按 `verification.MAIL_KINDS` 逐 kind 调用
  `dispatch_outbox(conn, sender, kinds=(kind,))`，每 kind 以绑定该
  kind 的 sender 闭包组成邮件（`_make_mail_sender`／`_dispatch_mail`）。
  邮件类型不再由 payload 字段推测。
- 令牌链接一律经已签收统一构造器
  `account_access.build_access_link`（片段 `#token=`）：
  RECOVERY_VERIFY→/verify-recovery、PASSWORD_RESET→/reset-password、
  RENEWAL_ACCESS→/renew；其余四 kind（PROVISIONED_WELCOME /
  RENEWAL_APPLIED / LIFECYCLE_NOTICE / PASSWORD_CHANGED）为无令牌
  通知件，按 kind 固定主题＋payload 事实行组成。
- 装配不变量：模块导入时断言路由表与 `verification.MAIL_KINDS`
  集合一致——已签收侧新增 kind 而装配未同步时 worker 启动即失败，
  不退化为猜测路由。SMTP 未配置仍 raise（outbox 行保持待发重试，
  fail-closed 不变）。
- 修复后 `worker_main.py` 全文 `?token=` 出现次数＝0（仅统一构造器
  的 `#token=` 形态）。

镜像重绑：`suzumail/sales:1.0.0-r3`，image id =
`sha256:3a8766b252d9c3370aa1c67b87de62fe61a932631452ba6ab32d97ab9d851acc`
（构建正本同 R2：Dockerfile／requirements.lock 未动；镜像内
`/app/deploy/worker_main.py` sha256 =
`6e9844c25eba84e7c4aba0ef6c77a7cbc673d57d28785b07ef42abc2fb8f726a`，
与入仓版逐字节一致）。

镜像内定向冒烟（`scripts/dm04r1-smoke.py`，全程
`logs/dm04r1-smoke.log`，在 1.0.0-r3 镜像内以镜像自带 Python 运行，
SMTP 以 smtplib 边界替身捕获）：

1. RECOVERY_VERIFY → `https://mail.nopei.com/verify-recovery#token=…` PASS
2. PASSWORD_RESET（payload 故意混入 decoy `email` 字段——旧装配会
   误判为恢复验证）→ 仍走 `/reset-password#token=…` PASS（kind 路由
   防误判实证）
3. RENEWAL_ACCESS → `/renew#token=…` PASS
4. PASSWORD_CHANGED（无令牌通知）→ 已发送且正文无任何 token PASS
5. 四行 outbox 全部 SENT、调度计数＝4、全正文 `?token=` 零命中 PASS

另：WORKER 以 1.0.0-r3 镜像实启存活 12s＋`worker started` 日志读回
（同 R2 冒烟口径）；APP 入口未改动（同镜像同版本要求不变）。
定向回归：`logs/targeted-pytest.log`——test_deploy_r2_gate /
test_verification / test_sales05_recovery 共 23 passed（reg312 容器；
已签收代码零改动，全量 582 已由 R2 在同一基线跑过，本批不重跑）。

真实外部邮件投递仍留 M-08 生产验收（S6/S8），本批未执行。

## 2. D-M01-R1 runbook 唯一执行清单同步 — CLOSED

`deploy/SALES-DEPLOY-RUNBOOK.md`（入仓版即唯一执行版本）修订：

- 新增 **S2A 服务器镜像切换**步：离线分发（load 双读回→host-local
  registry 取 manifest digest 定 pin）→`deploy/upgrade/upgrade.sh`
  切换→**提交门**（.Config.Image 与 pin 逐字一致／x:Http 四项
  IDENTICAL／邮件探针／五容器 healthy），含回滚点。
- §3 检查表删除「生产候选构建（build-candidate.sh 重建）」与
  「活体矩阵对该候选镜像复跑」两项旧口径，改为冻结绑定基线
  （sales08r6、SALES-08 矩阵证据引用）＋部署日身份读回/分发 pin/
  装载提交门/登记四项；§1 G0 对应条目同步注明「部署日不复跑」。
- §5 浓缩清单插入服务器切换为第 5 项并顺延编号，与步骤序一致。
- §6 前置状态更新为 SALES-06/07/08 全关账、余 PRODUCTION_RELEASE
  放行本身。

## 3. D-M03-R1 模式切换与读回入单 — CLOSED

runbook 新增「商业入口模式切换与读回纪律（D-M03，强制）」节：

- 时点冻结表：S2 首次启动＝closed 或 test；S5 前门切换＝test
  （名单外交易拒绝）；S8 J-02 失败＝closed（notify 及对账保持
  运行）；S8 J-02 全部通过＝经放行后切 open。
- **每次切换后读回实际生效模式**为强制步骤，两项读回缺一不可：
  ①进程读回（docker exec printenv＋容器 StartedAt 晚于 env 变更
  时刻）；②行为探针（未验证身份建单应回 503 SALES_CLOSED／test
  下名单内身份可建单／open 后普通身份建单成功／closed 后回调
  探针确认 notify 仍应答）。
- 不符停点：任一读回不符 → 停在当步不进下一步，先查装配再重读。
- S2（第 3 项）、S5（第 3 项）、S8（第 1 项前置读回、第 4 项模式
  收尾）已逐项落入强制步骤；§5 浓缩清单第 4／8／11 项同步。

## 4. 本批未动

- `sales_api/` 已签收代码零改动；Stalwart 候选未重建；服务器兼容性
  试验未重跑（R2 冻结口径）。
- 生产 Sakura 零接触；未向 cilipay 发起任何交易；J-02 未执行。
- 测试容器（sales-r3-worker、冒烟 run）已全部清理。
