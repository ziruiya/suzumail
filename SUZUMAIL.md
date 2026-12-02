# SuzuMail

自建邮件服务器项目：用自有域名 `nopei.com` 收发邮件。

## 代码基座

- 本仓库主体代码来自 **Stalwart v1.2.0**（开源邮件服务器，Rust），于 2026-11-24 整包搬入（非 GitHub fork），上游 README、LICENSES 与全部版权头原样保留，适用 **AGPL-3.0**。
- **剔除部分**：上游有 66 个文件只有企业版付费授权（SELv2）、没有开源授权，按「付费才能用的不搬」原则未搬入，完整清单见 `docs/excluded-enterprise-files.txt`。被剔除的都是大组织功能：AI 垃圾邮件分析（调外部大模型）、SCIM 企业账号同步、企业告警与许可管理、实时遥测存储、多租户队列与分片存储。核心邮件功能（SMTP / IMAP / JMAP / POP3、日历、联系人、内置垃圾过滤）不受影响。
- 我们的自研代码只写「外层」，不深改核心：部署脚本、DNS 自动化、备份、黑名单巡检（见下）。

## 架构定案（2026-11-24）

- **核心**：Stalwart 社区版原版部署，安全更新跟上游走。
- **宿主（2026-12-01 更新）**：用户 2026-12-01 决定**不买 VPS**，KAGOYA 建机部署目标取消（账号保留、实例从未创建、25 端口不再等）；仓库与产品先行完工（P0–P3 在 UMIDORI 测试环境完成、deploy 外层按规格入仓验收），真实部署将来另定。
- **自研外层**：
  - 部署脚本（Docker 一键起）
  - DNS 自动化：经 Cloudflare API 一键配齐 SPF / DKIM / DMARC / PTR
  - 备份脚本
  - 黑名单巡检：IP 被任何名单收录立即报警（接入日常巡检）
- **发信策略（2026-11-30 定案）**：默认走 **SMTP2GO** 中继（Free 1,000 封/月；Starter $10/月 10,000 封），备选 Amazon SES；不依赖 25 端口解封。中继账号尚未注册，留待部署阶段办理。
- **与全家桶的关系**：只在全家桶首页（suzu.party 门户）挂一个链接展示，**用户信息完全不同步、不打通账号**，邮箱是独立一套账号体系。

## 域名

- **邮箱域名已定：`nopei.com`**（用户 2026-11-24 在 Dynadot 购入；不用 `suzu.life`——与主业隔离、且新后缀声誉一般）。
- DNS 托管在 Cloudflare（zone id `7369049cacd4027836d1ec684aca557f`）。
- **硬约束（用户 2026-11-24 亲令）：zone 保持干净——现在不加任何解析记录（现为 0 条）；部署阶段配 MX / SPF / DKIM 之前须等用户明确发话，不提前动。**
- 备查：`suzu.mail` 不可注册——`.mail` 后缀被 ICANN 以内网命名冲突为由无限期搁置，从未开放。

## 状态（2026-12-02）

仓库施工状态：规格 v0.3 冻结（GPT 四轮审查；§5 性能门于 2026-12-02 经用户批准方案 B 修订：LAN 冷启 LCP ≤3.5s、Fast 4G 冷启 LCP ≤15s、热启 ≤1s 不变，SPEC_CHANGE: APPROVED）；P0 定案关闭（P0_CLOSE: APPROVED）；P1 仓库施工签收（P1_REPOSITORY_CLOSE: APPROVED）；P2 仓库施工签收（7/7 关闭，P2_REPOSITORY_CLOSE: APPROVED）；**P3 仓库施工签收（GPT 四轮复审收敛，5/5 关闭，P3_REPOSITORY_CLOSE: APPROVED；REPOSITORY_COMPLETION: APPROVED——P0～P3 仓库施工全部完成并签收）**。证据在部署侧 research/（p3-final-verification.md、p3-batch2-rework.md、p3-batch3-perf.md、gpt-p3-review-01～04.md、p3-spec-change-decision.md）。**尚未关闭（不属仓库施工）**：冷/热启动最终性能认证转入实机验收台账（待独占环境，COLD/WARM_START_CERTIFICATION: PENDING_LIVE）；两个功能差距待用户裁决（外链图片按发件人长期放行未实现、恢复联网后原会话不自动增量同步，均未被默认接受）；P1/P2/P3 实机验收 PENDING；产品最终完工未签收（PRODUCT_COMPLETION: NOT_APPROVED）。**生产部署未执行**（PRODUCTION_RELEASE / DEPLOYMENT: NOT_AUTHORIZED）——无宿主、无 DNS 记录（zone 仍 0 条）、无中继账号。

**实机验收待办（部署阶段，均为 PENDING）**：72 小时稳定性运行；DNS 红绿自检；mail-tester ≥9 分；三家真实邮箱入箱验证；SPF/DKIM/DMARC 三 pass 实测；后台 Web Push；登录正式三轮采样；生产宿主上客户端指标复测（冷启动/热启动）。面试展示样品站已上线：https://suzumail-demo.suzu.life（虚构数据，登录页标注演示账号）。

## 构建修复（2026-12-01，P0 实测 M-20）

剔除时 `crates/scim`、`crates/scim-proto` 两 crate 被整 crate 剔空（全部源文件属 SEL），只剩 Cargo.toml 空壳仍留在 workspace 与依赖图中，致 cargo 在 manifest 加载阶段失败。本次修复只动清单：从根 Cargo.toml 的 members/default-members、crates/main 与 crates/http 的依赖与 enterprise feature 中摘除 scim 引用，删除两个空壳 crate 目录，Cargo.lock 相应剪枝（821→817 包），零 .rs 源码改动。修复后本树以社区组 feature 构建成功，产物 /api/schema 的 sha256 与上游源码 schema_oss.json.gz 完全一致、JMAP 能力集 18 项与上游社区构建逐项对齐——即本树可构建出与上游社区版能力面一致的社区版。证据：构建差分与修复全过程留档于部署侧 research/p0-build-diff.md 与 p0-build-fix.md。

## 部署外层 deploy/（2026-12-01，P2 定版成套；P2 返工批按 GPT 关账复审修订）

`deploy/` 已按冻结规格（SPEC v0.3）定版成套，全部在 UMIDORI 测试台实景演练后冻结，细节见 `deploy/README.md`、`deploy/RUNBOOK.md`、`deploy/DEPLOY-CHECKLIST.md`：

- **双宿主部署（P0 定案 D2）**：邮件宿主（2GB 级 VPS）跑 Stalwart（候选镜像）＋Bulwark＋附件 milter＋存储扫描器＋HTTPS 代理（compose 上限合计 1920MiB）；扫描宿主（UMIDORI）跑 ClamAV 实时＋存储双引擎（上限各 2560MiB，覆盖实测 1.80GiB 签名重载峰值）＋看门狗/死手＋异地备份仓。两宿主以 WireGuard 私有链路相连（`deploy/link/`），链路断开即入站 451 临拒（fail-closed）。Stalwart 镜像为本仓 M-20 审查树的候选构建（`deploy/candidate/`，二进制 sha256 与镜像 id 钉版），不再直用上游镜像。
- **配置定版**：`deploy/config/settings-manifest.json` ＋ `apply-settings.py`（幂等、默认 dry-run）承载全部定版值——限额表（缓存合计 451MiB 等）、`x:MtaStageData.maxMessageSize=41,943,044`（δ 补偿，有效线长上限恰 40MiB）、authBan 10 次/1h＋封禁 1200s、发件域→收件人节流 200/h、双 milter fail-closed 与 dataTimeout 定版（附件 120s / AV 60s）。
- **备份生命周期（M-18）**：停写窗口一致性恢复点改用 restic 落异地加密仓（UMIDORI）；RPO 以「最新已落地恢复点年龄」实测判定（`backup.sh check`＋违规记录），增量每 2 小时（周期由实测周期时间推导、与 RPO 解耦）、每日全备、保留 48h/日 30 天/月 3 个月，去重存储消除全量 tar 的容量爆炸；备份/升级/恢复共用 ops 互斥锁，看门狗尊重 gate hold 不与停写窗口抢 milter。
- **恢复**：强制空目录干净恢复（拒绝覆盖与误指生产目录）、scratch 网络出站隔离（恢复队列物理上不可外投）、验证套件含附件/联系人/日历/认证/密钥对账，RTO 计时边界定版。
- **升级**：nftables 网络层写入隔离（脚本建立并探针验证、与 AV 进程状态独立、看门狗无权解除）→快照→隔离验证→提交时把新镜像持久化进基线 compose 并实证→解除隔离为提交点；回滚为整目录恢复（失败树整棵移走）；异常退出保持隔离待 `recover`，提交后硬编码拒绝无条件回滚。
- **管理员紧急恢复**：M-16 契约经用户 2026-12-01 批准变更——Stalwart TOTP 无用户恢复码，正式恢复路径为管理面替换凭据（步骤见 RUNBOOK §4，P0 第九批实测走通）。

## P3 体验终验与返工（2026-12-01 终验；2026-12-02 返工第一轮）

- **i18n 覆盖层**：Bulwark 1.22.1 的 `settings.language_region.time_zone.*` 四键在 zh/ja 仍未译（上游 main 亦然、无新版可升），以构建时补丁覆盖层落地（BRAND-02 起合并入 `deploy/bulwark-custom-overlay/`，镜像 `suzumail/bulwark:1.22.1-suzu.2`，同时含品牌化与中文默认），UI 终验 zh/ja 该段全译、截图存档；上游译好后按其 README 退役覆盖层。deploy/host-mail 的 bulwark 引用已改指覆盖层标签。**返工补齐（P3-04）**：覆盖层 Dockerfile 的基础镜像已由标签改 digest 钉版（`sha256:fa3f7571…c307`），`deploy/install.sh` 已接线自动构建覆盖层并只拉可拉取镜像，产物身份（基础 digest＋实建镜像 ID）登记于覆盖层 README。
- **客户端终验结论**：虚拟滚动 10 秒内 >50ms 长任务 2 个、>200ms 为 0、掉帧率 1.2%；首屏本地同步邮件打开中位 19ms、Fast 4G 深位未缓存打开 0.533s；写信打开 0.384s、草稿自动保存成立、发送记账正确（Sent+1、无残留草稿）。离线开启态：断网读正文/开附件通过。注销清理实证：OPFS 邮件存储 834KB→9KB、shell 缓存消失、localStorage 24→13 键。P0 第九批三项差距复核：联系人联想（姓/名/邮箱前缀/全邮箱本地命中，负对照成立）与 Delete 快捷键（实测移入已删除）**已修复**；中文文件名经 Bulwark 实发全链路无损（撰写显示/服务端存储/UI 显示/下载 Content-Disposition）。
- **搜索结论更正（P3-01 返工，重要）**：P3 终验曾记「顶栏搜索多路径均无结果」，返工排查证明那是**测试方法假象**——Bulwark 搜索为表单提交式，CDP 合成 Enter 未带 `\r` 时不触发隐式表单提交，搜索从未被执行（全程零 JMAP 请求）；以真实 Enter（带 `\r`）或表单提交触发后，搜索经服务端 JMAP Email/query 正常执行。按 GPT 关闭表全项复测通过：全邮箱（默认除垃圾/已删除）主题/正文/发件人（`from:` 语法）/中日英三语/深位命中/负对照空结果/结果可打开，首批结果 157–339ms（门 ≤1s），跨账户隔离 UI＋服务端双证；离线同步开启后（本地＋服务端合并路径）复测同样通过。服务端真值对账一致（如 PRJ-1438 UI 口径 64 封、PRJ-1042 76 封）。证据：research/p3-batch2-rework.md。
- **冷/热启动（P3-02/03 返工复测）**：处女冷启在宿主高负载（load 8–12，多线并行构建）下实测 LCP 中位约 8.0s（n=4，其中 1 次 2.54s）；隔离实验定性——未静置的处女首导航约 28s 全部来自 headless Chrome 首启成本（同浏览器第二次导航 2.8s、静置后处女导航列表可用 2.43s、服务端 /login TTFB 25–34ms 并行实测），应用侧冷路径与 P3 基线（中位 2.70s）同量级、无回归。热启动 reload×10 中位 1.42s／p95 2.06s（前 4 次 0.70–0.85s，后段随宿主负载升至约 2s）。两门（冷 ≤2.5s／热 ≤1s）在共用宿主争用下无法认证，**本轮未关闭**，留部署阶段独占宿主按冻结口径复测（生产路径另有 Caddy HTTP/2＋zstd，测试栈未含）。处女加载结构：178 请求／2.16MB（gzip，JS 为主，上游包体积属性）。证据：research/p3-batch2-rework.md。

### P3 验收矩阵（全量）

| 项 | 结果 |
|---|---|
| 虚拟滚动（长任务/掉帧） | 通过 |
| 开信已缓存 ≤200ms／未缓存 ≤800ms | 通过 |
| 撰写打开/草稿自动保存/发送记账 | 通过 |
| 搜索关闭表（作用域/主题/正文/发件人/三语/深位/负对照/可打开/首批 ≤1s/跨账户隔离） | 通过（返工复测，见上） |
| 冷启动 LCP ≤2.5s（冻结口径） | **未关闭**：共用宿主争用下无法认证（复测中位约 8.0s／最佳 2.54s，应用侧与基线同量级），留部署阶段独占宿主复测 |
| 热启动 ≤1s（冻结口径） | **未关闭**：同上（复测中位 1.42s／最佳段 0.70–0.85s），留部署阶段复测 |
| 离线开启态断网读正文/附件 | 通过 |
| 恢复联网增量同步 | **部分通过**：原会话恢复联网后 90 秒内未自动刷新，新邮件需重进页面才可见——按实测口径登记，**不记自动同步通过** |
| 注销清理（IndexedDB/OPFS/缓存） | 通过 |
| 联系人联想、Delete 快捷键 | 通过（P0 差距已修复） |
| 外链图片默认拦截＋单封放行 | 通过 |
| 外链图片按发件人长期放行 | **未实现——待用户裁决**（GPT 明示须用户裁决，AI 不自行接受） |
| 中文文件名实发全链路 | 通过 |
| i18n 覆盖层 zh/ja 时区段 | 通过（digest 钉版＋install.sh 接线已补齐） |

