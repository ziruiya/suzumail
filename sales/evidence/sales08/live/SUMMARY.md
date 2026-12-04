# SALES-08 联合验收 · 活体链 SUMMARY（2026-12-04）

环境：UMIDORI 全新实例 s08a-stalwart（镜像 suzumail/stalwart:1.2.0-sales06r3）
＋销售后端 HEAD（9ab2ad1）s08a-app（FastAPI，cilipay 测试商户 pid=1003＋
MockGateway 签名通道）＋驱动容器 s08a-run。域名 s08.local。
脚本正本：../scripts/（e2e.py / resume.py / tier.py / probe587.py /
fix587.py / delete_m05.py / restore.py）。

## 1. 端到端全链活体 —— PASS
证据：01-e2e/e2e.log（RUN2 段）＋01-e2e/resume.log（RESUME4 段）。
- 可用性：hero=available、保留名 admin=occupied（HTTP 200）。
- 恢复邮箱验证：start→outbox 令牌→confirm verified=true。
- 建单：order SM834F270E8E32C4A400BE8F3EDF7D34FE，amount_minor=990。
- 支付尝试：MockGateway mapi 验签建单，gateway_trade_no=MOCK000000000001，
  out_trade_no=order_no。
- notify（HTTP GET 真实端点）：错签→fail；正签错额（+1 分）→fail；
  正签错 pid（9999）→fail；三拒后订单仍 UNPAID；正签正额正 pid→success；
  重复通知→success（幂等，DUPLICATE 口径）；订单 PAID/PROVISIONING。
- 开通 Saga：run_job=SUCCEEDED；provisioning_steps 落账 6 步全 OK
  （VERIFY_PRECONDITIONS / AUTHORITATIVE_CHECK / CREATE_ACCOUNT /
  SET_QUOTA / VERIFY_PRINCIPAL / RECORD_ACCOUNT）。注：任务书称「12 步」，
  代码实测为 6 个落账步骤，第 6 步 RECORD_ACCOUNT 内含权益/订阅/锁价/
  锁名/通知等子事务——按实测报 6，不凑 12。
- 真实登录：JMAP session 200、IMAP 登录 OK（hero/peer）。
- 双向收发：hero→peer、peer→hero（465 提交，收件箱实达）、外部 25 口
  入站实达 hero 收件箱。
- GRACE（到期+1d 经 lifecycle）：状态 GRACE；JMAP/IMAP 可登录；
  SMTP 外发被拒；25 口入站仍实达。
- SUSPENDED（到期+10d）：状态 SUSPENDED；JMAP 主密码/app 密码/API key
  均 401；IMAP 拒；SMTP 提交拒；入站 SMTP 接受但不投递，且向发件人
  （peer）产生「Failed to deliver」DSN（550 语义与 R5 结论一致）。
- 恢复：RENEWAL 订单 mark_paid→run_due_renewals done=1→ACTIVE；
  登录恢复；SUSPENDED 期间入站邮件未被补投（邮箱内无该标记）；外发恢复。
- 到期删除全程：见第 3 项（DELETION_PENDING→批准→execute ok）。
resume 段合计 34 格 0 FAIL；HTTP 头段（e2e RUN2）13 格 0 FAIL。

## 2. D3 硬门（冷启动分档执法） —— FAIL（缺陷，如实登记）
证据：02-tier/tier.log、peer-account-before/after-promotion.json、
sending-tier-header-note.txt、ratelimit-source.log。
- 代码口径先行：sending_tier.py 文件头明示「数值配额不冒称可逐账户
  写入远端」——销售侧只有台账＋升档闸门＋风险时 emailSend 开关，
  数值限额（日/时/单封）从未下发 Stalwart。
- 活体证伪（账户 s08peer，L1：50/日·20/时·单封 20）：
  a) 单封 21 收件人（21 个真实本地账户）→ ACCEPTED_ALL，单封上限未执法。
  b) 51 封逐封计数：23 封被接受——已越过 L1 时限 20 且无边界拒绝；
     其余失败为连接被断（服务器连接层节流）与 452，与档位边界无关。
  c) 远端账户对象与限额相关的键只有 maxDiskQuota/usedDiskQuota/quotas
     ——不存在任何速率限额字段。
  d) 升档：回填账龄 8 天→evaluate_account=promoted、销售库 tier=L1→L2；
     远端账户对象升档前后 diff 仅 usedDiskQuota（7292→8674，收信所致），
     限额面零变化；升档后 21 收件人/继续发信行为与升档前无差异
     （仍被服务器自身 452 节流拒绝，非 L2 的 200/日口径）。
  e) 观测到的 452 4.4.5 出处＝Stalwart 自身 SMTP 入站限流
     （crates/smtp/src/inbound/rcpt.rs:365、mail.rs:522），是服务器级
     默认节流（约 40+ 封/时量级触发），不读销售侧 tier，两档同值。
- 结论：销售侧 sending_tier 与服务器数值执法脱节——D3 硬门不通过。
  现有实现只有「台账＋BLOCKED 时 emailSend 全关」是真执法；
  L1/L2/L3 的 50/200/500 日限、时限、单封收件人限均未生效。
  修复方向（供父级裁决）：Stalwart 侧需按账户落速率策略（或销售侧
  在提交路径做计数执法），不能仅靠 DEPLOY 全局策略——全局策略无法
  区分账户账龄档位。

## 3. M-05 远端验证/恢复演练 —— PASS
证据：03-m05/delete_m05.log、restore.log、datadir-check.log、
snapshot-manifest.json。
- 删除执行：expiry-31d→run_lifecycle 直达 DELETION_PENDING
  （grace1/suspended1/deletion_pending1）→case 71a8b374… PENDING→
  approve→execute_deletion ok=true；销售库账户 DELETED；墓碑
  purged_at/purge_verified_at 均落值；权威账本登记 1 条。
- 远端清除证明：admin get_account(pid=b)=None；JMAP 登录 401；
  IMAP 登录拒；账户列表（20 个）不含 hero；存续 peer 远端仍在。
- 数据目录核对：/var/lib/stalwart（71M）字节级 grep 仍命中 s08hero
  字符串——来源为其他账户邮箱内的往来邮件头（peer 等存续邮箱合法
  持有与 hero 的往来信）与 RocksDB LSM 历史层；主体自身数据已随
  principal 删除（API 面全拒）。如要求字节级湮灭需另做 compaction，
  本项口径（管理 API＋登录拒绝＋目录核对）下如实记录此观察。
- 恢复演练：删除前快照（create_snapshot，sha 校验 PASS）恢复到
  restored.db：hero 以 ACTIVE 出现（复活风险实证）→verify_restore
  检出 AUTHORITY_DELETED_ACCOUNT_ACTIVE、ok=false→apply_restore_filter
  按权威账本重放中和为 DELETED→verify_restore 仅剩 unproven_purges
  硬门拦截（ok=false，设计内）→运营凭远端清除实证补记墓碑清除证明→
  verify_restore ok=true（resurrections=[]、ledger_mismatches=[]、
  authority_records=1）；存续 peer 行与订阅在恢复库内完整无损。

## 4. 587 握手问题 —— 根因查明＋已修复并复验（PASS）
证据：04-587/probe587.log、banner-compare.log、defaults-rs-excerpt.txt、
fix587.log / fix587-run2.log / fix587-run3-after-restart.log。
- 复现：新实例内网直连 587 = Connection refused（根本没有监听）；
  宿主机发布端口连上后无横幅、openssl STARTTLS 写断管（docker 代理
  接受连接、后端无监听的表象，与 R5「握手不完成」记录一致）。
  对照：baseline（原版 v1.2.0）、brandrw、demo 三个既有栈 587 同样无横幅。
- 根因：Stalwart 首启默认监听器集合（源码 crates/common/src/manager/
  defaults.rs:472-483）只有 smtp:25、submissions:465、imaps:993、
  pop3s:995、sieve:4190、https:443、http:8080——没有 submission:587，
  也没有明文 imap:143。这些测试栈都只做了最小 bootstrap、从未在
  管理面补建监听器，故 587 在全部本地测试栈缺失；属测试环境/部署
  配置缺项，不是服务器协议缺陷。生产部署清单须显式补建 587 监听器。
- 处置与复验：在 s08a 实例经管理 JMAP x:NetworkListener/set 新建
  submission（smtp、[::]:587、useTls=true、implicitTls=false，
  id=jrvpkj9fldaa）→重启实例生效→复验全通：横幅 220、EHLO 含
  STARTTLS、STARTTLS 220、TLSv1.3 握手成功、EHLO over TLS 含
  AUTH、smtplib 登录 235、sendmail 返回 {}（peer→hero 经 587 实投）。

## 缺陷清单
- D-1（P 级请父级定）：D3 分档数值执法未实现（见第 2 项）——销售契约
  §H 的 L1/L2/L3 数值在真实服务器上不生效，仅台账与全关开关生效。
- 观察 O-1：删除后 RocksDB 字节层仍有地址字符串残留（他方邮箱合法
  往来信＋LSM 历史），主体数据已删；字节级湮灭不在现实现内。
- 观察 O-2：默认监听器缺 587/143，DEPLOY 清单须补建（第 4 项已给修法）。
