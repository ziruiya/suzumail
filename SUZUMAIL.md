# SuzuMail

自建邮件服务器项目：用自有域名 `nopei.com` 收发邮件。

## 代码基座

- 本仓库主体代码来自 **Stalwart v1.2.0**（开源邮件服务器，Rust），于 2026-11-24 整包搬入（非 GitHub fork），上游 README、LICENSES 与全部版权头原样保留，适用 **AGPL-3.0**。
- **剔除部分**：上游有 66 个文件只有企业版付费授权（SELv2）、没有开源授权，按「付费才能用的不搬」原则未搬入，完整清单见 `docs/excluded-enterprise-files.txt`。被剔除的都是大组织功能：AI 垃圾邮件分析（调外部大模型）、SCIM 企业账号同步、企业告警与许可管理、实时遥测存储、多租户队列与分片存储。核心邮件功能（SMTP / IMAP / JMAP / POP3、日历、联系人、内置垃圾过滤）不受影响。
- 我们的自研代码只写「外层」，不深改核心：部署脚本、DNS 自动化、备份、黑名单巡检（见下）。

## 架构定案（2026-11-24）

- **核心**：Stalwart 社区版原版部署，安全更新跟上游走。
- **宿主**：KAGOYA（日本）账号已注册完成（2026-11-26，VPS 账号 `vps548909`，面板 https://vps.kagoya.jp/），**实例尚未创建（创建即计费）**。注意：KAGOYA 自 2026-09-07 起新账号出站 25 端口默认封（OP25B），解除需申请＋审查；25 端口解除询问已于 2026-11-25 发出、等支持回信。备选 Vultr 东京 2GB 档：25 默认封、工单可申请移除但官方不承诺时限，第三方 2026 年评测口径称新账号常需约 60 天正常使用才受理审查、审批看裁量。开机先验 IP 黑名单，脏了删机重开换 IP。
- **自研外层**：
  - 部署脚本（Docker 一键起）
  - DNS 自动化：经 Cloudflare API 一键配齐 SPF / DKIM / DMARC / PTR
  - 备份脚本
  - 黑名单巡检：IP 被任何名单收录立即报警（接入日常巡检）
- **发信策略（A/B 待拍板）**：A（推荐）发信走 Brevo 中继（587 提交），不依赖 25 解封；B 先向 Vultr 申请 25 解封、获批后再买机直发 + 养 IP（头两周小量慢发）。
- **与全家桶的关系**：只在全家桶首页（suzu.party 门户）挂一个链接展示，**用户信息完全不同步、不打通账号**，邮箱是独立一套账号体系。

## 域名

- **邮箱域名已定：`nopei.com`**（用户 2026-11-24 在 Dynadot 购入；不用 `suzu.life`——与主业隔离、且新后缀声誉一般）。
- DNS 托管在 Cloudflare（zone id `7369049cacd4027836d1ec684aca557f`）。
- **硬约束（用户 2026-11-24 亲令）：zone 保持干净——现在不加任何解析记录（现为 0 条）；部署阶段配 MX / SPF / DKIM 之前须等用户明确发话，不提前动。**
- 备查：`suzu.mail` 不可注册——`.mail` 后缀被 ICANN 以内网命名冲突为由无限期搁置，从未开放。

## 状态

代码基座已搬入并公开（2026-11-24）。域名 `nopei.com` 已定、zone 按令保持干净。KAGOYA 账号已注册、实例未建；等 25 端口回信、或用户定 A 路线后建机部署。

## 构建修复（2026-12-01，P0 实测 M-20）

剔除时 `crates/scim`、`crates/scim-proto` 两 crate 被整 crate 剔空（全部源文件属 SEL），只剩 Cargo.toml 空壳仍留在 workspace 与依赖图中，致 cargo 在 manifest 加载阶段失败。本次修复只动清单：从根 Cargo.toml 的 members/default-members、crates/main 与 crates/http 的依赖与 enterprise feature 中摘除 scim 引用，删除两个空壳 crate 目录，Cargo.lock 相应剪枝（821→817 包），零 .rs 源码改动。修复后本树以社区组 feature 构建成功，产物 /api/schema 的 sha256 与上游源码 schema_oss.json.gz 完全一致、JMAP 能力集 18 项与上游社区构建逐项对齐——即本树可构建出与上游社区版能力面一致的社区版。证据：构建差分与修复全过程留档于部署侧 research/p0-build-diff.md 与 p0-build-fix.md。

## 部署外层 deploy/（2026-12-01，P2 定版成套）

`deploy/` 已按冻结规格（SPEC v0.3）定版成套，全部在 UMIDORI 测试栈实景演练后冻结，细节见 `deploy/README.md`、`deploy/RUNBOOK.md`、`deploy/DEPLOY-CHECKLIST.md`：

- **全栈 compose**：Stalwart（digest 钉版）＋ Bulwark ＋ ClamAV milter ＋ 附件合计 milter（P1）＋ 扫描侧 clamd ＋ 存储入口周期扫描器（P2）；特征库看门狗以宿主 systemd 运行。协议最小开放：只发布 25/465/587/993/443/4190，POP3 默认关、明文认证禁止、无 Exchange、管理口仅 localhost。
- **配置定版**：`deploy/config/settings-manifest.json` ＋ `apply-settings.py`（幂等、默认 dry-run）承载全部定版值——限额表（缓存合计 451MiB 等）、`x:MtaStageData.maxMessageSize=41,943,044`（δ 补偿，有效线长上限恰 40MiB）、authBan 10 次/1h＋封禁 1200s、发件域→收件人节流 200/h、双 milter fail-closed 与 dataTimeout 定版（附件 120s / AV 60s）。
- **备份/恢复/升级**：共用「明确停写窗口」机制（关闸＝停 AV milter 使 SMTP DATA 真 451 临拒、探针验证 → 停机一致性快照 data/blob/config/密钥四件＋sha256 清单）。契约 RPO ≤6h（6 小时 cron）、RTO ≤4h（25GB/10 万封演练实测：备份全程 2 分 52 秒、scratch 恢复至可验证 1 分 49 秒）。`upgrade.sh` 实现提交点语义：提交点（解除写入隔离）前失败自动整目录回滚，提交点后脚本硬编码拒绝无条件回滚。
- **管理员紧急恢复**：M-16 契约经用户 2026-12-01 批准变更——Stalwart TOTP 无用户恢复码，正式恢复路径为管理面替换凭据（步骤见 RUNBOOK §4，P0 第九批实测走通）。
