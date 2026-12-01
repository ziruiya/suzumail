# 附件合计 milter（attachment-total limit milter）

SuzuMail 外层组件：在 DATA 阶段把关冻结规格的「附件原始合计 ≤25MiB」
（SPEC v0.3 §3、p0-determinations-r2 定案）。单个附件 25MiB 与整信
40MiB 由 Stalwart 原生配置把关（x:Email.maxAttachmentSize /
maxMessageSize），合计口径原生没有，由本 milter 补齐。

## 判定口径

- 覆盖入口：经 milter 的三入口——SMTP 入站、SMTP Submission、
  JMAP 发信（IMAP APPEND / JMAP 草稿 / Email-import 不经 milter，
  按已定案由周期扫描异步等价落实，不在本组件范围）。
- 计数对象：MIME 叶子部件中 Content-Disposition 为 attachment 者，
  或带文件名/名称者（**含 text/plain**——带文件名的文本部件在
  JMAP/Bulwark 中同样被列为附件，P1 第三批实测对账：text/plain、
  disposition=inline、filename=note.txt 的部件出现在 attachments
  列表中，size 为其完整字节数）。
- `.eml` 口径：message/rfc822 部件**自身即为附件时**（disposition
  为 attachment 或带文件名），按**一个附件、其完整传输解码字节**
  计入一次——实测对账：Bulwark/JMAP 将其显示为单个附件
  `forward.eml`，size＝嵌套邮件完整字节（实测 2,021B），其内部
  附件（1,234B）不另行列出；故内部附件已包含在该完整字节内，
  **不重复加总**。message/rfc822 自身不为附件时（无 disposition、
  无文件名），穿透解析、其内部附件逐个计入。
- 计数大小：传输解码后字节数（base64 / quoted-printable 解码，
  其余编码按原始字节）。
- 合计 **> 26,214,400（25MiB）** 时在 DATA 结束点（BODYEOB）回
  `554 5.7.1` 拒收；恰等于上限放行。

## 实现形态（流式）

`attach_limit_milter.py`，Python 标准库单文件，纯 milter 协议实现：

- 逐 chunk 消费 DATA 流，帧栈式增量 MIME 解析，不整信落内存：
  边界扫描只保留 len(boundary)+6 字节尾随缓冲；部件头缓冲上限
  64KiB；base64 按符号量子计长（不物化解码副本）；quoted-printable
  为只计长状态机。
- 单连接解析状态上界 ≈ 64KiB（协议块）＋64KiB（部件头）＋<1KiB
  携带量，与邮件大小无关（实测 RSS 见验收报告 p1-batch2.md）。
- 每封邮件输出一行 JSON 日志（合计字节、判定、耗时）；内部异常时
  输出带 `level: "ALERT"` 的行。

## 与 ClamAV milter 的链路关系

两个 x:MtaMilter 对象同挂 data 阶段，串联执行，任一拒收即整封拒
收，响应口径以先判定者为准：

- ClamAV（安全检查）：检出病毒回其配置的拒收（OnInfected Reject，
  实测 503 5.5.3）；扫描器不可用时按 OnFail Defer 临拒 4xx
  （fail-closed，不变）。
- 本 milter（配额检查）：超限回 554 5.7.1。
- 同封信同时命中两者时（如大附件内含病毒样本），以链路中先完成
  判定的一方响应为准，另一方的判定仍会在各自日志中留痕。

## 故障处置：fail-closed（冻结契约，P1 第三批修正）

MTA 族三入口的附件合计是**硬性实时把关**，故障语义与 ClamAV
同为 fail-closed：

- 已确认超限 → `554 5.7.1` 永久拒收。
- milter 服务不可达 → 部署时其 x:MtaMilter 对象须设
  `tempFailOnError=true`，由 Stalwart 回 4xx 临拒。
- milter 内部异常、或**计量不完整**（部件数超上限 10,000、嵌套
  深度超上限 25、单部件头部超 64KiB、无 boundary 参数的
  multipart、头部块无法解析）→ milter 回
  `451 4.3.2` 临拒（JMAP 路径为对应的临时错误），并打 ALERT
  日志。**不完整计量绝不按合规放行。**
- 4xx 临拒不丢信：邮件未被接受，发信方 MTA/客户端按其退避策略
  重试，检查恢复后可正常投递——这正是冻结契约要求的「可靠投递
  与强制限制兼顾」的既有机制。
- 存储入口（IMAP APPEND / JMAP 草稿 / Email-import）不经 milter，
  按已定案由周期扫描异步等价落实，不在本组件故障语义内。
- 进程存活监控：容器 HEALTHCHECK（TCP 探活）＋日志 ALERT 巡检。

## 部署步骤

1. 把本目录放进邮件栈 compose 工程目录（与 Stalwart 服务同级），
   将 `docker-compose.snippet.yml` 的 service 合并进栈
   docker-compose.yml，`docker compose up -d --build attachlimit`。
2. 在 Stalwart 管理面新建 x:MtaMilter 对象：
   - host：`attachlimit`（compose 服务名），port：`7360`
   - stages：`{"data": true}`
   - tempFailOnError：`true`（见上，fail-closed 冻结契约）
   - dataTimeout：`120000`（ms；P1 第一批定版建议值——clamd 冷扫
     最坏实测 37.5s，60s 裕量不足，本组件处理大信的附加延迟为秒级
     以内，120s 留足合理裕量）
   - enable：else `"true"`
3. 重启 Stalwart 使 milter 对象生效（MTA 侧配置变更须重启，P0
   第三批实测结论），重启后读回对象确认。
4. 验收：三入口各发一封附件合计超限信应 554 拒收、各一封合规信
   应 250；停掉本 milter 后再发信应得 4xx 临拒（不得放行）；
   解析不完整样本（超多部件/超深嵌套/无 boundary 的 multipart）
   应得 451；查本容器日志每封一行 JSON、合计与判定正确。

回滚：删除该 x:MtaMilter 对象并重启 Stalwart，附件合计把关即摘
除（其余限额与 AV 链路不受影响）。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| ATTACH_LIMIT_BYTES | 26214400 | 合计上限（解码后字节），超限拒收 |
| ATTACH_LIMIT_HOST | 0.0.0.0 | 监听地址 |
| ATTACH_LIMIT_PORT | 7360 | 监听端口 |
| ATTACH_LIMIT_LOG | 空 | 可选日志文件路径（stdout 始终输出） |

## 自测

`python3 selftest.py`：差分测试——同一语料分别走流式计数与第八批
原型口径（stdlib email walk 全量解析），多种分块尺寸下合计必须逐
项一致。
