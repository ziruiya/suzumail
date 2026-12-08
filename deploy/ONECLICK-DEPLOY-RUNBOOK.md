# ONECLICK-01 部署与回滚 Runbook（R4 版，2026-12-08）

适用：ONECLICK-01（一键配置：自动发现＋签名描述文件）首次生产部署，
以及此后任何一轮涉及同一批状态对象的变更。阶段门按 GPT 终审 R1
裁决的 G0–G8 执行：**任何阶段失败不得推进下一阶段**；售卖 gate
全程维持 `test`，不随本批切换。

每阶段给出：动作 → 验证 → **回滚**（回滚对象与步骤逐项写明，
对应 R1 的 M-09）。所有回滚都以「恢复运行态并读回验证」为准，
只恢复 Git 工作树或 JSON 文件不算回滚完成。

---

## G0｜候选冻结

- 动作：记录候选提交 HEAD/TREE、Bulwark 与 configsvc 两张镜像的
  image ID 与构建来源，写入当批部署日志。
- 验证：仓库远端 ref 与本地 HEAD 一致；镜像 ID 与测试栈验收时
  一致。
- 回滚：无状态变更，无回滚。

## G1｜备份与基线采集

备份对象（存目标机 `/root/muse-backups-<日期>-oneclick/`，逐项登记）：

1. 活 Caddyfile（Sakura `/srv/suzumail/deploy/proxy/Caddyfile`）
   与活 compose 文件（mail 主机与 proxy 两份）的原始副本。
2. Stalwart 配置对象导出：经管理 API 导出将被 G4 修改的全部
   对象——至少 `x:SystemSettings`（含 services 图）整对象，
   以可回贴的 JSON 形式保存，并记录导出时刻的 autoconfig /
   autodiscover 文档原文各一份（回滚后逐字比对用）。
3. DNS 基线：nopei.com 区全量记录导出（Cloudflare API 读回），
   标注 G2/G7 将新增的每一条记录名。
4. 镜像基线：现行 Bulwark 镜像 tag 与 image ID（回滚目标）。
5. 证书基线：`/data/certs` 现有文件清单与 certbot lineage 清单
   （`certbot certificates` 输出存档）。

- 验证：备份目录文件数与清单一致、随机抽一份可读回。
- 回滚：无状态变更，无回滚。

## G2｜DNS 与证书准备

- 动作：
  1. 新增三条 CNAME：`autoconfig`、`autodiscover`、`ua-auto-config`
     → `inbound.nopei.com`（DNS only 灰云）。**暂不发布** SRV 与
     `_ua-auto-config` TXT（留 G7）。
  2. 按既有「临时开 80」双层流程（ufw＋Sakura 面板过滤器）为三个
     主机名各签发一张 certbot 证书，装入 `/data/certs/<host>.{crt,key}`；
     签后立即关回 80。验证完整证书链与续期 dry-run
     （`certbot renew --dry-run` 或等效钩子检查）。
  3. 生成**专用描述文件签名密钥对**（M-02）：在宿主机
     `/srv/suzumail/signing/` 生成一对仅用于 CMS 签名的密钥
     （自签证书，CN=`SuzuMail Profile Signing`，EKU 含 code
     signing，目录 0700、key.pem 0600 root）。**不得**复用或复制
     任何 TLS 私钥到该目录。
- 验证：三主机名解析双源读回一致；证书链 `openssl verify` 通过；
  签名目录权限读回（0700/0600）；用该密钥对测试文件试签＋验签。
- **回滚**：
  - 删除本阶段新增的三条 CNAME（逐条按名删除，删后读回确认）。
  - `certbot delete` 删除三个新 lineage，并删除 `/data/certs`
    下三个新主机名的 crt/key 文件；续期钩子若有新增条目一并
    撤除，恢复 G1 证书基线清单后读回比对。
  - 删除 `/srv/suzumail/signing/` 整个目录（签名密钥撤除）。

## G3｜Configsvc 启动、资源预算落实与 Proxy 入网

- 动作：按仓库 `deploy/host-mail/docker-compose.yml` 模板把
  `oneclick-configsvc` 落入活 compose（镜像＝G0 冻结 ID；
  专用 `oneclick` 网络随之建立），仅启动该服务。
- 验证：容器 healthy；`GET /config/healthz`（经内网）200；
  资源上限读回（mem 48m、pids_limit 64、/tmp 32m）；
  容器内确认**不存在**任何 Let's Encrypt 路径与 login 私钥
  （`ls /etc/letsencrypt` 应为不存在）；实签一份测试邮箱的
  描述文件并验签；从邮件内网容器尝试连 configsvc 应不通
  （网络隔离负测）。
- **回滚**：`docker compose stop/rm oneclick-configsvc`，删除
  `oneclick` 网络，活 compose 恢复 G1 原始副本并读回；
  `/srv/suzumail/signing/` 的去留按回滚深度决定（整批回滚才删，
  见 G2 回滚）。

### G3 附一｜资源限制落实到全部既有容器（M-03-R2，R4 阶段隔离修订）

新预算（模板合计 1408MiB）只改 compose 文件**不会**自动进入
运行态：普通 `docker compose restart` 不应用新的 `mem_limit`，
必须**重建容器**才生效。本阶段与 configsvc 落位同批执行。

**阶段隔离（R4 定版，硬约束）**：G3 对活 compose 的改动严格
限于三类——(a) 六个服务的资源限制（`mem_limit`）；(b) 新增
`oneclick-configsvc` 服务定义（G3 主段）；(c) proxy 的网络
成员（附二）。除此之外**一律不动**：

- **禁止**把活 compose 整体替换为仓库模板。整体替换会把其他
  独立批次尚未生效的模板变更一并带入生产，也可能覆盖其他
  批次已经在活 compose 里生效的生产配置。
- 每个既有服务的 `image:` 字段保持 G1 记录的生产镜像**逐字
  不变**。特别是 **Bulwark 镜像只能在 G6 切换**——G3 的 compose
  里出现 suzu.30 即为阶段越界，立即停手回滚本阶段。
- 其余字段（环境变量、卷、端口、depends_on 等）与 G1 基线
  逐字一致；改动前先以 G1 备份对活 compose 做 diff，diff 必须
  只含上述三类行，超出即停手报告，不许先改后报。

- 动作：在活 compose 上做最小 diff（仅三类改动），然后对六个
  服务**逐个**执行 `docker compose up -d --no-deps <服务>`
  重建——`--no-deps` 保证 compose 不因 depends_on 关系顺带
  重建本阶段之外的依赖/被依赖服务（例如重建 stalwart 时不得
  连带重启 bulwark）；个别服务未被触发重建时用
  `docker compose up -d --no-deps --force-recreate <服务>`
  强制。六个服务：stalwart、bulwark、attachlimit、
  storage-scanner、oneclick-configsvc、proxy。每重建完一个，
  立即核对其余五个容器的容器 ID 与 Created 时间未变，变了
  即说明发生了阶段外重建，停手报告。若某服务无法在不触碰
  其依赖服务的前提下重建，停手升级裁决，不许自行扩大本
  阶段范围顺带重建。
- 验证（逐容器运行态读回，缺一不可）：对每个容器执行
  `docker inspect -f '{{.HostConfig.Memory}}' <容器名>`，读回值
  必须与预算表逐项一致（字节）：stalwart 1073741824（1024MiB）、
  bulwark 134217728（128MiB）、attachlimit 50331648（48MiB）、
  storage-scanner 134217728（128MiB）、oneclick-configsvc
  50331648（48MiB）、proxy 33554432（32MiB）；再以
  `docker stats --no-stream` 留一份六容器快照存部署日志；
  **并逐容器读回镜像 ID 与 G1 镜像基线比对**，六个既有服务
  全部一致才算本阶段完成（防提前换装/镜像漂移）。
- **回滚（只逆转本阶段三类改动）**：在**当时的**活 compose
  上逐项反向修改——六个服务的 `mem_limit` 改回 G1 原值
  （stalwart 1280／bulwark 256／attachlimit 128／
  storage-scanner 192／proxy 64MiB）、删除 configsvc 服务
  定义（本体停用按 G3 主段回滚）、proxy 网络恢复为仅
  internal（按附二回滚）；然后按同样方式逐个
  `docker compose up -d --no-deps <服务>` 重建受影响容器，
  逐容器 `docker inspect` 读回确认原上限与原镜像均已恢复。
  **禁止**用 G1 备份整文件覆盖活 compose 做回滚——G1 之后
  其他批次可能已在活 compose 落地新配置，整文件恢复会把
  那些配置一并抹掉。紧急情况下可用 `docker update --memory`
  对单个运行中容器临时改值，但事后必须把 compose 文件同步
  回同一数值并重建读回，禁止运行态与 compose 长期不一致。

### G3 附二｜既有 Proxy 容器加入专用 oneclick 网（M-09-R4）

M-06 的关闭条件要求**实际运行中的** Proxy 已入专用网，仅
创建网络与 configsvc 容器不算完成：

- 动作：更新后的活 compose 中 proxy 服务同时挂 `internal` 与
  `oneclick` 两网；执行 `docker compose up -d proxy` 重建
  proxy 容器使其入网（普通 restart 同样不应用网络变更）。
- 验证：`docker inspect -f '{{json .NetworkSettings.Networks}}'
  suzumail-proxy` 读回同时含 internal 与 oneclick；在 proxy
  容器内解析并连通 configsvc（经 G5 路由的 `/config/*` 请求
  返回 200，或容器内直连 `oneclick-configsvc:8080/config/
  healthz` 200）；从任一仅在 internal 网的容器（如 bulwark）
  解析 `oneclick-configsvc` 应失败（隔离复核）。
- **回滚**：活 compose 恢复 G1 原始副本（proxy 仅 internal
  网），`docker compose up -d proxy` 重建，inspect 读回确认
  oneclick 已不在其网络集；configsvc 本体的停用与网络删除
  按 G3 主段回滚执行。

## G4｜Stalwart 配置应用

- 动作：以仓库 `deploy/config/settings-manifest.json` 对生产
  Stalwart 执行 apply-settings（预期 diff 仅 ONECLICK-01 两项：
  services 图删除 pop3 条目、smtp cleartext 旗标），随后重启
  Stalwart 容器装载。
- 验证：重启后 healthy；JMAP 认证读回；autoconfig 文档＝IMAP 993
  SSL＋SMTP 587 STARTTLS＋465 SSL、无 POP3；POX 同口径；
  **587 在未建立 TLS 时不接受认证**（明文 AUTH 探针应被拒，
  R1 的 PRODUCTION_LISTENER_CONSISTENCY 项）；真实邮件收发各一封。
- **回滚**（配置回滚红线：**只回配置对象，绝不恢复数据快照**，
  队列与期间新增邮件必须保全）：
  1. 把 G1 导出的原 `x:SystemSettings` 对象经管理 API 回贴
     （或按清单反向 patch：恢复 pop3 条目与原 cleartext 值）。
  2. 重启 Stalwart 容器装载。
  3. 读回验证：autoconfig/POX 文档与 G1 保存的原文逐字一致、
     healthy、邮件收发正常。三者缺一不算回滚完成。

## G5｜Caddy 配置加载

- 动作：将 G0 候选的发现主机块（路径白名单版）与 `/config/*`
  分流合并入活 Caddyfile；`caddy validate` 通过后 reload。
- 验证：三发现主机的白名单路径可用、非白名单路径（含 /admin、
  /jmap）一律 404；login 的 `/config/mobileconfig` 与
  autoconfig 的 `/email.mobileconfig` 以**同一邮箱**各取一份，
  均 200；两份描述文件**分别**以 openssl 验签通过后，解出
  plist 逐项比对**语义一致**（邮箱、收发服务器、端口、UUID
  相同）——独立生成的 CMS 签名结果可能相同，也可能不同，
  不以字节一致性作为验收条件；以分别验签成功及 plist 语义
  一致为准（M-09-R2）；既有 mail/login 路由不退化。
- **回滚**：以 G1 备份的活 Caddyfile 原始副本覆盖，validate 后
  reload，读回既有路由（mail/login/JMAP）恢复 200。

## G6｜Bulwark 换装

- 动作：仅重建 `bulwark` 服务为 G0 冻结镜像（suzu.30），其余
  服务不动。
- 验证：healthy；7 场景实测全过（登录进设置／已登录直达／硬刷新／
  未登录直达后认证跳转／子页切换／双 loader 同触发仅一份脚本
  标签／管理员界面不出现入口）；原功能回归（收发、恢复横幅）。
- **回滚**：bulwark 服务改回 G1 记录的旧镜像 tag 重建单服务，
  healthy＋登录＋设置页读回验证。

## G7｜发现记录正式发布

- 动作：发布 SRV 集（优先级 0、权重 1，目标端口如下：
  _imaps._tcp→inbound.nopei.com:993／_submission._tcp→
  inbound.nopei.com:587／_submissions._tcp→inbound.nopei.com:465
  ／_jmap._tcp→inbound.nopei.com:443／_caldavs._tcp→
  inbound.nopei.com:443／_carddavs._tcp→inbound.nopei.com:443
  ／_autodiscover._tcp→autodiscover.nopei.com:443）。其中
  _caldavs 与 _carddavs 系冻结设计清单原有条目（Stalwart 在
  443 上原生提供 CalDAV/CardDAV，无排除依据，M-09-R3 恢复）；
  从**实际公网** PACC 响应计算 SHA-256 摘要，最后发布
  `_ua-auto-config` TXT（`v=UAAC1; a=sha256; d=<摘要>`）。
- 验证：双源 DNS 读回；TXT 摘要与现服 PACC 文档重算一致。
- **回滚**：逐条删除本阶段 SRV 记录；TXT 删除，或在 PACC 路由
  仍保留时按回滚后实服文档重算摘要改回——**回滚后 TXT 必须与
  当时实服的 PACC 文档一致**，不一致即回滚未完成。

## G8｜公网最终验收

- 动作：双源 DNS、TLS 链、Autoconfig/POX/JSON/PACC、CMS 验签、
  邮件实际收发、五容器＋configsvc 资源状态、587 明文认证拒绝，
  逐项留证。
- **回滚**：按 G7→G2 的逆序逐项执行各阶段回滚（先撤发现记录，
  再 Bulwark、再 Caddy、再 Stalwart 配置、再 configsvc，最后
  证书/DNS/签名密钥），每步读回验证。

## 常设记账项

- **IOS_PHYSICAL_DEVICE_VERIFICATION: PENDING_OWNER_ACCEPTANCE**。
  验签成功／证书受信任／系统显示已验证／实际账户安装成功是四个
  不同层次，分别记账，不得合并记 PASS。专用签名证书（M-02）
  的 iOS 显示效果属本项，主人真机确认前不得宣称已验证。
- **Caddy 访问日志（M-10）**：仓库模板未启用访问日志；2026-12-08
  读回 Sakura 活 Caddyfile 同样未启用（无 `log` 输出指令）。若
  今后启用，必须过滤查询串（至少掩码 email 参数）且保留期
  ≤30 天；configsvc 自身请求日志只记方法、路径与状态码、
  不记查询字符串（R3 起），邮箱不可能以明文或 URL 编码
  形态进入其日志，其余日志行仍过应用层掩码。
- **签名密钥轮换**：替换 `/srv/suzumail/signing/` 下 cert/key
  即生效（openssl 每请求实时读取）；轮换后重跑 G3 的实签验证。
  旧密钥不保留副本（描述文件无长期验证需求）。
