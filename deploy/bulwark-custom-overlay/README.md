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
| R16 | 合并确认式状态消费（详见文末 R16 节）：checkForStateChanges 检出差异只登记待确认项，确认只认邮件存储层自身的合并提交信号（R16-W/E）；未确认项由按代际隔离的退避再驱动持续重发；首次见到状态键也发出事件，全仓无静默播种 |
| R27 | 一键配置 loader 注入（详见文末 R27 节）：与 R12 同锚点把 /suzu-oneclick.js 的 loader 注入 app-shell chunk；脚本在设置导航加「一键配置」入口，modal 内含按账户签名的 .mobileconfig 下载（configsvc）与依赖自动发现的分平台引导 |
| R28 | 一键配置 loader 的设置页补注入（详见文末 R27 节）：实测 /settings/* 不加载 app-shell chunk，R27 在设置页不生效；R28 以 "settings-tab-" 为锚点把同一 loader（自带防重复守卫）注入设置页组件 chunk |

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

## R16：合并确认式状态消费（2026-12-07 功能差距补做 R5）

沿革：R13 修 SSE 路径的提前消费；轮询比对路径有对称缺陷
（suzu.11 活体证实）。R14「延迟落账」被 GPT R3 否决（时间≠
确认、无代际绑定）；R15「networkRequest 成功响应即确认」被
GPT R4 否决（请求成功≠同步成功：无关 Email/get 可伪确认、
旧响应可确认新状态、代际只绑 pending 没绑响应、确认点在
应用合并之前）。R14/R15 均未部署。本规则按 R4 裁决的验收
口径（T1–T5）重做：确认只认应用层真实合并事实。

架构事实（上游 Bulwark 1.22.1）：邮件数据由独立的本地存储
引擎（public/store-worker.js，SQLite）持有。推送客户端的
StateChange 经应用层 stateChange 处理器转成存储 RPC
noteStateChange(changed)：引擎在 DB 事务内把每个
(account,type) 的 target 记入 sync_state 表，随后单飞串行
同步循环（requestSync 单飞＋again 旗标、runLoop 串行、
runOnce 按 syncer×account 顺序 await）用 changes 步行器把
本地 state 逐页推进到 target——每一页的数据合并与
setSyncState(state=页末状态) 在同一个 DB 事务内提交。
即：sync_state.state === sync_state.target 是该目标已完整
合并落库的充要回执。

三段补丁：
W) store-worker.js 的引擎 setSyncState：当写入后该行
   state===target 时，向主线程发 {type:"suzuMerged", jmap,
   stateType, state} 事件。发射点在「无变化跳过写入」的
   判断之外——对已到达的 target 重复 note 也会再发信号
   （供重发收敛）。信号只由真实合并产生：网络请求成功、
   无关读取、过期响应都不产生信号。
E) 主线程存储客户端（全部打包副本）的两个事件入口（worker
   直达消息＋BroadcastChannel 中继）在转发给应用 onEvent
   之前，把 suzuMerged 信号写入全局登记表
   globalThis.__suzuMerged[key]={state, seq}，seq 为全局单调
   序号（__suzuMergedSeq）。
P) 推送客户端（静态/服务端两 chunk）：checkForStateChanges
   差异循环——发出条件去掉「基线须已定义」（首次见键也
   发出）；未变化键写回同值；变化键只登记待确认项
   _psP[key]={v, g:当前账本对象, q:登记序号}（同值同代际的
   重复登记保留原 q）。check 入口与轮询返回后各做一次对账
   （_psRc）：登记表中有 seq>q、state===v、同代际的信号才
   推进 pollingStates 并销项。再驱动（_psKick）：定时器
   状态按账本对象存入 WeakMap（跨代际不互斥）、退避
   10→20→40→60s 封顶、步进先装配下一拍再触发比对——限流/
   在途/异常/空响应都不会断链；无 pending 即停。
   fetchCurrentStates 删除静默播种写，全仓无静默播种路径。

不变量：未被存储层确认合并的变更永不被消费（时间、无关
请求、旧响应、旧代际信号均不能确认）；断网/429 期间额外
流量只有退避节奏的比对批；会话重置后旧 pending 与旧定时
器不污染新账本；在线路径保持增量；草稿/待发不受影响。

验证（对补丁后出货代码原文的确定性故障注入，双 chunk
一致，覆盖 GPT R5 的 T1–T5）：T1 无关类型信号＋130 秒无
合并信号——pending 不灭、账本不推进、退避共发出 5 次；
T2 pending 升至 S3 后 S2 的过期信号被拒、S3 信号到达才
确认；T3 会话重置后旧序号信号不能确认新代际 pending、
新信号可以；T4 限流＋轮询抛错窗口内再驱动链不断（步进
持续调用比对、窗口末仍有定时器在装），恢复后对账确认；
T5 轮询批持续成功但无合并信号时 pending 恒不销项（与
T1 同窗实证）。活体回归（测试栈）：断网投递恢复自动
呈现、首拉失败自愈、草稿安全，另见批日志。

升级维护：同 R13——升版时先核对「状态消费是否与存储层
合并提交关联」这一不变量，锚点变形即 fail-loud 后再调整
规则。store-worker.js 与存储客户端的事件入口同为锚点面。

### R17 修正（2026-12-07 功能差距补做 R6，GPT R5 裁决三残余）

R5 裁决：R16 架构批准、实现三残余。逐项修正（规则名不变，
语义以本节为准；上文 W/E/P 描述中与本节冲突处以本节为准）：

R1（M-01-R1，P1）发射时机：上文称信号为「合并落库的充要
回执」在 R16 实现下不成立——setSyncState 在调用方的 DB
事务内部同步发射，事务回滚时信号已发出且不可撤回。R17：
发射改为事务后置——事务打开期间（db.tx.depth>0）信号先
缓冲在 db 对象的 __suzuQ 队列；db.transaction 包装在最外
层事务 COMMIT 成功返回后才排空队列，抛错（ROLLBACK）则
整队丢弃；嵌套 transaction 调用（depth>0 返回）不排空；
不在任何事务内时写入已落盘、直接发射。信号自此才是提交
回执。注：JMAP state 是不透明标识符，无大小语义；成立的
是同步步骤的因果顺序，不是状态值「单调递增」。

R2（M-01-R2，P1）序号与归属：R16 的 pending.q 用推送客户
端自有计数器 _psQ、信号 seq 用全局计数器，两套时钟域的
大小比较无先后语义（GPT 两反例成立：旧信号可误确认、
真信号可被拒）。R17：①pending.q 改为登记时刻全局登记表
序号水位（globalThis.__suzuMergedSeq），与信号 seq 同一
时钟域，确认条件 seq>q 的语义＝「该信号在登记之后到达」；
②引擎构造时给 emitter 包一层实例戳：该引擎实例发出的
每个事件都带 __suzuInst（构造时生成的随机 UUID）；E 段
对所有带戳事件维护 __suzuCurInst[账户]=当前实例，登记表
条目增记 inst；pending 登记时捕获其账户当时的当前实例
i 与账户 a；对账要求信号 inst 与 pending.i 一致（登记时
无已知实例则以对账时的当前实例为准）。迟到的旧实例信号
（即使接收序号更新）不能确认新实例名下的 pending；不同
账户的信号走不同登记键、天然不互认。信号语义＝「存储实
例 I 在账户作用域 A 内已提交合并状态 S」这一已提交事实。

R4-cleanup（M-01-R4，P2）残留清理：_psRc 对旧代际
pending 改为直接删除（原为跳过）；_psKick 停止判断只计
当前代际 pending（原计全部键，残留旧键会让当前代际定时
器永转）。

验证（确定性故障注入 v3，对补丁后出货代码原文，双
chunk＋store-worker 三段一致）：生产者侧提取出货文件中的
Lo 事务助手、补丁后 db.transaction 包装与 setSyncState
发射语句原文实跑——回滚零发射、提交后才发射（发射序在
COMMIT 之后）、事务外立即发射、嵌套事务只在最外层提交
时发射一次；消费者侧 T1/T2/T4/T5 复跑通过，T3 按裁决顺
序重做（先登记 G2 pending 并绑定新实例 instB，后到旧实
例 instA 的迟到信号被拒、instB 信号才确认）；水位测试
（登记前信号 seq 已高企不得确认、登记后新信号才确认）；
清理测试（旧代际残留 pending 被对账删除、新代际全部确
认后再驱动彻底停止：300 秒零额外发出、零存活定时器）。

### R18 修正（2026-12-07 功能差距补做 R7，GPT R6 裁决唯一残余）

R6 裁决：R17 的事务确认、统一时钟、清理三项 CLOSED；唯一
残余 M-01-R2-IDENTITY（P1）——R17 的当前实例由任意带戳
业务事件写入，退役实例的迟到事件可夺身份；pending 复用
不查实例变化，合法接管后旧 pending 永不收敛；实例未知
时的兜底校验是自证。R18 只修实例权威与接管迁移，其余
冻结（上文 R2 段中「E 段对所有带戳事件维护当前实例」
与对账兜底分支两处描述以本节为准）：

权威来源：引擎（kt 类，全仓唯一构造点 new kt()，仅由持
有存储所有权锁的 Un.openAccount 构造）在构造尾把实例纪
元写入账户库自身的 meta 表（键 __suzu_epoch，构造一次
递增一次）——纪元随账户库持久、跨 worker 重启单调递
增、退役实例无法铸造。引擎 emitter 包装在实例的首个业
务事件之前，先发一条专用生命周期事件
{type:"suzuStoreInstance", account, __suzuInst,
__suzuEpoch}（懒读 this.__suzuEpoch，保证携带构造尾赋
值）。E 段就此只认生命周期事件建立/更新当前实例
__suzuCurInst[账户]={i, e}，接受规则：纪元更大、或同纪
元同实例（重复播报）；业务事件（synced/suzuMerged 等）
不再改动当前实例。pending 的确认条件收紧为必须已绑定
实例且信号 inst 与之相等——删除 R17 的未知实例兜底
分支，信号不能再自建身份自证。

接管迁移：_psRc 对账时，若 pending 绑定的实例与当前实
例不一致（含未绑定），即按当前实例重新绑定并把 q 重置
为当时水位——已到达的接管实例信号（在迁移之前）不算
数，随后由再驱动重发 note、接管实例对已到达 target 的
重注再发射（W1 发射点在无变化判断之外）完成确认；旧实
例信号此后一律被拒。合法接管下 pending 必然收敛、确
认后重试停止。

作用域：登记表位于单个页面（单一部署源 login.nopei.com）
的 globalThis 内，只由该页面的存储客户端喂入；该客户端
经所有权锁连接唯一 JMAP 服务器、按服务器分配的
accountId 分键，引擎按账户构造、纪元存于该账户自己的
库内。不同服务器/认证主体的页面是不同源、不同
globalThis，结构上不可达同一登记表（源码调用链见 R7
送审件）。

验证（故障注入 v4，出货代码原文，双 chunk＋store-worker
一致）：T7-1 B 接管后 A 的迟到业务事件（含目标状态的合
并信号）先于新 pending 到达——当前实例仍为 B、新
pending 绑定 B、A 信号不确认、B 信号确认；T7-2 pending
绑 B 后 C 合法接管并合并——首次对账迁移到 C（迁移前到
达的 C 信号不确认）、重注再发射后确认、200 秒零额外发
出零存活定时器；T7-3 登记时实例未知、退役实例信号先
到——不建立当前实例、不确认，生命周期播报＋其自身信
号后才绑定确认（跨账户信号不触本 pending）；生产者侧
新增：meta 读写函数 D/I 与纪元赋值原文实跑，同一账户
库三次构造纪元 1/2/3 严格递增；emitter 包装原文实跑，
首个业务事件前必有同 inst 同纪元的生命周期播报且只播
一次。T1/T2/T4/T5、水位、清理复跑通过。

### R19 收尾（2026-12-08 功能差距补做 R8，GPT R7 裁决三边界）

R7 裁决：纪元架构批准、T7-1/2/3 锁定；剩身份生命周期
三边界。逐项关闭（确认模型本身未动）：

a) 播报可达性（M-01-R2-a，P1）：一次性播报会被晚接入的
标签页永久错过。改：emitter 包装把播报函数挂为引擎的
__suzuAnnounce；Un.openAccount 命中既有引擎分支时（新标
签页的客户端开户必经所有者的此路径——worker 宿主
case"open" 直达）调用之，由所有者向新接入方补发播报；
__an 改为播报调用成功后才置位（抛错下轮重试）。

b) 纪元失败恢复（M-01-R2-b，P2）：W4 构造尾分配失败
（纪元 0）不再静默终身——emitter 包装在事件路径上检
出纪元未分配时重试分配（同一 D/I 递增逻辑），成功后
先播报再放行业务事件；失败期间不播报、不_stamp 有效
身份（事件纪元戳为 0、不被 E 段接受），DB 恢复后自
动建立身份，无永久重试态。

c) 账户拆除清理（M-01-R2-c）：Un.closeAccount 在关闭引
擎前经其 emitter 发 suzuStoreRetire 生命周期事件；
E 段仅当退役实例与当前记录一致时，删除该账户的当前
实例条目及其全部分类合并信号。于是：退出/移除账户的
拆除必清身份；账户库被删重建后，新引擎的纪元 1 播报
落入空位被接受，不与旧登记冲突；他标签页记录的是同
一所有者实例时同步清除、记录的是自身实例时不匹配而
忽略。另有源码事实佐证：整应用退出（logoutAll 路径）
以 window.location.replace 整页导航收尾，文档与登记
表一并销毁。

连带修复（故障注入 v5 抓获）：_psRc 原在合并登记表尚
不存在时整体早退，连带跳过迁移与旧代际清理——改为登
记表缺省空对象，迁移/清理恒执行、只有确认步依赖信号
存在。

验证（故障注入 v5，出货代码原文，双 chunk＋store-worker
一致）：T8-1 晚接入页（登记表全空）开户补发播报后绑
定并确认；T8-2 桩 DB 先故障后恢复——故障期零播报零身
份、恢复后首个事件先分配纪元并播报、__suzuAnnounce 可
重复补发、__suzuRetire 正常发出；T8-3 非当前实例的退
役事件被忽略、当前实例退役清空该账户身份与信号、重
建后纪元 1 播报被接受并完成确认；T7-1/2/3、T1/T2/
T4/T5、水位、清理、事务四项复跑通过。双标签页活体
（同浏览器档案两标签，后开标签页在所有者已播报后接
入）：后开页登记表自动建立当前实例、新信在原会话自
动呈现，见批日志。

### R20 活体纠正（2026-12-08 功能差距补做 R8，活体验证抓获两处模型错误）

R19 的双标签页活体在 suzu.17 上实测时发现：此前各轮活
体（场景 A/B、双标签）跑的都是**存储未启用**的档案——
Bulwark 的本地存储按账户在「设置→离线→在此设备上保
留邮件」开启，未开启时应用走直连 JMAP 路径，存储引擎
根本不构造，确认链无从谈起（场景通过靠的是 R13＋再驱
动本身，对直连路径成立、结论不变，但不构成存储路径的
活体证据）。在测试档案开启离线后，存储 worker 加载、
播报与合并信号真实流动，抓获两处 FI 模型与实机不符：

1) **标识域不一致**：播报的 account 是存储账户键
（user@server），而推送客户端登记 pending 时按其
this.accountId 查当前实例——那是 JMAP 账户 id（session
primaryAccounts["urn:ietf:params:jmap:mail"]），合并信
号本身也按 JMAP id 前缀登记。两域不同名 ⇒ 活体下
pending 的实例查找恒落空、永不确认（FI 里两侧用了同
一字符串故未抓获）。修：W3 播报与退役事件增带 jmap
字段（引擎 session 的主邮件账户 id，惰性求值）；E 段
接受播报后在**两个键**下登记同一实例记录，退役时两
键与 JMAP 前缀的合并信号一并清除。接受判定仍只由播
报（纪元单调）决定，业务事件不建立身份，不变。

2) **W5 挂点不达晚接入页**：非所有者标签页的存储客户
端从不调用 openAccount（ensureOpen 仅在 ownsStore 时
openHere；接入方经 BroadcastChannel RPC 与所有者通
信）。故 R19(a) 的「开户补发」对晚接入页无效（实测：
所有者播报后新开的第二、第三标签页合并信号照常到达、
当前实例恒空）。修：W7/W8——worker 宿主在 Qg 建好
Un 后登记 globalThis.__suzuJoin：BroadcastChannel 的
rpc 分支在处理每条 RPC 前调用之；某 clientId 首次出
现（且非所有者本人）时，对全部已开引擎各补发一次播
报。接入方首次使用存储（渲染列表即触发 RPC）时身份
即达；播报接受侧幂等，重复补发无害。W5 保留（所有者
自身重开账户时仍有效）。

验证：故障注入 v6（场景数据改用真实双域命名：存储键
gapfix@p0.local@stalwart、JMAP id cz，并从出货代码提
取 __suzuJoin 原文驱动）；活体（离线开启的档案）：所
有者页两键同值登记、晚接入页在首次 RPC 后取得当前实
例、新信合并信号 inst 与当前实例一致、确认后所有者页
推送客户端再驱动停止（150 秒无状态轮询请求），见批
日志锚点 22。

### R21 收尾（2026-12-08 功能差距补做 R9，GPT R8 裁决两项）

R8 裁决：R20 双域映射与晚接入补发批准、存储模式活体接
受；剩 (1) M-01-R2-c 作用域证明差一个确定性反例——退役
实例的迟到播报可复活已清空的身份槽位，并挤掉重建实例
（纪元 1）的接管；(2) 新开 M-05（P1）：默认直连模式（存
储关闭）没有合并回执，pending 永生＋再驱动永转不可接受，
须有界再驱动、达上限停主动定时器、保留 pending 不伪造
确认、模式判定必须走产品自身的 SK.enabled＋supported()
实际判定路径。

(1) 墓碑：E 段退役分支在删除身份的同时把退役实例写入
globalThis.__suzuDead（双域同写）；播报接受前先查墓碑，
实例命中墓碑直接拒绝（同纪元、更高纪元均然）——所有者
客户端的播报有两条到达路径（worker 直达＋广播中继），
相对顺序无保证，迟到副本必被墓碑挡下。墓碑只被下一任
退役者替换：已关闭的引擎永不合法重播，活实例不受影
响；重建实例（新 UUID、纪元 1）在槽位已清空时按通常规
则被接受。GPT 必补测试（A 退役→A 迟到播报→B 纪元 1 重
建→B 确认）在故障注入 v7 中全程实证。

(2) 模式探针＋有界列车：新规则 R21-M 在打包的门控模块
（四份客户端副本＋一份服务端副本，模块内同时持有门函数
与 useAuthStore）内安装 globalThis.__suzuModeFor(jmapId)：
经已连接客户端把 JMAP id 映射回客户端账户 id（兜底走活
动客户端），再调用门函数本体判定 "store"/"direct"，无
法判定返回 "unknown"。_psKick 在直连模式下按
(account|value) 记尝试数：退避列车每值至多 6 次装配，
达上限停主动定时器；pending 保留、账本不推进（不伪造
确认）；新值到达（新变更）以新键重新装配；模式在每次
装配/步进时现查，切换即时纠偏、不留错列车。未知/存储
模式行为与 R20 完全一致（无界、靠合并信号确认停止）。

验证：故障注入 v7（出货代码原文，双 chunk）：墓碑四步、
直连有界（列车自停、pending 保留、账本不伪造）、未知模
式存储语义不变、模式中途切换跟随现行模式、探针本体自
出货 chunk 提取实跑（store/direct/unknown 三态）；R20 全
套回归不回退。活体证据的定性在 R22 节——R21 的直连活
体（suzu.19）暴露出义务登记的覆盖缺口，R22 补齐后一并
复验。

### R22 直连义务闭环（2026-12-08 功能差距补做 R9，活体抓获）

suzu.19 直连活体（全新档案、存储关闭）：正常收信、正
常模式判定均过；但在「SSE 保持连接、全部 JMAP POST 失败
240–300 秒（网络失败与 HTTP 503 两变体）」的窗口后，释
放故障，会话在无新邮件、无刷新时**不收敛**（≥15 分钟
未呈现窗口内到达的邮件；下一封无关新信到达时才连带显
现）。源码定性：单账户会话在 SSE 连通时上游不跑任何周
期性 checkForStateChanges（轮询兜底只在 SSE 连不上时启
动，慢轮询只覆盖第二账户）；而 processSSEEvent 只按
reportedStates 门控发出回调、不登记义务——应用层取数失
败超过其自身重试后，变更对该会话永久丢失。这正是功能
② 原始投诉在直连模式下的剩余形态，也是 GPT R8 M-05
验收③（浏览器始终在线、服务端 503 恢复后靠现有周期机
制重新驱动）点名的场景。

补齐（三处，均只作用于直连模式，存储确认模型未动）：
S) processSSEEvent 发出回调后追加 _psReg：对门判定为
   direct 的账户，把每个已发出的变更按与轮询路径相同
   的语义登记为 pending 并启动再驱动（同值同代际保留
   原登记）。存储模式不登记（其义务由 noteStateChange
   →引擎 target 承载）。
A') 轮询差异循环的直连销账：若某键已有同值同代际
   pending 且本次轮询取数成功（差异循环能跑到即取数
   成功），本次重发即上游「发出即交付」语义在直连模
   式的恢复——推进账本并删除 pending。首次见到只登
   记不销账；取数失败时差异循环根本不执行，义务不
   受影响。存储模式仍只认合并信号。
W) 看门狗：直连列车耗尽后不停死——改以 60 秒（上游
   POLLING_INTERVAL 同级节奏）自装配看门狗继续调用
   checkForStateChanges，每次由 A' 判定是否销账；无
   pending 即自停。于是 503 恢复后 ≤60 秒内必有一次成
   功重检完成收敛；正常收信时义务在 +10 秒的首个列车
   步进即销账、列车随之停止（GPT 验收①）。

验证：故障注入 v8（出货代码原文，双 chunk）：步 13
（直连健康：一次再驱动即销账停止）、步 17（SSE 登记：
直连登记＋启动列车、重复事件不重置、存储模式零登
记）、步 18（直连全失败 400 秒：列车有界、其后看门狗
60 秒节奏、义务保留、账本不前进；恢复后下一看门狗重
检销账全停）、步 15 改写（中途切存储：成功重检不销
账、只认合并信号）、墓碑/T1–T5/T7/T8/生产者侧全套复
跑通过。活体（suzu.20，测试栈）：直连 503×240 秒窗口
后释放，+15 秒原会话自动呈现（无新信、无刷新）；断网
场景 A 与首拉失败场景 B 复跑通过；草稿在重同步全程不
丢；存储模式复验（探针随开关翻转 store、双域登记同对
象、合并信号 inst 一致、新信 +5 秒）。候选镜像
suzumail/bulwark:1.22.1-suzu.20。

### R23 完成确认与墓碑集合（2026-12-08 功能差距补做 R10，GPT R9 裁决）

GPT R9 裁决：R22 的 A'（轮询取数成功即销账）REJECTED
——它位于差异循环内、应用层回调执行之前，「先删义务、
再通知应用刷新」与 R14/R15 被否决的核心语义同类：状态
轮询恢复成功、应用层刷新腿（Email/changes、query、get）
仍持续失败时，义务已销、此后无触发无看门狗，原会话永
久缺失邮件（240 秒 503 活体是全部 POST 同时失败同时恢
复，不能排除该分离故障）。同时墓碑判 PARTIAL：单条记
录被下一任退役覆盖后，更早的退役实例迟到播报可复活。

R23 两处修正（存储确认模型、快速退避、看门狗全部冻
结）：

(1) 墓碑集合化：__suzuDead[作用域] 改为「已退役实例
    id → 纪元」的集合；退役事件无条件先把本实例记入
    集合（只有清除当前身份才要求当前实例匹配）；播报
    接受判定改集合成员判定（in）。A 退役→B 重建→B 退
    役→A 迟到播报仍被拒；C 纪元 1 正常接管（T10-1）。

(2) 直连销账改为真实完成确认：撤销 A'；新子补丁 H 在
    邮件存储的 handleStateChange（应用层 StateChange 刷
    新任务，与推送客户端同在 8612/1644 两 chunk）的
    finally 头部植入完成记录器——仅当处理器本轮无错误
    完成时执行：Email 读回存储自身的 emailListSync 游
    标（applyEmailDelta 的步行器到达目标、或
    refreshCurrentMailbox 全量查询后才写入，是应用层自
    己的到达点）、Mailbox 读回 mailboxSyncStates[账户]
    （applyMailboxDelta 仅在步行全过后提交），写入
    globalThis.__suzuDirectDone{state, seq}（seq 与登记
    表同一时钟域），并立即对账；其余类型由处理器以
    await 的全量重取刷新，按事件目标为客户端自身账户
    记录。_psRc 对直连 pending 的销账条件＝完成记录存
    在、state 与目标精确相等、seq 晚于登记水位。状态查
    询成功、回调已发出均不能单独销账；刷新失败保留
    pending，由既有列车/看门狗继续再驱动（T10-2/
    T10-3/T10-4/T10-5）。

验证：故障注入 v9（出货代码原文，双 chunk 全过）：步
12b T10-1 连续退役、步 13（轮询成功不销账→记录完成才
销账并停列车）、步 18 分离故障版（取数全败 400 秒义
务保留→轮询恢复但无完成记录仍不销账→记录到达游标后
销账全停）、步 19 T10-5（旧目标完成记录不销新目标）。
活体（suzu.21，测试栈）：判别式拦截——仅失败应用刷新
腿（Email/changes/query/get 真实 ids）、状态轮询放行：
窗口 110 秒内新信不呈现（轮询成功 4 次、刷新腿失败
32 次），释放后 +20 秒原会话自动呈现（≤90 秒），其
后 70 秒状态轮询 0 次（再驱动已停）；503 整体故障与
存储模式回归复跑、草稿不丢。候选镜像
suzumail/bulwark:1.22.1-suzu.21。

### R24 代际绑定、模式隔离与可确认类型集（2026-12-08 功能差距补做 R11，GPT R10 裁决）

GPT R10 裁决：M-01 全关闭、T10-1～T10-5 全 PASS、R23
架构 APPROVED；剩 H 记录器两残余——M-05-R1（P1，完成
记录未绑定任务代际、模式隔离不严）与 M-05-R2（P2，
其他类型的确认依据弱于 Email/Mailbox）。R24 三处定点
修正，其余全部冻结：

(1) 代际绑定：完成记录增带 ld＝记录时该客户端的账本
    对象（pollingStates）；_psRc 直连销账要求
    dd.ld === this.pollingStates。上一代客户端的迟到刷
    新任务即使完成同一状态值，也不能确认当前代际的
    pending（FI 步 20：旧代际记录被拒、本代际记录销
    账）。
(2) 严格模式隔离：_psRc 按 pending 账户的**当前**模式
    选分支——直连只认直连完成记录（不再回落存储回
    执，已退役存储实例的迟到合并信号在直连模式下永
    不销账）；存储只认合并回执（原行为）。FI 步 21：
    直连下有效合并信号不销账、切存储后同一信号销账。
(3) 可确认类型集：handleStateChange 全文源码核查——
    只有 Email（emailListSync 游标）、Mailbox
    （mailboxSyncStates 游标）与 EmailSubmission
    （处理器以 await 调用 refreshScheduledMetadata／
    fetchScheduledEmails，失败置处理器错误变量）有真
    实完成依据；Calendar/CalendarEvent（fetchCalendars
    /fetchEvents 不被 await）、SieveScript
    （fetchFilters 不被 await、自带 .catch）、
    ShareNotification/CalendarEventNotification
    （fetch 不被 await）、Thread 均无完成回执。记录
    器不再为这些类型写完成记录；直连模式的两条登记
    路径（_psReg 与轮询差异循环）同步跳过这些类型
    （差异循环按上游原语义推进账本、不登记）——它们
    保持上游行为（处理器照常在每个事件上刷新），不
    制造不可确认的义务、也不伪造确认。FI 步 22/22b：
    SSE 与轮询两路径均跳过、Email 照常登记、
    EmailSubmission 照常记录。

验证：故障注入 v10（出货代码原文，双 chunk 全过，
含步 20/21/22/22b 与 R20–R23 全套复跑）；活体
（suzu.22，测试栈）：判别式 T10-2/T10-3 复跑、存储
模式回归。候选镜像 suzumail/bulwark:1.22.1-suzu.22。

### R25 入口快照与 EmailSubmission 收口（2026-12-08 功能差距补做 R12，GPT R11 裁决）

GPT R11 裁决：客户端对象隔离、不回落存储、未等待类
型收口均 CLOSED；剩三项——代际绑定仍是「完成时读
账本」（同客户端在途换账本可误标新代际）、在途模式
归属未捕获、EmailSubmission 依据待源码证明。R25：

(1) 入口快照：H 子补丁在 handleStateChange 的 try 首
    句（任何 await 之前）植入快照常量：账本对象
    __suzuSnapLd 与入口时刻探针模式 __suzuSnapMd。记
    录器的记录改带 {ld: 快照账本, md: 快照模式}；
    _psRc 直连销账增要求 md==="direct"。任务在 G1 账
    本下启动、途中账本换为 G2，其完成记录仍标 G1，
    不能确认 G2 的同值 pending（T12-1）；任务在存储
    模式下启动、切直连后完成，其记录 md="store"，不
    能确认直连 pending（T12-2）。
(2) EmailSubmission 排除：两函数全文源码核查——
    refreshScheduledMetadata 与 fetchScheduledEmails
    均以 try/catch 包裹并在 catch 内吞错（前者仅记
    console.error，后者另置存储 error 字段），从不
    向处理器抛错；处理器错误变量恒为 null 不能证明
    其刷新成功。按 GPT R11 明示的备选处置，EmailSub-
    mission 移出可确认集（现为 {Email, Mailbox}），
    恢复上游行为。

验证：故障注入 v11（出货代码原文，双 chunk 全过，
含 T12-1/T12-2 与全套复跑）；活体（suzu.23，测试
栈）判别式 T10-2/T10-3 复跑。候选镜像
suzumail/bulwark:1.22.1-suzu.23。

### R26 快照作用域修正（2026-12-08 功能差距补做 R13，GPT R12 裁决）

GPT R12 抓获 R25 的实现错误：快照 const 声明在 try
块内、记录器在 finally 块内——const 块级作用域使
finally 访问不到，ReferenceError 被记录器自带 catch
静默吞掉，suzu.23 的完成记录实际从未生成（邮件呈现
靠处理器自身刷新、不能证明销账链；FI v11 提取记录
器单测也证明不了词法作用域）。R26 只移动声明位置：
快照声明移到 try 之前（与错误变量同级、函数作用
域），其余一字不改。

验证升级（按 GPT 要求）：故障注入 v12 新增步 25——
把**完整** handleStateChange 函数原文（入口快照＋
try＋await 腿＋finally 记录器）在桩模块作用域下整
体执行：25a 真实函数写出带入口账本/模式的完成记录
并经真实 _psRc 销账；25b 在任务 await 处悬停时换账
本（T12-1 完整函数形态，旧任务保持入口代际）；25c
存储模式启动的任务跨模式完成不销直连义务、直连启
动者销账（T12-2 完整函数形态）；25d 双 chunk 文本
断言快照声明位于 try 之前。活体（suzu.24）：诊断
脚本读回页面内 __suzuDirectDone 实际记录（含 ld/md
字段）与收敛全程。候选镜像
suzumail/bulwark:1.22.1-suzu.24。

## R27：一键配置入口（2026-12-07 ONECLICK-01）

主人 2026-12-07 亲批的新功能：让用户在 Webmail 里一键把邮箱
装到当前设备。两条腿：

- **服务器自动发现**（与覆盖层无关，在 Stalwart 配置＋DNS 层）：
  原生 Autoconfig/Autodiscover/PACC＋SRV，Outlook/安卓/Thunderbird
  输邮箱即自动带出设置。配置修正（删 services/pop3、smtp
  cleartext=true）见 deploy/config/settings-manifest.json。
- **Webmail 入口**（本规则）：suzu-oneclick.js 在设置导航追加
  「一键配置／デバイス設定／Device setup」一项（语言跟随界面），
  点击开 modal：
  - 苹果区：下载当前账户专属的已签名 .mobileconfig（同源
    /config/mobileconfig?email=…，由 deploy/oneclick-configsvc
    生成＋CMS 签名；**描述文件不含密码**，安装时输一次）；
  - Windows Outlook／Android 区：依赖自动发现的三步引导；
  - 手动参数兜底块（IMAP 993 SSL／SMTP 587 STARTTLS 或 465 SSL）。
  账户枚举与 suzu-recovery-banner.js 同口径（account-registry）；
  枚举不到时 modal 退化为邮箱输入框。脚本全防御式：锚点缺失
  静默不注入，不伤上游 UI。

升级维护：同 R12——升版时先核对 app-shell 锚点（"Skip to
message list"）与设置导航 DOM 形态，R27 会 fail-loud。
设置导航实测形态（1.22.1 活体 DOM）：子导航是
button[data-testid="settings-tab-*"] 按钮列而非 <a> 链接，
注入锚点取 settings-tab-account 并克隆其 class。
候选镜像 suzumail/bulwark:1.22.1-suzu.27（suzu.25 为锚点修正前
的测试栈候选、suzu.26 为设置页 loader 补注入（R28）前的测试栈
候选，均未部署生产，已被 suzu.27 取代）。

## R27/R28 R2 返工附记（2026-12-08，GPT 终审 R1 的 M-04/M-05/M-08）

- **冷加载根因（实测，非推测）**：R28 loader 在冷加载下工作
  正常——直达 /zh/settings 时 settings chunk（480）被请求、
  loader 执行、/suzu-oneclick.js 被请求并注入。预演时「30 秒
  未见入口」的实况是**测试前置条件问题**：新档案无会话，
  /zh/settings 被应用重定向到登录页，设置页根本没有渲染；
  登录后 Bulwark 落点为收件箱（不回跳原目标 URL，属上游
  路由行为）。已登录同会话直达（2.5s）、硬刷新（2.3s）、
  浏览器优雅重启后直达（2.0s）均恰好一个入口。
- **M-05**：R27 与 R28 改为同一 loader 本体（既有标签守卫＋
  加载失败时自删标签以便后续重试）；修复前实测登录→收件箱
  同文档内出现 2 个脚本标签、脚本被取 2 次（仅靠 JS 侧
  boot-once 守卫防住重复初始化）。--check 的 marker 校验改为
  与锚点同 chunk 绑定。
- **M-08**：三语文案已改口径——自动发现一律表述为「支持自动
  发现的客户端会尝试自动填写，未成功请用手动参数」，苹果
  「输一次密码」改为「通常只需输入一次」类预期口径。
- 候选镜像 suzumail/bulwark:1.22.1-suzu.29（suzu.28 为 R1 送审
  候选，未部署生产）。
