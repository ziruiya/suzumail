# SuzuMail 售卖站 DEPLOY 切换 Runbook（备工定稿，2026-12-03）

状态：**备工完成、未执行**。本文件只是切换当日的执行单；正式切换须等 SALES-06／07／08 全部关账且 PRODUCTION_RELEASE 放行后，按本单顺序执行。本单编写过程对生产 Sakura 与 DNS **全程只读**，未做任何切换、未加记录、未重启容器。

**R2 修订（2026-12-06，DEPLOY R1 裁决 D-M01／D-M02／D-M06）**：本文件连同 SOP 附件与授权包已入仓（`deploy/SALES-DEPLOY-RUNBOOK.md` 等，见 §7）；新增回滚总纪律（§2 前置节）；24h 内存地板与 72h 观察的关系、S0 邮件数据快照引用已对齐（§0.3、§1）；upgrade.sh 仓库路径与离线镜像加载兼容依据已写明（§3）。

**R3 修订（2026-12-06，DEPLOY R2 裁决 D-M01-R1／D-M03-R1／D-M04-R1）**：服务器切换已写入步骤序（新增 S2A：离线分发→upgrade.sh 切换→提交门），§3 清单删除「重新构建候选／复跑活体矩阵」的旧口径、与冻结镜像 sales08r6 对齐；新增商业入口模式切换与读回纪律（§2A），S2／S5／S8 的模式时点已冻结；§5 浓缩清单与上述同步——**本文件为部署日唯一执行版本，不留双口径**。生产 sender 装配（D-M04-R1）已在镜像 suzumail/sales:1.0.0-r3 落实（kind 路由＋统一片段构造器，证据 sales/evidence/deploy-r3/）。

**R4 修订（2026-12-06，DEPLOY R3 裁决 D-M01_UPGRADE_COMMIT_ORDER／D-M03_PRE_TRAFFIC_GATE，范围 RUNBOOK_ONLY）**：S2A 按 upgrade.sh 实文（`deploy/upgrade/upgrade.sh`，已逐行对照）重排——候选一律经 TARGET_IMAGE 参数传入，生产 .env 的 CANDIDATE_IMAGE 不再预改（由脚本在自身提交阶段经 persist_image 持久化）；脚本内部提交门与脚本退出后验收门已明确区分，删除「验收未过回滚 suzu.2」类表述，脚本提交后一律前向修复；S5 重排为硬门先于流量（先设 test＋授权名单→读回实际生效模式→确认名单外被拒→才切 Caddy 前门→切后复验），并补 notify 永久路由保全条款（S5 回滚点／S6／S8 失败处置三处对齐）。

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
- [ ] **SERVER_CANDIDATE_REBINDING 完成**（见 §3 检查表）：生产候选镜像含全部仅在测试候选上验过的服务器补丁，活体矩阵已在 SALES-08 对该镜像跑过并签收（部署日不复跑），镜像 id＋二进制 sha256 已登记。
- [ ] **M-08 四项部署硬门**有落地方案（见 §4 检查表）；其中 Caddy 敏感 URL 日志保护在 S6 验，sender kind 路由已于 DEPLOY R3 在装配层落实并经镜像内冒烟（证据 sales/evidence/deploy-r3/），S6 只做真实发送验。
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

### 商业入口模式切换与读回纪律（D-M03，强制）

售卖 APP 的 `SALES_COMMERCE_GATE` 三态（open／test／closed）由本纪律约束切换时点；程序只认显式配置、不会自行判断 J-02 是否已经签收，故模式切换是执行单的强制步骤而非运营约定：

| 节点 | 强制模式 | 说明 |
|---|---|---|
| S2 首次启动 | closed 或 test | 未显式设置拒绝启动；落位自检用 test，对外交易面尚未开放 |
| S5 前门切换 | test | 硬门先于流量：模式与授权名单在 Caddy 前门切换之前先行设置并完成两项读回（名单外 503 确认），切换后复验；仅名单内已验证身份可走全链，供 S8 的 J-02 使用 |
| S8 J-02 失败 | closed | notify 回调与支付对账保持运行（硬门只停新增交易）；已产生的真实付款按回滚总纪律处置 |
| S8 J-02 全部通过 | open | 仅在 PRODUCTION_RELEASE／商业入口开放放行后切换 |

**每次切换后必须读回实际生效模式**（只改 env 文件不算切换完成），两项读回缺一不可：

1. **进程读回**：`docker exec <sales 容器> printenv SALES_COMMERCE_GATE` 读回目标值，且 `docker inspect` 的容器 StartedAt 晚于 env 变更时刻（证明运行进程已带新值重启，而非旧进程残留）。
2. **行为探针**：经容器网络以未验证身份调用建单接口——closed／test 必须回 503 `SALES_CLOSED`；test 模式再以名单内已验证身份走通建单（证明名单通道可用）；切 open 后以普通身份建单成功为据；切 closed 后另以回调探针确认 notify 仍应答（验签失败回 fail 属正常应答，证明回调面对账未停）。

**不符停点**：任一读回与目标模式不符 → 停在当步、不进下一步，先查装配（env 注入、容器重启状态）再重读；J-02 失败切 closed 后同样完成两项读回，才许宣布入口已关。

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
3. **商业入口模式（D-M03）**：首次启动必须显式设置 `SALES_COMMERCE_GATE=closed` 或 `test`（生产装配未设置即拒绝启动，不存在静默 open 路径）；启动后按「商业入口模式切换与读回纪律」完成实际生效模式的两项读回，一致才算落位完成。
- 回滚点：`docker compose stop/rm` 两新服务，生产五容器零影响。注（D-M02）：此时销售库尚无真实资金事实，可整体摘除；**S8 产生真实付款后本条失效**，按回滚总纪律第三行处理。

### S2A 服务器镜像切换（Stalwart → sales08r6，upgrade.sh）

服务器候选已冻结为 suzumail/stalwart:1.2.0-sales08r6（绑定与版本戳兼容证据见 §3），本步只做分发与切换，**不重建、不复跑活体矩阵**：

1. 离线包（docker save 导出）传 Sakura 并 load；load 后双读回：image id＝sha256:35eda33c…、镜像内 Stalwart 二进制 sha256＝04c7a7c3…，不一致即停。
2. Sakura 本机起 host-local registry（127.0.0.1:5000，仅回环），把 load 的镜像**原样** push，取得其 manifest digest。
3. 由 manifest digest 构成部署 pin `127.0.0.1:5000/suzumail/stalwart:1.2.0-sales08r6@sha256:<manifest digest>`，作为下一步 upgrade.sh 的 TARGET_IMAGE 参数值；按 digest 拉回，比对 image id 与绑定值一致（此为分发验证，不写任何配置文件）。**生产 .env 的 CANDIDATE_IMAGE 在脚本运行前保持旧值不动**——新 pin 由 upgrade.sh 在自身提交阶段（隔离验证通过后）经 persist_image 持久化，执行者不得预改。
4. 执行切换：`TARGET_IMAGE=<上述 pin> deploy/upgrade/upgrade.sh run`（OPS_PUBLIC_ADDRS 等脚本必需 env 按 deploy/RUNBOOK.md 口径就位）。脚本内部顺序见第 5 步的提交门说明，执行者不干预脚本内部阶段。
5. **两道门必须分清（D-M01_UPGRADE_COMMIT_ORDER）**：
   - **脚本内部提交门（upgrade.sh 自身执行，执行者只观察与记录）**：停写隔离建立并验证（外部阻断、本地可达，记录 boot_id＋nonce）→ 停服＋restic 一致性快照＋check → override 试启动候选 → 隔离下验证（verify_isolated）→ **persist_image 把 TARGET_IMAGE 持久化进基线（生产形态即 .env 的 CANDIDATE_IMAGE）** → 去 override、平 compose up 并读回运行镜像＝TARGET_IMAGE → 置 phase=committed → **解除隔离＝提交点（生产写入自此恢复）**。脚本退出码 0 且 `.upgrade/<RUN_ID>/state.json` 的 phase=committed，才表示提交完成；以 `upgrade.sh status <RUN_ID>` 读回为准。
   - **脚本退出后验收门（本单的验收，不是提交门）**：运行容器 `.Config.Image` 与 pin 逐字一致；容器 healthy；x:Http 热修四项读回与 S0 存档 IDENTICAL（此时 Allow-Origin 仍为 mail，S4 未执行）；25/465/587/993 邮件探针全通；五容器 healthy。**验收发生在脚本返回之后，此时提交已经完成、生产写入已经恢复**——验收门与提交门不得混为一谈。

- 回滚点（与回滚总纪律对齐）：**脚本内、提交点之前**的失败由脚本经统一自动回滚门处理（隔离连续性可证明才整目录恢复快照＋基线双文件恢复，隔离全程持有、快照后零新生产数据；连续性不可证明时脚本拒绝自动回滚、置 phase=manual-incident-required 并退出 5，执行者停手、按 deploy/RUNBOOK.md §3 事故程序处置，**不得手工恢复快照**）。**脚本已提交（phase=committed）后无回滚路径**：`upgrade.sh rollback` 对 committed run 本就拒绝（退出 4）；脚本退出后验收门未过或其后发现问题，一律按回滚总纪律走**前向修复**，禁止恢复切换前快照、禁止「回滚 suzu.2」。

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

**顺序铁律（D-M03_PRE_TRAFFIC_GATE）：商业硬门必须先于公网流量成立。** 先在容器网络内把 gate 设为 test 并验实，再切 Caddy 前门；不许先切前门、后验模式。

1. **先设 test 模式＋授权名单**：在销售容器装配中设置 `SALES_COMMERCE_GATE=test` 并注入 J-02 授权测试名单（已验证恢复身份邮箱），重启销售容器使新配置生效（此时 mail 前门仍指向 Bulwark，销售站仅容器网络可达，公网无任何流量进入）。
2. **读回实际生效模式**：按模式纪律完成两项读回——进程读回（printenv＝test＋容器 StartedAt 晚于 env 变更时刻）；行为探针经容器网络执行（见第 3 步）。
3. **确认名单外被拒**：以未验证身份（名单外）调用建单接口必须回 503 `SALES_CLOSED`；以名单内已验证身份建单成功（证明名单通道可用）。任一不符 → 停在此步查装配，**不许切前门**。
4. **才切 Caddy 前门**：Caddyfile mail 块改：`reverse_proxy` 目标 bulwark:3000 → 售卖站服务（sales 容器端口）；notify 路径在此步按 S6 同刻落位（同一 mail 块内 handle 分流，先于前端兜底）。
5. **切后复验**：validate→reload；读回验：https://mail.nopei.com ＝售卖首页（选名大输入框＋三靓号卡）、https://login.nopei.com ＝Webmail 正常、inbound 块零变化、25/587/993 邮件探针全通；并经公网路径复验硬门——未验证身份建单仍回 503 `SALES_CLOSED`（证明硬门在公网路径上同样实际生效），不符停在此步、不许进 S6。
6. 旧会话说明：mail 域下 Bulwark 会话不迁移，用户在 login 重新登录（预期行为，切换公告口径）。
- 回滚点：mail 块改回 bulwark:3000＋reload（login 块保留无害），回到 S4 形态；**回退不得删除或覆盖已落位的 notify handle 分流**（见 S6 永久性条款）。

### S6 notify 永久路由＋M-08 日志门
1. notify 永久形态：mail 块内 `handle /api/v1/payments/cilipay/notify`（以售卖后端实际路由为准）→ sales 容器——**同机容器网络直达，不再经 WG 绕 UMIDORI**（D-08 临时形态至此退役）。公网伪签名请求回 `fail`（fail-closed）三视角验（本机/公网/支付机）。**永久性条款（D-M03）**：notify handle 一经落位即为永久路由，其后任何前门回退（回 Bulwark、置维护页）只许改前端兜底目标，**不得删除或覆盖 notify handle 分流**；J-02 失败且已产生真实付款时尤其如此——回调与对账必须持续可达（与 S8 失败处置呼应）。
2. M-08 Caddy 侧：现行 Caddy 无 access log——若切换后保持无日志，登记此状态为门证据；**若启用 access log，必须先配敏感参数过滤**（剥离 query 中的 token/key 类参数）才许开。验法：带 dummy token 的探针请求（query＋fragment 各一）→ grep Caddy 日志（如启用）＋售卖应用 access log＋Stalwart 日志，三处均无 token 原文；片段式链接（#fragment）本身不进任何服务端日志（浏览器不发送 fragment），应用侧日志脱敏为第二道。
- 回滚点：保留永久 notify handle 分流及销售后端回调、对账能力；仅允许恢复日志配置或前端兜底目标。必要时将商业入口切为 closed，并重新验证 notify 可达性。不得删除或覆盖永久 notify 路由。

### S7 Telegram 通知生产启用
1. token 同源复制：面板机 154.36.174.51 `/www/wwwroot/ticket-bridge/.env` 的 BOT_TOKEN → Sakura 售卖站运行环境 env（0600），chat_id=920975214 同文件落位。**不经聊天/仓库中转明文**，机对机复制后两端 sha256 指纹对版（只对指纹不对明文）。
2. getMe 读回 username=suzucs_bot；测试通知一封到 920975214；四类事件开关状态读回（E1–E4 按 telegram-notify-spec-20261203.md）。
3. 红线复核：客服桥进程/配置/state 零改动（读回桥服务 active）；@suzulife_bot 未碰。
- 回滚点：摘除售卖 env 中 token/chat_id＋重启 worker，通知静默、主链无感。

### S8 经正式前端全链真金复测（J-02）
1. 前置读回：按模式纪律确认 gate=test 实际生效（两项读回），未达 test 不开测。经 https://mail.nopei.com 正式前端走一单真实购买（测试地址、¥9.9 微信通道——与用户实测同路径）：下单→扫码付款→notify 到达（S6 永久路由）→**生产 Stalwart 真邮箱开通**（非模拟器）→E1/E2 Telegram 通知各到一条→查单对账三方一致。
2. 邮箱可用性验：新地址在 login.nopei.com 登录、收发各一封实测。
3. 退款腿：按人工退款 SOP 在台账登记并执行一遍流程演练（API 退款不可用为已知事实；是否真退该测试单按用户当日裁决，默认比照 2026-12-03 口径处理并记录）。
4. **模式收尾（D-M03）**：复测全过且经放行后，按模式纪律切 open 并完成两项读回（进程读回＋普通身份建单成功），才算商业入口开放完成；任一环失败→立即切 closed 并完成两项读回（含 notify 回调仍应答的探针），同时按各步回滚点退回最近绿色形态（mail 前门可临时回 Bulwark 或置维护页，不带病开放；**回退只改前端兜底，S6 的永久 notify 路由不得覆盖或删除**）。**但（D-M02）**：J-02 一旦已产生真实付款，失败处置改为「停新增交易＋保全全部资金事实＋前向修复」，**禁止**以恢复切换前快照或回滚销售库的方式处理；已开通的真实账户与邮件同理保全。
- 收尾：DNS-RECORDS.md 改写为切换后形态（login 新增、mail 角色变更）；本 runbook 勾选状态归档；备份目录补入切换后 Caddyfile/compose 终版。

## 3. SERVER_CANDIDATE_REBINDING 检查表（G0 内完成，缺一不许 S2）

背景：SALES-05/06 的服务器侧补丁只在 UMIDORI 测试候选上验过（生产现行 Stalwart 镜像为品牌批的 suzumail/stalwart:1.2.0-suzu.2）；GPT 各轮裁决均登记 SERVER_CANDIDATE_REBINDING: REQUIRED_BEFORE_DEPLOYMENT。生产 compose 已有候选机制（deploy/candidate/build-candidate.sh＋.env 的 CANDIDATE_IMAGE＋upgrade.sh），rebinding 走此既有通道，不另起炉灶。**R3 口径**：候选已冻结为 sales08r6 且绑定/兼容已在 R1 关闭，本表只列部署日核验项；构建与活体矩阵项已由 SALES-08 签收关闭，不在本单重开，切换执行位置见 S2A。

**路径澄清（D-M01）**：upgrade.sh 的仓库实际路径＝`deploy/upgrade/upgrade.sh`（与 `deploy/upgrade/verify_isolated.py` 同目录，仓库内存在、可读）；R1 审查按 `deploy/upgrade.sh` 查找故未读回。本单及授权包中所有「upgrade.sh」均指该路径。

**离线镜像加载与既有升级机制的兼容依据（D-M01）**：最终候选镜像 suzumail/stalwart:1.2.0-sales08r6 已按 SALES-08 绑定链建成（代码 53b9591f／镜像 id sha256:35eda33c…／二进制 sha256 04c7a7c3…），DEPLOY 不重建它，只解决「镜像如何以受保护的 pin 形态到达 Sakura」。build-candidate.sh 的保护语义是：部署 pin 必须是 **registry manifest digest** 引用（`<registry>/suzumail/stalwart:<ver>@sha256:<manifest>`），本地 image id 只作 CANDIDATE_IMAGE_ID 取证、**不得**作部署 pin；无 REGISTRY 时 CANDIDATE_DEPLOYABLE=false。离线方案与此完全同构、零脚本改动：
1. 镜像以离线包（docker save 导出）传到 Sakura 并 load，load 后先验 image id＝35eda33c…、二进制 sha256＝04c7a7c3…，不一致即停（内容绑定先行）。
2. 在 Sakura 本机起 host-local registry（127.0.0.1:5000，仅回环），把 load 的镜像**原样** push 进去，取得该 registry 中的 manifest digest。
3. 部署 pin `127.0.0.1:5000/suzumail/stalwart:1.2.0-sales08r6@sha256:<manifest digest>` **不预先写入生产 .env**——它只作为 upgrade.sh 的 TARGET_IMAGE 参数传入；脚本在自身提交阶段（隔离验证通过后）经 persist_image 把 pin 持久化进基线（生产形态即 .env 的 CANDIDATE_IMAGE）。按 digest 拉回后再次比对 image id 与绑定值一致才许启动（分发验证步，不写配置文件）。
这样 pin 仍是 registry manifest digest（不是本地 image id）、CANDIDATE_DEPLOYABLE 的成立条件（存在可校验的 registry 引用）被满足，绑定保护没有被绕过，只是 registry 的位置从远端改成本机回环。此方法的实机演练证据（load→push→按 digest 拉回→image id 比对）在测试栈完成并随 R2 补件包提交（证据路径见授权包 R2 补充 §D-M01）。

- [ ] 绑定基线（已冻结，不重建）：候选＝suzumail/stalwart:1.2.0-sales08r6（代码 53b9591f／证据 ab95f074／远端 main 2cb3f527）；补丁链 smtp3→sales06r3→sales08r2→…→sales08r6 已随 SALES-06／SALES-08 各轮签收逐项验过；版本戳兼容已实证（DEPLOY R1 裁决 SERVER_EDITION_COMPATIBILITY: PROVEN，生产数据副本双启读回通过）。**本单不重新构建候选、不复跑活体矩阵**——矩阵证据即 SALES-08 关账证据（sales/evidence/sales08-r4/、sales08-r4b/、sales08-r5/）。
- [ ] 身份读回（部署日，S2A 第 1 步）：离线 load 后 image id＝sha256:35eda33c…、镜像内二进制 sha256＝04c7a7c3…双读回，不一致即停。
- [ ] 分发与 pin（部署日，S2A 第 2–3 步）：host-local registry push 取 manifest digest 构成 TARGET_IMAGE 参数，按 digest 拉回比对 image id 一致（演练证据 sales/evidence/deploy-r2/）；生产 .env 的 CANDIDATE_IMAGE 保持旧值不动，新 pin 由 upgrade.sh 在提交阶段自持久化。
- [ ] 部署装载（部署日，S2A 第 4–5 步）：upgrade.sh 内部提交门由脚本自身执行、以 phase=committed 读回为准；其后的运行容器 `.Config.Image` 与 pin 逐字一致、x:Http 热修四项读回 IDENTICAL（S4 的 Origin 改指如已执行则按新值）、引擎/账本零回归读回（沿品牌部署验收口径）、邮件探针全通属**脚本退出后验收门**——验收失败走前向修复，不构成回滚触发。
- [ ] 登记：切换后镜像 id/sha256 写入 DEPLOY 记录与仓内 DEPLOY.md（仓库收尾批并项）。

## 4. M-08 部署硬门检查表（源：SALES-05 R1 裁决 §五，四项均 PENDING）

- [ ] **Caddy 敏感 URL 日志保护**——S6 执行并留探针证据（dummy token 三处日志零命中，或无日志状态登记）。
- [ ] **正式 sender 统一片段链接构造器**——恢复验证/密码重置/续租确认等全部令牌邮件链接经同一构造器产出片段式（#…）链接，前端读取后即清 URL；代码读回＋一封真实测试信点开验。（装配层已于 DEPLOY R3 落实：worker 装配统一经 `account_access.build_access_link` 构造，镜像内冒烟实证 sales/evidence/deploy-r3/；本项余下仅 S6 的真实测试信点开验。）
- [ ] **sender 按 kind 路由模板**——邮件组成按 outbox kind 路由（装配层逐 kind 调用 `dispatch_outbox(kinds=(kind,))`、以 kind 绑定 sender 组成），恢复验证／密码重置／续租确认／PASSWORD_CHANGED 四类各发一封实测，模板与 kind 对应无误用。（装配层已于 DEPLOY R3 落实并经镜像内冒烟，含「payload 诱饵字段不得改路由」用例，证据 sales/evidence/deploy-r3/；本项余下仅 S6/S8 的四类实测信验。）
- [ ] **实际通知发送与失败恢复**——经生产 sender（SMTP2GO 中继）真实发送成功一轮；注入一次发送失败，验 outbox 重试/退避与主链零影响。

## 5. 切换当日动作清单（浓缩版，供执行时逐项打勾）

1. G0 全门复核＋备份落盘（S0 基线读回）。
2. CF 加 login A 记录 → 双验生效。
3. 开 80 双层 → staging 签发预演 → 正式签发 → 证书落位 → 关 80 双层并读回。
4. 售卖两容器落位（带 limit）→ 内网自检＋资源读回 → gate＝closed/test 实际生效两项读回（模式纪律）。
5. 服务器镜像切换（S2A）：离线 load 双读回 → 本机 registry 取 digest 构成 TARGET_IMAGE（不预改生产 .env）→ upgrade.sh run（脚本内部提交门：隔离→快照→隔离验证→自持久化 pin→committed→解除隔离）→ 脚本退出后验收门全验（失败走前向修复，不回滚）。
6. Caddy 加 login 块 → Webmail 在 login 读回验。
7. x:Http 只改 Allow-Origin → 重启装载 → CORS 回归＋登录实测。
8. gate＝test＋授权名单先行设置并两项读回（名单外 503 确认，硬门先于流量）→ mail 块切售卖前端＋notify handle 同刻落位 → 切后三门户读回验＋公网路径 503 复验＋邮件探针。
9. M-08 日志探针验（dummy token 三处零命中）。
10. Telegram token 同源复制 → getMe＋测试通知＋桥零改动复核。
11. J-02 真金一单全链（正式前端＋真邮箱＋E1/E2 通知＋对账）→ 全过切 open 并读回／失败切 closed 并读回 → 开放商业入口。
12. DNS-RECORDS.md 与本单归档更新；24h MemAvailable 地板观察入台账。

## 6. 阻塞项与未决（如实登记）

- **前置状态（R4 更新）**：SALES-06／07／08 已全部关账（2026-12-04～06）；DEPLOY 授权审查经 R1／R2／R3 三轮累计关闭 4/6（D-M02／D-M04／D-M05／D-M06 已关，D-M04 于 R3 关闭、Sales 最终镜像绑定 suzumail/sales:1.0.0-r3）；R3 余 D-M01_UPGRADE_COMMIT_ORDER／D-M03_PRE_TRAFFIC_GATE 两处 runbook 顺序问题已随 R4 修订落实、待复审。剩余硬前置只有 PRODUCTION_RELEASE 放行本身，本备工不改变此序。
- **证书真实挑战未预演**：见 §0.2——以 S1 的 staging 先行签发缓解，残余风险为切换当日首次真实签发失败（回滚成本低：此时 login 尚无流量）。
- **退款无 API 路径**：讯虎通道硬限制，人工 SOP 入契约附件为 G0 项；J-02 退款腿按 SOP 演练，不作 API 验。
- **观察（非阻塞）**：备工读回时点（19:47）suzumail-proxy 容器显示刚重启约 37 秒，与并行执行的 D-08 临时路由撤除动作时间吻合，其后服务在位；切换当日 S0 须复核五容器 healthy 连续时长，异常先查因再开工。

## 7. 本单与附件的入仓位置（D-M01）

本 runbook 与两份附件已入仓（github.com/ziruiya/suzumail，main），审查一律以仓内路径读回为准：

- 本单：`deploy/SALES-DEPLOY-RUNBOOK.md`
- 退款人工 SOP 附件：`deploy/A-REFUND-MANUAL-SOP.md`
- 部署授权包（含 R2 补充）：`deploy/SALES-DEPLOY-AUTHORIZATION-PACKAGE-20261206.md`

仓内版与本地 research/ 原稿同源；修订先改原稿、再同步入仓并读回验证，禁止两边分叉。
