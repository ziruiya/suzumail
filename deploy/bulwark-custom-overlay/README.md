# Bulwark custom overlay（SuzuMail 品牌化＋中文默认＋zh/ja 时区补译）

BRAND-02 产物。本目录是 Bulwark Webmail 的**唯一**覆盖层，合并并取代
旧 `deploy/bulwark-i18n-overlay/`（已删除）：品牌、默认语言、补译一处维护。
施工路线＝品牌契约 SUZUMAIL-BRAND-V1.0 的 C/D 节四级路线，本包停在
第 1～3 级（原生运行时配置＋资源覆盖＋定点补丁），未启用第 4 级源码构建。

## 四级路线在本包的落地

### 第 1 级：原生运行时配置（deploy/host-mail/docker-compose.yml 的 env）

Bulwark 1.22.1 的管理配置存储（`.next/server/chunks/8588.js` 的 schema）
为每个品牌键都登记了运行时 env，且 `/api/config`、页面 title、
`manifest.webmanifest` 路由都读它。2026-12-02 在测试容器实测：

| env | 生效点（实测） |
|---|---|
| `NEXT_PUBLIC_APP_NAME=SuzuMail` | `/api/config` 的 appName（管理配置未设时的回退）、title、manifest name |
| `APP_NAME=SuzuMail` | 同上（schema envVar，优先级在管理存储内） |
| `APP_SHORT_NAME=SuzuMail` | manifest short_name |
| `APP_DESCRIPTION=...` | manifest description、`/api/config` 不输出但 og/meta 使用 |

同族 env 还存在（本包未用）：`FAVICON_URL`、`PWA_ICON_URL`、
`APP_LOGO_LIGHT_URL/DARK`、`LOGIN_LOGO_LIGHT_URL/DARK`、`PWA_THEME_COLOR`、
`PWA_BACKGROUND_COLOR`、`DOMAIN_BRANDING`（JSON，按域名覆盖以上键，
`/api/config` 与 manifest 路由都先读它）、`SOURCE_CODE_URL`、`HELP_URL` 等。
注意优先级：域名品牌 ＞ 管理后台存储值 ＞ env ＞ 内置默认。管理后台
（/admin 的 branding 设置）若被写入 appName，会盖掉 env——部署后不要在
后台改品牌键，或改后以本表为准复核。

不存在的原生项（实测确认）：`NEXT_PUBLIC_APP_DESCRIPTION`、
`NEXT_PUBLIC_DEFAULT_LOCALE` 的运行时形态——DEFAULT_LOCALE 是上游
**构建时**变量（编译产物里是 `"".trim()` 空串＋回退 `"en"`），运行时
设 env 无效，只能补丁（第 3 级 R3～R5）。

### 第 2 级：品牌资源覆盖（Dockerfile COPY，路径不变、内容换 Suzu）

上游默认配置把 favicon/登录 Logo/og-image 字标都指向
`/app/public/branding/Bulwark_*` 路径。覆盖层不改路径、只换文件内容，
所有默认引用自动闭合：

- `Bulwark_Favicon.svg`、`Bulwark_Logo_Color.svg/.png` ← Suzu 铃铛
  （正本 `~/workspace/your_files/logo/v2/`，橙 #F39800；SVG 为按品牌
  定版造型重绘的矢量版，PNG 为正本 bell-mark-transparent.png）
- `Bulwark_Logo_White.svg` ← 白色铃铛（深色背景登录页）
- `Bulwark_Logo_with_Lettering_*` ← 铃铛＋SuzuMail 字标（明/暗两版）
- 同批资产另以 SuzuMail_* 名字各存一份，供显式 env 配置使用
- PWA 图标 `icon-192/512`、maskable（明/暗）、`apple-touch-icon`、
  通知角标 `notification-badge-96x96`（白色铃铛剪影）全部换 Suzu

### 第 3 级：定点补丁（patch-bulwark-custom.mjs，fail-loud＋--check）

| 规则 | 内容 |
|---|---|
| R1 | zh/ja 时区四键补译（旧覆盖层逻辑原样保留，translations.json） |
| R2 | en/zh/ja 语言包（按各自 language_region.title 正向识别，含 .next 静态与服务端两份）内显示串 `Bulwark`→`SuzuMail`；程序标识（BulwarkMetadata、bulwark-* 存储键、bulwarkmail.org 链接）不匹配、不动 |
| R3 | next-intl 配置表达式默认回退 `"en"`→`"zh"`（服务端＋静态＋middleware 全部副本） |
| R4 | middleware 的 Accept-Language 协商步替换为默认语言：无 NEXT_LOCALE cookie 的全新请求一律 zh；cookie（用户手动选择）检查在此步之前、不受影响 |
| R5 | 服务端 getRequestConfig 的 Accept-Language 回退同样收敛到默认语言 |
| R6 | manifest 路由内置回退：name `Bulwark Webmail`→`SuzuMail`、description 默认文案、theme_color 默认 `#ffffff`→`#F39800`（env 已设时不触发，属双保险） |
| R7 | 显示名回退助手 `"Webmail"!==t?t:"Bulwark"`→`"SuzuMail"` |
| R8 | 对外生成标识：MDN 回执 reporting-UA 后缀 `; Bulwark Webmail`→`; SuzuMail`；WebAuthn `rp.name`→`SuzuMail`（RP ID＝主机名，不动） |
| R9 | sw.js 推送通知回退标题/正文 `Bulwark`→`SuzuMail`（缓存名是程序标识，不动） |
| R10 | 语言包外的硬编码显示串：默认主题作者 `author:"Bulwark"`、Logo `alt:"Bulwark Mail"`、OAuth 动态注册 `client_name:"Bulwark Webmail"`（同意屏显示名）、侧栏关于按钮 alt 回退、管理台加服务器页帮助文案（`bulwark-mobile` client id 等程序标识不动） |
| R11 | 客户端 locale 解析器（module 669241 及服务端副本）原本会在首访按 navigator.languages 协商、把 ja 浏览器在注水后翻成日语（SSR 是 zh 也不行）——短路为直接返回调用方给的回退（服务器/文档语言）；手动选择走设置存储与 NEXT_LOCALE cookie、不经此函数 |
| R12 | 恢复确认横幅 loader 注入（详见文末 R12 节） |
| R13 | 断网恢复自动增量同步（详见文末 R13 节）：SSE 状态事件处理器不再预先推进 pollingStates 记账，断网期间拉取失败的变更在恢复联网后由状态比对重新驱动 |
| R15 | 确认式状态消费（详见文末 R15 节）：checkForStateChanges 检出差异只登记待确认项，应用层经 networkRequest 成功刷新后才推进 pollingStates；未确认项由单一退避定时器再驱动；首次见到状态键也发出事件，全仓无静默播种 |

每条规则都声明最小命中数：命中不足、或源与已补丁目标都找不到，
构建以退出码 2 失败，不许静默跳过。`--check` 模式在构建内二次自检。

### 中文默认的完整语义（D 节验收口径）

优先级＝用户手动选择 ＞ 默认中文；浏览器语言不参与首次默认：

- 首次请求：middleware 按 路径语言 ＞ NEXT_LOCALE cookie ＞ 默认值
  决定 SSR 语言；R3 把默认值定为 zh，R4 摘掉 Accept-Language 协商，
  R11 再摘掉客户端注水阶段的 navigator.languages 协商（否则 ja 浏览器
  会在 SSR 后被翻成日语），故 en/ja/zh 浏览器首访均为 zh 且不翻转
  （测试栈 curl＋真实 Chromium 双法实测）。
- 手动切换后：语言选择写入 NEXT_LOCALE cookie（SSR 载体）＋
  localStorage `locale-storage`/`settings-storage`（客户端设置存储），
  刷新/重访保持；cookie 存在时 R4 不介入。
- 语言包全数保留（29+2 种），只改默认与优先级，不删包。

## 遥测（契约 F 顺带核查，2026-12-02 实测）

- 端点 `https://telemetry.bulwarkmail.org/v1/heartbeat`，状态存
  `/app/data/telemetry/state.json`；**默认 consent="off"**（测试栈
  现存状态文件实测），即默认不发；用户在设置里同意后才发。
- 关法（env，任一）：`BULWARK_TELEMETRY=off`（或 false/0/no）；
  或 `BULWARK_TELEMETRY_DISABLED=1`。本包未改生产口径，compose 未加
  此 env（保持上游默认 off-by-consent 行为）；如需硬关，部署时加
  `BULWARK_TELEMETRY=off` 即可。
- 更新检查另有 `BULWARK_UPDATE_CHECK` / `BULWARK_UPDATE_CHECK_URL`
  env（状态存 /app/data/version-check/），本包未动。

## 残留 Bulwark 字符串（分类，验收口径内）

- **显示文本（已知残留，留 BRAND-04 联合验收处置）**：其余 26 种
  语言包内的 Bulwark 显示串（本包只处理契约 D-04 的中日英三语）；
  manifest screenshots（上游界面截图，须部署后用真实 SuzuMail 界面
  重拍）；插件目录内置条目描述等边缘串。
- **程序标识（按契约不改）**：`BulwarkMetadata`（JMAP 扩展）、
  `bulwark-*` localStorage/缓存/CSS 标识、请求头 `X-Bulwark-*`、
  插件信息 `product:"Bulwark Mail"`、内部域名校验 `bulwark.invalid`、
  package.json 的 name/description/author（非界面元数据）。
- **法律与元数据（合规例外）**：bulwarkmail.org 文档链接（语言包内
  的帮助链接 URL）、AGPL 署名与许可证文本。

另注意：补丁不改 .next 的 BUILD_ID 与 chunk 文件名，已部署过的
浏览器可能从旧 Service Worker 缓存读到旧 chunk；全新部署无此问题，
存量换版时列入 BRAND-04 的 SW 缓存淘汰核查。

## 构建与使用

```sh
docker build -t suzumail/bulwark:1.22.1-suzu.2 deploy/bulwark-custom-overlay/
```

镜像标签规则：`suzumail/bulwark:<上游版本>-suzu.<n>`。部署侧
（deploy/host-mail 的 Bulwark 服务）引用此标签＋第 1 级 env。
`deploy/install.sh` 会在拉取镜像前自动构建本覆盖层。

## BRAND-04b：PWA 图标定版替换（2026-12-02）

按 GPT 定版规格 `~/workspace/suzumail-deploy/research/pwa-icon-design-20261202.md`
（`SUZUMAIL_PWA_ICON_DESIGN: APPROVED`）机械生产，替换 BRAND-02 的临时图标：

- 母版 5 件＋产物 8 件＋notification-badge，存档与全量 SHA256：
  `~/workspace/suzumail-deploy/research/brand04b-pwa-icons/`（含生成脚本
  produce.py／trace_svg.py，Pillow 10.2.0，Lanczos、每档从母版直出）。
- 构图：any 铃铛 63.9%／68.6%（玻璃砖正本直缩）；maskable 独立母版
  （玻璃纹理满幅不透明＋铃铛宽 51.0%），安全圆逐像素自验：1024/512/192
  三档铃铛层越界像素均为 0，bbox 最远角点半径 37.31%＜40%；
  apple-touch 铃铛高 62.0%、满幅不透明；favicon 为光学校正版
  （32px 实测横缝 3px／圆孔 6px／竖缝 2px，16px 横缝 1px／圆孔 2px）。
- maskable 明/暗两名同内容＝规格的深色模式单变体口径。
- compose 新增 `PWA_BACKGROUND_COLOR=#C9D6E4`（manifest background_color）
  与 `PWA_THEME_COLOR=#F39800`（实测同时驱动 manifest 与 HTML
  `<meta name="theme-color">`，缺之 meta 停在上游 #ffffff）。
- **权限教训**：本仓在本 VM 为组共享 0660，Docker COPY 保留源权限，
  0660 的 public 资产在镜像内对 nextjs 用户不可读，PWA 图标路由
  `EACCES open /app/public/apple-touch-icon.png` 全线 500。Dockerfile
  已加显式 `chmod 644` 归一化（不依赖上下文权限），资产源文件亦已 644。
- 独立容器复验（brand04btest，已清理）：manifest 全文读回
  name/short_name=SuzuMail、theme #F39800、background #C9D6E4、图标
  purpose 标注正确；13 个图标/favicon URL 全 200 且 sha256 与源资产
  逐一一致；`/api/pwa-icon/180` 出图与 apple-touch-icon.png 逐字节
  相同；登录页 title=SuzuMail、meta theme-color=#F39800。

## 产物身份

- **基础镜像**：`ghcr.io/bulwarkmail/webmail:1.22.1`，digest 钉版
  `sha256:fa3f75716ebce58fdea0fe31d0202b5d42c5396ad943c774ff311556c433c307`。
- **覆盖层产物**：`suzumail/bulwark:1.22.1-suzu.2`。现行 UMIDORI 实建镜像
  ID `sha256:4ad43e1e1b34d7bd4823cafd02563b99ac92e1db730b555b338a9137a64b5f31`
  （BRAND-04b，2026-12-02 22:2x，构建内 patch＋--check 均 failures=0；
  取代 BRAND-02 的 4b0034ec… 与同日中间构建 393dc8ca…（0660 权限版，
  已弃））。重建后 ID 应与此一致，不一致时先查基础 digest 与补丁
  脚本是否被改动。
- **恢复确认横幅版（2026-12-06，购买流程修正批）**：产物
  `suzumail/bulwark:1.22.1-suzu.5`，UMIDORI 实建镜像 ID
  `sha256:349f0326e6baf1bd51cb8af95c6c9f01dc010c7e092916d5924a910b3a951fa1`
  （R12 injected=3、patch＋--check 均 failures=0）。新增
  suzu-recovery-banner.js（R12 loader 注入）。中间版 suzu.4
  （015db75e…）因标记信搜索用中文主题作 Stalwart subject 过滤、
  索引不命中中文子串而废弃；suzu.5 改英文主题过滤＋客户端兜底
  扫描，活体全链通过。生产 suzu.3 由本批部署替换为 suzu.5。
- **BRAND-04b 图标资产 SHA256**（branding/ 内，节选全量见存档）：
  icon-192 `5b29bc8c2824472b…`、icon-512 `1cb590b0404231ba…`、
  maskable-192 `d461ab6dc4e5b1de…`、maskable-512 `830d570e958cccf1…`、
  apple-touch-icon `0add7cef541fd86c…`、favicon.svg `1d6db01747fd51d6…`、
  favicon.ico `e7f4697d7fbcda22…`、favicon-32 `55da67fb4c67fedd…`、
  notification-badge `c03a97fcc4af8a90…`。

## 升级维护（每次 Bulwark 升版必走）

1. 更新 Dockerfile 的 FROM 为新版标签＋新 digest（`docker pull` 后以
   RepoDigests 读回，不许只写标签）。
2. 重跑构建：任一规则命中不足会直接失败——按失败规则人工核对新版
   chunk 结构后更新补丁脚本/translations.json，不许放宽最小命中数
   蒙混过关。
3. 若上游已把 zh/ja 时区四键译好，R1 会因找不到源块失败，届时删
   translations.json 的对应块并在本文件记一笔；若上游原生支持
   运行时默认语言且语义满足「手动＞默认 zh＞浏览器」，可退役
   R3～R5 并记一笔。

## R12：恢复邮箱确认横幅（2026-12-06 验证后移改令）

背景：主人改令把恢复邮箱验证从「购买前」后移到「开通后」。开通
完成时销售侧签发同一验证令牌的两封信——恢复邮箱一封＋新邮箱内
标记信一封（kind=RECOVERY_VERIFY_INBOX，主题「SuzuMail 请确认
您的恢复邮箱 / …」）。用户登录邮箱后须在界面顶部看到横幅并能
一键确认，确认后横幅消失。

实现（本包内）：
- `suzu-recovery-banner.js`（Suzu 自有代码，Dockerfile COPY 到
  /app/public/）：登录态下经 Bulwark 同源 JMAP 代理
  （/api/account/stalwart/jmap，cookie 鉴权）在当前账户邮箱里按
  主题找标记信、提取 #token=，向销售 API 查状态并渲染顶部横幅：
  pending→「立即确认」（POST 销售确认端点）；expired→「重新
  发送」（POST /recovery-banner/resend 后轮询新标记信接续）；
  confirmed→不渲染。令牌只在内存/请求体，不落 storage/URL。
- 补丁规则 R12：把一行 loader（带 `suzu-recovery-banner-loader`
  标记注释）追加到含「Skip to message list」的应用外壳 chunk
  末尾；fail-loud 与幂等口径同其余规则。
- 销售 API 侧 CORS 只放行 https://login.nopei.com 源对
  recovery-banner/* 与 recovery-verifications/confirm（env
  SALES_BANNER_ORIGIN 可覆盖）；横幅脚本的销售基址默认按
  login.→mail. 同域推导，localStorage `suzu-sales-base` 可覆盖
  （仅测试栈用）。

升级维护：Bulwark 升版时若外壳 chunk 不再含该无障碍链接串，
R12 会 fail-loud，届时按新外壳结构重新定位注入点并实测横幅
显隐全链后再发版。

## R13：断网恢复后原会话自动增量同步（2026-12-07 功能差距补做）

背景（P3 终验第 3 项登记的差距，2026-12-07 双场景复现定版）：
断网期间到达的新邮件，恢复联网后原会话不自动呈现（实测 120 秒
以上无变化），须手动刷新/重登；新会话首屏即见。

根因（JMAP 推送客户端 processSSEEvent，静态 chunk 8612＋服务端
chunk 1644 两份同构）：SSE StateChange 事件到达时，处理器先把
内部记账 pollingStates/reportedStates 推进到新状态、再回调应用层
去拉 Email/changes。若这次拉取因断网失败，变更已被记账「消费」：
恢复联网后 online 处理器调 checkForStateChanges 比对状态无差异，
永不重发事件；单账户会话又无轮询兜底（慢轮询仅多账户或 SSE 槽位
失败时启动），变更对本会话永久丢失。服务端无责（Email/changes
按 sinceState 实测正常返回增量与新状态）。

修复（补丁规则 R13）：从 SSE 事件处理器中摘掉 pollingStates 的
推进一节（正则回溯引用锁定全部重复标识符，只命中该记账表达式；
checkForStateChanges 自身的推进形状不同、不受影响）。reportedStates
去重与回调照旧。在线路径行为不变；断网丢拉取时，恢复联网/标签页
回可见/SSE 重连任一触发的状态比对都会重新检出差异、重发
StateChange，应用层以自有 sinceState 重跑 Email/changes 增量合并：
幂等（状态锚定，重复事件只得空增量）、不刷新页面（草稿与撰写态
不丢）、不经过本地待发队列（不重复投递）。SSE 静默死亡由既有
90 秒 ping 看门狗重连、重连成功时同样触发状态比对，一并自愈。

升级维护：Bulwark 升版时若推送客户端记账表达式变形，R13 会
fail-loud，届时按新代码重新核对「事件处理器是否预先推进状态
记账」这一不变量后再调整规则。

## R15：确认式状态消费（2026-12-07 功能差距补做 R4）

背景：轮询比对路径（checkForStateChanges）与 R13 修的 SSE 路径有
对称缺陷——比对检出差异、发出 StateChange 的同一刻就推进
pollingStates，应用层没有确认回执；若全部刷新腿在瞬断窗口内
失败且此后服务器无新变化，变更被永久消费（suzu.11 上活体证实：
比对成功、13 次刷新全失败、解除故障后 90 秒不收敛）。GPT R3
裁决否决了「40 秒延迟落账」的 R14 方案（延长时间不等于确认，
且定时器无代际绑定）——R14 从未部署。本规则按裁决的方案 A
（应用层成功合并后确认消费）重做。

机制（四个子补丁，同在推送客户端类内，静态/服务端两 chunk）：
A) 比对差异循环：发出条件去掉「基线须已定义」的要求（首次见到
   状态键同样发出事件）；未变化键照旧写回同值；变化键不再推进
   账本，只登记待确认项 _psP[key]={v:新状态, g:当前账本对象}，
   并装配再驱动（见 C）。
B) 发出 StateChange 后调用再驱动装配 _psKick。
C) _psKick（在 A 的登记分支内懒定义并即时调用）：单一句柄
   _psT、退避 10s→20s→40s→60s 封顶（_psN）、回调绑定装配时
   的账本对象（代际校验，会话重置后自动失效）、无待确认项即
   停并复位退避。待确认项在每次比对时都会被重新检出差异并
   重发事件，不依赖定时器本身。
D) 确认钩子 _psCf：在 networkRequest 成功返回前执行（只有应用
   层流量走 networkRequest；轮询批直走 authenticatedFetch，
   不会自确认）。按 callId 配对请求/响应，成功的
   Email/Mailbox/Calendar/CalendarEvent/SieveScript 类
   changes|query|get 响应即视为该账户该类型的合并确认：
   待确认项的代际与当前账本一致才推进 pollingStates 并销项；
   全部销清后清定时器、复位退避。
E) fetchCurrentStates 删除静默播种写入：全仓不再有「先播种
   后比对」的路径，基线建立一律走 A 的发出＋确认流程（消除
   初始加载与首次播种的竞争窗口）。

不变量：未被应用层确认的变更永不因时间经过被消费；断网/429
期间额外流量只有退避节奏的比对批；会话关闭/重初始化后旧
待确认项与旧定时器不得写入新账本（代际绑定）；在线正常路径
不变（SSE 直达、增量合并、无整页刷新）；草稿/待发队列不
受影响。

验证（对补丁后出货代码原文的确定性故障注入，双 chunk 一致）：
比对发出后账本不推进、待确认登记；130 秒全腿失败期间再驱动
按 10/20/40/60s 退避共发出 5 次、账本始终未推进、待确认仍在；
应用层 Email/changes 成功后确认到达、账本推进、待确认销清、
定时器清除、退避复位；其后比对静默；会话重置后旧确认与旧
再驱动均不污染新账本；空账本首次比对发出事件、不静默播种。

升级维护：同 R13——升版时先核对「状态消费是否与应用层确认
关联」这一不变量，锚点变形即 fail-loud 后再调整规则。
