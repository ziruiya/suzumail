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
  或带文件名且 maintype 非 text 者（与第八批原型口径一致；
  message/rfc822 部件穿透计数其内部附件、自身不计）。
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

## 故障处置：fail-open（本 milter）

附件合计是配额类检查、非安全检查，故本 milter 选择 **fail-open
＋告警**：进程内部异常时降级计数、打 ALERT 日志并放行；部署时其
x:MtaMilter 对象须设 `tempFailOnError=false`，使进程不可达时
Stalwart 直接跳过本检查（ClamAV 对象保持 tempFailOnError=true
不变）。理由：配额计数器故障不应中断全部邮件流（优先级：邮件不
丢失/可用性 > 配额严格性）；fail-open 窗口由 ALERT 日志与巡检兜
底，存储侧另有周期扫描异步把关。进程存活监控：容器 HEALTHCHECK
（TCP 探活）＋日志 ALERT 巡检。

## 部署步骤

1. 把本目录放进邮件栈 compose 工程目录（与 Stalwart 服务同级），
   将 `docker-compose.snippet.yml` 的 service 合并进栈
   docker-compose.yml，`docker compose up -d --build attachlimit`。
2. 在 Stalwart 管理面新建 x:MtaMilter 对象：
   - host：`attachlimit`（compose 服务名），port：`7360`
   - stages：`{"data": true}`
   - tempFailOnError：`false`（见上，fail-open 定案）
   - dataTimeout：`120000`（ms；P1 第一批定版建议值——clamd 冷扫
     最坏实测 37.5s，60s 裕量不足，本组件处理大信的附加延迟为秒级
     以内，120s 留足合理裕量）
   - enable：else `"true"`
3. 重启 Stalwart 使 milter 对象生效（MTA 侧配置变更须重启，P0
   第三批实测结论），重启后读回对象确认。
4. 验收：三入口各发一封附件合计超限信应 554 拒收、各一封合规信
   应 250；查本容器日志每封一行 JSON、合计与判定正确。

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
