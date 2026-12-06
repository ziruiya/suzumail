# SuzuMail 售卖站 DEPLOY 切换 Runbook（备工定稿，2026-12-03）

状态：**备工完成、未执行**。本文件只是切换当日的执行单；正式切换须等 SALES-06／07／08 全部关账且 PRODUCTION_RELEASE 放行后，按本单顺序执行。本单编写过程对生产 Sakura 与 DNS **全程只读**，未做任何切换、未加记录、未重启容器。

**R2 修订（2026-12-06，DEPLOY R1 裁决 D-M01／D-M02／D-M06）**：本文件连同 SOP 附件与授权包已入仓（`deploy/SALES-DEPLOY-RUNBOOK.md` 等，见 §7）；新增回滚总纪律（§2 前置节）；24h 内存地板与 72h 观察的关系、S0 邮件数据快照引用已对齐（§0.3、§1）；upgrade.sh 仓库路径与离线镜像加载兼容依据已写明（§3）。

## 0. 备工读回事实（2026-12-03 19:47 JST 实测）

### 0.1 DNS（CF zone `7369049cacd4027836d1ec684aca557f`，CF API 全量读回）

- 现行 10 条：A inbound→133.125.53.50、A mail→133.125.53.50（均灰云 TTL 3600）、MX @→inbound.nopei.com(10)、SPF、DMARC、DKIM×2、SMTP2GO CNAME×3。
- **`login.nopei.com` 无任何记录**——切换当日新增（见 S1），本备工未添加。
- 新增方案（已定版，DEPLOY 执行）：`A login → 133.125.53.50`、proxied=false、TTL 3600，与 mail/inbound 同形态。一条命令：`cf_dns.py add 7369049cacd4027836d1ec684aca557f A login 133.125.53.50 - 3600`（助手固定 proxied=false；执行后以 CF list 读回＋公共 DoH 双验）。

### 0.2 证书签发路径（已预演核实）

- Sakura 主机 certbot 在位（/usr/bin/certbot），现行 mail/inbound/webmail 三 lineage 均为 **standalone** authenticator，到期 2027-03-02；certbot.timer 在岗。钉在 Caddy 的副本位于 `deploy/caddy/data/certs/{mail,inbound}.nopei.com.{crt,key}`，Caddyfile 以 `tls /data/certs/<name>.crt /data/certs/<name>.key` 钉定（inbound 块 L48、mail 块 L43 同形态）。
- ACME 目录可达性：Sakura→prod 200；UMIDORI→prod 200、staging 200（均 2026-12-03 实测）。
- UMIDORI 无 certbot 且在 NAT 后无公网 HTTP-01 可达性，**真实挑战无法在测试环境预演**——这是本备工唯一未能实跑的环节。缓解已写进 S1：切换当日先以**同一命令形态走 LE staging 签发一遍**（--test-cert）验证全链（DNS 已生效＋80 双层已开＋standalone 起服务），通过后再签正式证书。
- 签发命令形态（S1 用）：`sudo certbot certonly --standalone -d login.nopei.com`（正式签发去掉 --test-cert）；签后把 `/etc/letsencrypt/live/login.nopei.com/fullchain.pem`→`deploy/caddy/data/certs/login.nopei.com.crt`、`privkey.pem`→`login.nopei.com.key` 复制落位（0600/属主与现行两份一致），再做 Caddy 配置。

### 0.3 生产机资源账（Sakura 4422011，2G 套餐：RAM 1966MiB、无 swap、SSD 99G）

切换前基线读回（2026-12-03 19:47 JST）：

| 项 | 值 |
|---|---|
| MemAvailable | **1214 MiB**（used 751 / free 127 / buff-cache 1281） |
| load average | 0.00 / 0.00 / 0.00 |
| 磁盘 | 已用 5.6G、**可用 88G**（6%） |
| stalwart | 实占 107.5MiB / limit 1280m |
| bulwark | 实占 110.1MiB / limit 256m |
| proxy(caddy) | 实占 13.1MiB / limit 64m |
| storage-scanner | 实占 18.0MiB / limit 192m |
| attachlimit | 实占 31.4MiB / limit 128m |
| 五容器实占合计 | ≈280MiB（limit 合计 1920MiB） |

售卖站实占基准：UMIDORI 测试形态同代码容器 `suzumail-sales-live` 实占 **38.2MiB**（含运行中订单/开通全链后的稳态）。

**生产落位方案**：同一 compose 工程（/srv/suzumail/deploy/docker-compose.yml）新增两服务——`suzumail-sales`（API＋前端静态，镜像 suzumail/sales:<版本>，mem_limit **256m**，仅 internal 网络、无宿主端口）＋`suzumail-sales-worker`（outbox 分发/对账/生命周期任务，mem_limit **128m**），SQLite WAL 库放独立命名卷、与邮件数据卷分离。Caddy 只经容器网络访问。

**部署前必须满足的余量条件（硬门，切换当日逐项读回）**：

1. 切换开始时 MemAvailable ≥ **700MiB**（基线 1214MiB，余量充足；低于此值先查占用再开工）。
2. 两新服务必须带 mem_limit 落位，无上限容器不许上这台无 swap 的机器。
3. 切换后 24h MemAvailable 地板 ≥ **400MiB**（P1 实机验收台账硬门）；售卖两容器实占合计 ≤250MiB，超限先停 worker 保主链（worker 可停，邮件五容器永不动）。**口径对齐（D-M06）**：此 24h 地板只是 DEPLOY 初期观察门，**不替代** M-05 既有的 72h 资源观察要求；切换后 72h 资源观察照旧执行、照旧入台账，两门并行、任一不过按各自口径处置。
4. 磁盘：镜像＋库＋日志增量以 GB 计，可用 88G 无压力，仅做落位后读回。

### 0.4 现行 Caddy 形态（/srv/suzumail/proxy/Caddyfile 只读读回）

- `{$MAIL_DOMAIN}` 块（＝mail.nopei.com）：钉 mail 证书 → `reverse_proxy bulwark:3000`。**当前无任何 access log 配置**（全文件无 log 块）——M-08 的 Caddy 侧门按 S6 口径处理。
- `inbound.nopei.com` 块：钉 inbound 证书、管理路径边缘 404、favicon 静态直出、其余 → `reverse_proxy stalwart:443`（tls_server_name inbound.nopei.com）。**本批不动此块**。
- 临时 notify 路由已不在 Caddyfile 内（与 D-08 撤除动作一致）；DEPLOY 开始时仍须先读回确认无残留临时段（S0 检查项）。
- compose 中 proxy 服务带 MAIL_DOMAIN／WEBMAIL_DOMAIN 两 env；现行 Caddyfile 只引用 MAIL_DOMAIN，WEBMAIL_DOMAIN 为对调前遗留——切换时不复活它，login 块用字面域名（与 inbound 块同写法）。

## 1. 执行前总门（G0，任一不满足不开工）

- [ ] SALES-06 GPT ACCEPT 关账；SALES-07（含 Telegram 分发器、正式 sender 接线）GPT 关账；SALES-08 联合验收签收。
- [ ] PRODUCTION_RELEASE 放行（契约现为 NOT_AUTHORIZED）；U-10 口径确认在案（D-08 已按「与 uid 1001 同主体」执行并记录，放行时复核一眼）。
- [ ] **SERVER_CANDIDATE_REBINDING 完成**（见 §3 检查表）：生产候选镜像含全部仅在测试候选上验过的服务器补丁，活体矩阵已对该镜像复跑通过，镜像 id＋二进制 sha256 已登记。
- [ ] **M-08 四项部署硬门**有落地方案（见 §4 检查表），其中 Caddy 敏感 URL 日志保护与 sender kind 路由在 S5/S6 验。
- [ ] 退款人工流程 SOP 已入契约附件（讯虎通道无 API 退款，2026-12-03 实证；用户已裁决按人工流程口径）。
- [ ] 备份：Sakura `/root/muse-backups-<日期>-salesdeploy/` 落齐——Caddyfile、docker-compose.yml、.env 键名清单（不印值）、x:Http 全量读回转储、Stalwart 配置导出、售卖库（如已有）快照。**另须引用切换前完整、可恢复的生产邮件数据快照（D-M06）**：登记现行 restic QUALIFIED 快照 id 与恢复点时间、完整性证明（restic check 结果）、停写隔离证明形态（备份停写周期与快照点的对应记录）；S0 复核该引用仍是最新 QUALIFIED 点，缺任一项不开工。
- [ ] 观察项知悉：切换不处理 Junk 分类偏严等台账项；x:Http 热修四项为生产现行值，S4 只许改 Allow-Origin 一处（见该步）。

## 2. 切换步骤序（严格按序；每步「做→读回验→记录」，验不过停在当步回滚）

### 回滚总纪律（D-M02，继承 P2 已签收升级纪律，覆盖并约束各步回滚点）

| 阶段 | 回滚规则 |
|---|---|
| 停写、切换、验证期间（尚未正式提交） | 隔离连续性可证明时，允许恢复切换前快照 |
| 正式提交并恢复写入后 | **禁止无条件恢复旧快照**；只能前向修复，或经隔离连续性证明的定向恢复 |
| 已产生真实付款后 | **必须保全全部资金事实**（支付事件、订单、账户权益、退款与通知台账），**不得直接回滚销售数据库** |

补充三条硬规则：①新服务器打开生产 RocksDB 后，旧版本能否安全打开已变更数据**未经证明不得假设**——恢复写入后的回退一律走「新版本前向修复」路径，不走旧镜像＋旧快照的组合，除非隔离连续性证明另行成立；②切换期间新进入的邮件属于生产事实，任何快照恢复动作前必须先证明该时段邮件不丢失（隔离连续性证明），证明不了就不许恢复快照；③保留旧镜像只是保留代码，不等于具备安全回滚能力——回滚能力以本纪律＋切换前快照引用（§1）为准。

### S0 基线复核（只读）
- 五容器 healthy、MemAvailable ≥700MiB、监听集＝冻结集（22/25/465/587/993/443/4190＋WG 51820/udp，80 关闭）、Caddyfile 无临时 notify 段、x:Http 热修四项读回存档。
- 回滚点：无改动，无需回滚。

### S1 login 子域 DNS＋证书
1. CF 加 `A login→133.125.53.50`（灰云 TTL 3600）；CF list 读回＋公共 DoH 双验生效。
2. 临时开 80：ufw allow 80/tcp ＋ Sakura 面板过滤器放行 80（双层，缺一不可）；公网探针确认 80 可达。
3. staging 预演：`certbot certonly --standalone --test-cert -d login.nopei.com` 成功拿到 staging 证书（验证 DNS/80/standalone 全链）。
4. 正式签发（去 --test-cert）；证书复制落位 `deploy/caddy/data/certs/login.nopei.com.{crt,key}`；openssl 读回域名/到期。
5. **立即关 80**：ufw 与面板过滤器双层恢复，ufw status＋公网探针读回 80 已关。
- 回滚点：删 CF 的 login 记录＋删新证书文件，系统回到 S0 形态（此时尚无任何流量指向 login）。

### S2 售卖站容器落位（先行上线、不接流量）
1. compose 加 suzumail-sales（256m）＋suzumail-sales-worker（128m）两服务，env 经机密文件注入（cilipay pid/key 按 Secure Vault 口径、Stalwart 管理通道凭据、站点密钥）；`docker compose up -d` 只起这两服务。
2. 容器内健康检查通过；经容器网络以 Host: mail.nopei.com 直打销售 API 自检（库存投影新鲜度、查名接口、健康端点）；MemAvailable 读回 ≥700MiB 且两容器实占合计 ≤250MiB。
- 回滚点：`docker compose stop/rm` 两新服务，生产五容器零影响。注（D-M02）：此时销售库尚无真实资金事实，可整体摘除；**S8 产生真实付款后本条失效**，按回滚总纪律第三行处理。

### S3 Bulwark 迁 login
1. Caddyfile 新增字面块 `login.nopei.com { tls /data/certs/login.nopei.com.crt .key; reverse_proxy bulwark:3000 }`（与现 mail 块同构）；`caddy validate` 通过后 reload。
2. 读回验：https://login.nopei.com 打开 Webmail 登录页、证书为新签 login 证书、静态资源 200。
3. 此步完成后 mail 与 login 双入口并行（同一 Bulwark），不急于撤 mail 块——撤除在 S5 与前门切换同刻做。
- 回滚点：删 login 块＋reload，回到 S2 形态。

### S4 CORS 来源改指 login
1. 经主机回环管理 API 读回 x:Http 全量（与 S0 存档比对一致才动）。
2. 只改 `responseHeaders` 中 Access-Control-Allow-Origin：`https://mail.nopei.com` → `https://login.nopei.com`；其余热修值逐字不动（clientIpSource=xForwardedFor、Allow-Credentials: true、Allow-Headers/Methods 全集、Vary: Origin、usePermissiveCors=false）。
3. 重启 Stalwart 装载（沿用 2026-12-02 热修同路径）；读回验四项 IDENTICAL＋新 Origin 生效。
4. CORS 回归硬验：自 login 源的预检＋带凭据 JMAP 会话调用全过；iPhone/浏览器登录 login 实测（防 2026-12-02 封禁事故重演：确认代理 IP 未进封禁表）。
- 回滚点：按 S0 存档把 Allow-Origin 改回 mail＋重启装载＋复验。

### S5 mail.nopei.com 切售卖站前端（前门切换，与 S3 撤旧块同刻）
1. Caddyfile mail 块改：`reverse_proxy` 目标 bulwark:3000 → 售卖站服务（sales 容器端口）；notify 路径在此步按 §S6 同刻落位（同一 mail 块内 handle 分流，先于前端兜底）。
2. validate→reload；读回验：https://mail.nopei.com ＝售卖首页（选名大输入框＋三靓号卡）、https://login.nopei.com ＝Webmail 正常、inbound 块零变化、25/587/993 邮件探针全通。
3. 旧会话说明：mail 域下 Bulwark 会话不迁移，用户在 login 重新登录（预期行为，切换公告口径）。
- 回滚点：mail 块改回 bulwark:3000＋reload（login 块保留无害），回到 S4 形态。

### S6 notify 永久路由＋M-08 日志门
1. notify 永久形态：mail 块内 `handle /api/v1/payments/cilipay/notify`（以售卖后端实际路由为准）→ sales 容器——**同机容器网络直达，不再经 WG 绕 UMIDORI**（D-08 临时形态至此退役）。公网伪签名请求回 `fail`（fail-closed）三视角验（本机/公网/支付机）。
2. M-08 Caddy 侧：现行 Caddy 无 access log——若切换后保持无日志，登记此状态为门证据；**若启用 access log，必须先配敏感参数过滤**（剥离 query 中的 token/key 类参数）才许开。验法：带 dummy token 的探针请求（query＋fragment 各一）→ grep Caddy 日志（如启用）＋售卖应用 access log＋Stalwart 日志，三处均无 token 原文；片段式链接（#fragment）本身不进任何服务端日志（浏览器不发送 fragment），应用侧日志脱敏为第二道。
- 回滚点：notify handle 段删除＋reload；日志配置恢复无日志形态。

### S7 Telegram 通知生产启用
1. token 同源复制：面板机 154.36.174.51 `/www/wwwroot/ticket-bridge/.env` 的 BOT_TOKEN → Sakura 售卖站运行环境 env（0600），chat_id=920975214 同文件落位。**不经聊天/仓库中转明文**，机对机复制后两端 sha256 指纹对版（只对指纹不对明文）。
2. getMe 读回 username=suzucs_bot；测试通知一封到 920975214；四类事件开关状态读回（E1–E4 按 telegram-notify-spec-20261203.md）。
3. 红线复核：客服桥进程/配置/state 零改动（读回桥服务 active）；@suzulife_bot 未碰。
- 回滚点：摘除售卖 env 中 token/chat_id＋重启 worker，通知静默、主链无感。

### S8 经正式前端全链真金复测（J-02）
1. 经 https://mail.nopei.com 正式前端走一单真实购买（测试地址、¥9.9 微信通道——与用户实测同路径）：下单→扫码付款→notify 到达（S6 永久路由）→**生产 Stalwart 真邮箱开通**（非模拟器）→E1/E2 Telegram 通知各到一条→查单对账三方一致。
2. 邮箱可用性验：新地址在 login.nopei.com 登录、收发各一封实测。
3. 退款腿：按人工退款 SOP 在台账登记并执行一遍流程演练（API 退款不可用为已知事实；是否真退该测试单按用户当日裁决，默认比照 2026-12-03 口径处理并记录）。
4. 复测全过才宣布商业入口开放；任一环失败→按各步回滚点退回最近绿色形态，入口保持关闭（mail 前门可临时回 Bulwark 或置维护页，不带病开放）。**但（D-M02）**：J-02 一旦已产生真实付款，失败处置改为「停新增交易＋保全全部资金事实＋前向修复」，**禁止**以恢复切换前快照或回滚销售库的方式处理；已开通的真实账户与邮件同理保全。
- 收尾：DNS-RECORDS.md 改写为切换后形态（login 新增、mail 角色变更）；本 runbook 勾选状态归档；备份目录补入切换后 Caddyfile/compose 终版。

## 3. SERVER_CANDIDATE_REBINDING 检查表（G0 内完成，缺一不许 S2）

背景：SALES-05/06 的服务器侧补丁只在 UMIDORI 测试候选上验过（生产现行 Stalwart 镜像为品牌批的 suzumail/stalwart:1.2.0-suzu.2）；GPT 各轮裁决均登记 SERVER_CANDIDATE_REBINDING: REQUIRED_BEFORE_DEPLOYMENT。生产 compose 已有候选机制（deploy/candidate/build-candidate.sh＋.env 的 CANDIDATE_IMAGE＋upgrade.sh），rebinding 走此既有通道，不另起炉灶。

**路径澄清（D-M01）**：upgrade.sh 的仓库实际路径＝`deploy/upgrade/upgrade.sh`（与 `deploy/upgrade/verify_isolated.py` 同目录，仓库内存在、可读）；R1 审查按 `deploy/upgrade.sh` 查找故未读回。本单及授权包中所有「upgrade.sh」均指该路径。

**离线镜像加载与既有升级机制的兼容依据（D-M01）**：最终候选镜像 suzumail/stalwart:1.2.0-sales08r6 已按 SALES-08 绑定链建成（代码 53b9591f／镜像 id sha256:35eda33c…／二进制 sha256 04c7a7c3…），DEPLOY 不重建它，只解决「镜像如何以受保护的 pin 形态到达 Sakura」。build-candidate.sh 的保护语义是：部署 pin 必须是 **registry manifest digest** 引用（`<registry>/suzumail/stalwart:<ver>@sha256:<manifest>`），本地 image id 只作 CANDIDATE_IMAGE_ID 取证、**不得**作部署 pin；无 REGISTRY 时 CANDIDATE_DEPLOYABLE=false。离线方案与此完全同构、零脚本改动：
1. 镜像以离线包（docker save 导出）传到 Sakura 并 load，load 后先验 image id＝35eda33c…、二进制 sha256＝04c7a7c3…，不一致即停（内容绑定先行）。
2. 在 Sakura 本机起 host-local registry（127.0.0.1:5000，仅回环），把 load 的镜像**原样** push 进去，取得该 registry 中的 manifest digest。
3. 部署 pin 写为 `127.0.0.1:5000/suzumail/stalwart:1.2.0-sales08r6@sha256:<manifest digest>` 落入 compose .env 的 CANDIDATE_IMAGE，由 upgrade.sh 按既有机制消费；按 digest 拉回后再次比对 image id 与绑定值一致才许启动。
这样 pin 仍是 registry manifest digest（不是本地 image id）、CANDIDATE_DEPLOYABLE 的成立条件（存在可校验的 registry 引用）被满足，绑定保护没有被绕过，只是 registry 的位置从远端改成本机回环。此方法的实机演练证据（load→push→按 digest 拉回→image id 比对）在测试栈完成并随 R2 补件包提交（证据路径见授权包 R2 补充 §D-M01）。

- [ ] 补丁清单对齐：①已建 SMTP 会话撤销补丁（测试镜像 suzumail/stalwart:1.2.0-suzu-smtp3）；②SALES-06 authentication.rs 凭据过期执法补丁（R2 候选 28b15199 起，含 R3 返工的最终形态）；③R3 关账时登记的其余服务器侧差分（如有）。以 SALES-06 关账候选提交为唯一基线枚举，不许凭记忆列。
- [ ] 生产候选构建：自关账提交经 build-candidate.sh 构建，记录镜像 id＋Stalwart 二进制 sha256；与品牌批基线 suzu.2 的差分清单落档。
- [ ] 活体矩阵对**该候选镜像**复跑：SMTP 会话撤销 DATA/BDAT 两臂、凭据四态（有效/过期/冻结/删除）×全入口（IMAP/JMAP/SMTP/Passkey）矩阵、删除后再售隔离矩阵——全部在 UMIDORI 测试栈对候选镜像执行并留证。
- [ ] 部署装载：upgrade.sh 切 CANDIDATE_IMAGE 后 x:Http 热修四项读回 IDENTICAL（S4 的 Origin 改指如已执行则按新值）、引擎/账本零回归读回（沿品牌部署验收口径）。
- [ ] 登记：候选镜像 id/sha256 写入 DEPLOY 记录与仓内 DEPLOY.md（仓库收尾批并项）。

## 4. M-08 部署硬门检查表（源：SALES-05 R1 裁决 §五，四项均 PENDING）

- [ ] **Caddy 敏感 URL 日志保护**——S6 执行并留探针证据（dummy token 三处日志零命中，或无日志状态登记）。
- [ ] **正式 sender 统一片段链接构造器**——恢复验证/密码重置/续租确认等全部令牌邮件链接经同一构造器产出片段式（#…）链接，前端读取后即清 URL；代码读回＋一封真实测试信点开验。
- [ ] **sender 按 kind 路由模板**——dispatch_outbox 传递邮件 kind，恢复验证／密码重置／续租确认／PASSWORD_CHANGED 四类各发一封实测，模板与 kind 对应无误用。
- [ ] **实际通知发送与失败恢复**——经生产 sender（SMTP2GO 中继）真实发送成功一轮；注入一次发送失败，验 outbox 重试/退避与主链零影响。

## 5. 切换当日动作清单（浓缩版，供执行时逐项打勾）

1. G0 全门复核＋备份落盘（S0 基线读回）。
2. CF 加 login A 记录 → 双验生效。
3. 开 80 双层 → staging 签发预演 → 正式签发 → 证书落位 → 关 80 双层并读回。
4. 售卖两容器落位（带 limit）→ 内网自检＋资源读回。
5. Caddy 加 login 块 → Webmail 在 login 读回验。
6. x:Http 只改 Allow-Origin → 重启装载 → CORS 回归＋登录实测。
7. mail 块切售卖前端＋notify handle 同刻落位 → 三门户读回验＋邮件探针。
8. M-08 日志探针验（dummy token 三处零命中）。
9. Telegram token 同源复制 → getMe＋测试通知＋桥零改动复核。
10. J-02 真金一单全链（正式前端＋真邮箱＋E1/E2 通知＋对账）→ 开放商业入口。
11. DNS-RECORDS.md 与本单归档更新；24h MemAvailable 地板观察入台账。

## 6. 阻塞项与未决（如实登记）

- **前置批次未关账**：SALES-06 R3 返工在跑（截至本单定稿）；SALES-07（含 Telegram 分发器与正式 sender 接线，为 M-08 三项的代码前提）未开工；SALES-08 未开工。三者＋PRODUCTION_RELEASE 放行为 G0 硬前置，本备工不改变此序。
- **证书真实挑战未预演**：见 §0.2——以 S1 的 staging 先行签发缓解，残余风险为切换当日首次真实签发失败（回滚成本低：此时 login 尚无流量）。
- **退款无 API 路径**：讯虎通道硬限制，人工 SOP 入契约附件为 G0 项；J-02 退款腿按 SOP 演练，不作 API 验。
- **观察（非阻塞）**：备工读回时点（19:47）suzumail-proxy 容器显示刚重启约 37 秒，与并行执行的 D-08 临时路由撤除动作时间吻合，其后服务在位；切换当日 S0 须复核五容器 healthy 连续时长，异常先查因再开工。

## 7. 本单与附件的入仓位置（D-M01）

本 runbook 与两份附件已入仓（github.com/ziruiya/suzumail，main），审查一律以仓内路径读回为准：

- 本单：`deploy/SALES-DEPLOY-RUNBOOK.md`
- 退款人工 SOP 附件：`deploy/A-REFUND-MANUAL-SOP.md`
- 部署授权包（含 R2 补充）：`deploy/SALES-DEPLOY-AUTHORIZATION-PACKAGE-20261206.md`

仓内版与本地 research/ 原稿同源；修订先改原稿、再同步入仓并读回验证，禁止两边分叉。
