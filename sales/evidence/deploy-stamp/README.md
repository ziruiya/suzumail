# DEPLOY 版本戳兼容实证 — 试验协议与结论（2026-12-06）

## 结论：COMPATIBLE（兼容）

生产备份副本在最终候选二进制（suzumail/stalwart:1.2.0-sales08r6）下**两次启动均成功**，账户/域对象完整读回，写入经第二次启动复读验证。未出现 edition/版本戳/存储版本类错误。SERVER_EDITION_COMPATIBILITY 的 DEPLOY_BLOCKER 就此解除（待 Dot 审查确认）。

## 试验设计

- **数据源**：生产 restic 异地仓（UMIDORI /srv/suzumail-restic）最新 QUALIFIED 快照 **fd6850b6f827**（2026-12-06T08:07:36+09:00，tags: suzumail/incremental/instance-6a3c7d65…；与 Sakura backup.log 中 newest QUALIFIED point 记录一致）。恢复内容＝stalwart/data（RocksDB）＋stalwart/etc，159 文件 6.149MiB。
- **被测二进制**：候选镜像 suzumail/stalwart:1.2.0-sales08r6，容器内实测 `sha256sum /usr/local/bin/stalwart` = **04c7a7c39d425c4a1dbd3ce00ea33b09dbaf7a7c8d3024f6b963322c518e044a**（与绑定身份逐字一致；镜像 id sha256:35eda33c8e59… 同机读回）。
- **环境**：UMIDORI 上一次性隔离网络（docker --internal，无出网、无端口发布），etc/data 按生产同路径挂载（/etc/stalwart、/var/lib/stalwart）。仅对**副本**启用项目自带紧急恢复管理员机制（STALWART_RECOVERY_ADMIN，RUNBOOK §4 口径）做管理读回；口令为试验当场随机生成、未入任何文档，试验后连同全部生产数据副本已从 UMIDORI 删除。
- **生产侧影响**：零。Sakura 全程只读（内存/容器/监听读回）；备份仓只读恢复。

## Run 1（logs/run1-*）

- 启动就绪：`/.well-known/jmap` 200；会话 apiUrl 读回为生产值 `https://inbound.nopei.com/jmap/`（候选确实在读生产设置）。
- 账户读回（x:Account/query+get，logs/run1-readback.txt）：3 个账户完整读出——admin@nopei.com（id b，Admin，磁盘配额 20GiB，usedDiskQuota 191140）、user@nopei.com（id c）、scanner@nopei.com（id d），凭据字段由 API 自行打码。
- 域读回（x:Domain/query+get）：nopei.com 完整对象，含 DKIM 双密钥与整份 dnsZoneFile。
- 写入试验：
  - SMTP 25 入站：连接/EHLO 正常，DATA 阶段回 451 4.3.5（logs/run1-smtpwrite.txt）——副本所在隔离网络无扫描链（milter 在生产链路地址上、沙箱不可达），属**沙箱网络伪影、非数据兼容问题**；生产环境扫描链在位，此路径已由历批活体验证。
  - JMAP 写入（logs/run1-importwrite.txt）：blob 上传成功，Email/import 把标记信 **STAMPTEST-20261206-R1** 写入 admin 收件箱（新建 id i2aaaach，邮箱状态 sju→sjy）。
- 优雅停止（docker stop -t 30）。

## Run 2（logs/run2-*）

- 同一份（已被 Run 1 写入过的）数据再次启动：就绪 200；账户 ids 与 Run 1 完全一致 ['d','c','b']；域对象在位（logs/run2-readback.txt）。
- 复读 Run 1 写入：Email/query 按主题命中 i2aaaach，Email/get 读回 subject/receivedAt/mailboxIds 完整（logs/run2-findmail.txt）——**写入→落盘→重启→复读**链闭合。
- 队列读回说明：本构建无独立队列查询方法（已试 x:Queue/query、x:QueueMessage/query、x:Queued*、x:QueueEvent、x:MessageQueue 及 REST /api/v1/queue*，均 unknownMethod/404，见 logs/run2-queueprobe*.txt、run2-queue-rest.txt）。投递队列与账户/域同处一个 RocksDB 存储（已由两次干净打开＋Run 1 SMTP 管道推进至 DATA/扫描阶段旁证）；DEPLOY 后 J-02 真金单将对生产队列做端到端实证。
- RocksDB 自身日志摘录（logs/rocksdb-log-excerpt.txt）：试验窗口内候选对该库有正常的压实/文件维护活动记录，库结构被候选原生维护。

## 处置

- UMIDORI 上的恢复副本、工作副本、restic 口令副本、试验口令文件已全部删除（2026-12-06 实证后当场执行）；本目录仅保留文本日志与探针脚本（probe.py/probe2.py），不含任何凭据明文（账户凭据在 API 读回中为服务端打码值）。
