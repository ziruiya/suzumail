# SuzuMail Admin — WebAdmin 自有构建（BRAND-03）

SuzuMail 的管理台（WebAdmin）品牌化包：以 AGPL 源码自有构建替换服务器
Application 默认包（上游 Stalwart WebUI），正式路线＝源码构建，非编译包
定点补丁。管理入口前缀保持 `/admin` 与 `/account`。

## 身份登记

| 项 | 值 |
|---|---|
| 上游仓库 | https://github.com/stalwartlabs/webui |
| 锁定版本 | tag `v2` ＝ package version **2.1.2**，commit `51f47f0f81484d49942a82525b5ba99bb7cce867` |
| 上游 bundle | webui.zip，sha256 `67747ac37788cde992db0ba8ee1b33ce3e56d956524ab124d37638d52566be70`，1,016,681 B，78 文件 |
| bundle manifest | `{"id":"webui","version":"2.1.2","minServerVersion":"1.0.0"}`（服务器 verify_manifest 要求 id=webui、major=2） |
| 兼容服务器 | Stalwart **1.2.0**（minServerVersion 1.0.0 ≤ 1.2.0；major 校验通过） |
| Application 种子 | description `Stalwart Web Interface`，resource_url `https://github.com/stalwartlabs/webui/releases/download/v2/webui.zip`，url_prefix `{/admin, /account}`（defaults.rs:58-76） |
| 自有 ZIP | webui.zip，sha256 `332cd12c56cfbf59d3c64dfdedfe69d1158732269ac3a81a4644da057b3e88a8`，1,060,080 B，56 文件（构建于 UMIDORI，node v24.11.1 / npm 11.6.2；2026-12-03 品牌返工批 M-01 重建：schema 字典扩至 6,854 条全覆盖＋动态错误本地化，见 i18n/COVERAGE.md 返工附录） |
| 补丁 | `patches/brand03.patch`（53 文件：+1,406 / −3,044，含 SEL 删除） |

生产同版确证（探针 0a）：Sakura 生产机（133.125.53.50，本机裸进程
stalwart --config /etc/stalwart/config.json，回环 127.0.0.1:8080）
`/admin/` 返回的 `assets/index-DPsPXyYQ.js` 与 `assets/index-w3MSj_nv.css`
的 sha256 与锁定 zip 内同名条目逐字节一致
（c85db63c… / 98a1e13d…），即生产实际在跑的 bundle 就是该 v2 zip。

## 探针结论（第 0 步）

- **index.html**：title 为 `Portal`（非上游品牌字样，但需统一为 SuzuMail Admin）；
  `<base href="/">` 由服务器按前缀重写；oauth-client-id/scopes meta 由
  服务器按 Application 对象注入，本包不碰。
- **oauth-client.json**（服务器 AppClientTemplate 解析，字段分类）：
  - 显示名（可改）：`client_name` → 改为 `SuzuMail Admin`。
  - 外链（移除）：`client_uri`（https://stalw.art）→ 删除字段（可选字段）。
  - 标识/协议（绝不改）：`redirect_uris=["oauth/callback"]`、
    `post_logout_redirect_uris=["login"]`、`logo_uri="logo.svg"`（相对路径，
    服务器校验文件须在包内存在——本包保留同名文件）。
  - 文件不得含 client_id/client_secret/jwks（上游原文件即不含）。
- **logo.svg**：上游红色标记（#db2d54）；favicon.ico 上游图标。均替换为
  Suzu 铃铛（橙 #F39800）。
- **版本字符串位置**：`package.json` version（→ `__APP_VERSION__` 注入
  TopBar 的 version.label）、`stalwart-app.json`（构建时由 vite 插件按
  package.json 生成）、i18n `version.label`、`useDocumentTitle` 的 APP_NAME。
  本包不改版本号本身（保持 2.1.2 与 manifest major 校验兼容），只改显示名。
- **i18n 机制**：i18next + react-i18next，资源只有 `src/i18n/en.json`
  一份（679 键）；语言由服务器账号 `locale` 在登录后经 `setLocale()`
  驱动，登录前取 navigator.language；**无语言切换 UI**、**无 schema
  标签映射层**（schema 文案由服务器 /api/schema 英文直下、原样渲染）。
  本批改造见下。

## 补丁清单（patches/brand03.patch）

品牌：
1. `index.html`：title → `SuzuMail Admin`。
2. `public/oauth-client.json`：client_name → `SuzuMail Admin`；删除 client_uri。
3. `public/logo.svg`、`public/favicon.ico`：Suzu 铃铛（素材
   ~/workspace/your_files/logo/v2/ 的 favicon.ico；logo.svg 按品牌规范
   矢量重绘：扁平圆铃铛＋顶部两道弧线＋圆铃口，#F39800）。
4. `src/components/common/Logo.tsx`：DefaultLogo 的上游字标 SVG →
   铃铛标记 + “SuzuMail”字标（Mail 为品牌橙）。
5. `src/hooks/useDocumentTitle.ts`：APP_NAME → `SuzuMail Admin`。
6. `src/i18n/en.json` + bootstrap 组件 fallback：Welcome to SuzuMail /
   SuzuMail has been configured… / restart SuzuMail… / version.label →
   `SuzuMail Admin v{{version}}` / logo alt → SuzuMail Logo。
7. `src/components/forms/widgets/OtpAuthField.tsx`：TOTP issuer
   `Stalwart` → `SuzuMail`（仅影响新建 TOTP 的发行方显示名）；删除
   otpauth URL 中的 stalw.art 外部图片参数。
8. `src/components/common/EnterpriseUpsell.tsx`：删除两个上游外链
   （stalw.art 对比页、license.stalw.art 试用页）；对话框与文案保留，
   仅剩关闭按钮。说明：该组件是上游企业版推销弹窗，无自有支持入口
   可指，故按契约「或移除外链」处理。

中文化：
9. `src/i18n/zh.json`（新增）：en.json 679/679 键全译（见 i18n/COVERAGE.md）。
10. `src/i18n/index.ts`：注册 zh 资源；默认语言改为 zh；新增
    `chooseLanguage()`（用户菜单选择，localStorage 持久化）；
    `setLocale()` 改为本地选择优先、账号 locale 仅在无本地选择且属
    {zh,en} 时生效；同步 document lang/dir。
11. `src/components/layout/TopBar.tsx`：用户菜单新增语言单选组
    （简体中文 / English）。
12. `src/i18n/schemaZh.ts` + `src/i18n/schema-zh.json`（新增）+
    `src/stores/schemaStore.ts`：新增 schema 显示文案映射层（机制与
    覆盖率见 i18n/COVERAGE.md）。2026-12-03 返工批（M-01）扩充：
    字典 6,854 条，扩展盘点 7,433 个不同显示串未覆盖 0；walk 键集扩至
    forms subtitle/placeholder/valueLabel、fields description、enums
    label/explanation、schemas variants label；另在
    `src/lib/jmapErrors.ts` 新增服务器动态错误本地化（已知映射给中文、
    未知保留原文＋「（服务器原文提示）」后缀）。提交值（枚举 name、
    配置键、字段 name）永不翻译——实证：UI 选中文标签保存后服务器存储
    值为枚举代码 ja-JP。

SEL 排除（契约 E 步②）：
13. 删除 SEL-only 文件 32 个：`src/features/dashboard/`（18）、
    `src/features/tracing/`（13）、`src/extensions/pages.sel.ts`（1）；
    摘除 SEL 片段 4 处：`src/types/schema.ts`（Dashboard 类型导入/
    dashboards 字段改可选 unknown[]/再导出）、`src/extensions/pages.ts`
    （SEL_PAGES 改为空的本地常量）、`src/pages/AdminPanel.tsx`
    （Dashboard 标题查询）、`src/components/layout/navTree.ts`
    （Dashboard 路径匹配）。影响：企业版专属的指标仪表板与实时跟踪
    页（均由 enterprise 权限 liveMetrics/liveTracing 网关控制，社区版
    服务器 1.2.0 不提供数据）不再随包分发；社区版全部管理功能不受
    影响。LICENSES/ 中 LicenseRef-SEL.txt 原样保留（许可证文本本身
    不是代码分发）；全仓文件头为 AGPL-3.0-only OR LicenseRef-SEL
    双许可，本构建取 AGPL 分支，版权头不改动。

不改清单（硬纪律）：底层配置键、schema 字段名、权限名、API 标识、
localStorage 键（stalwart-ui/stalwart-auth 等程序标识）、JMAP capability
URN、OAuth redirect/scopes、Application ID 与 url_prefix、AGPL 版权头。

## 构建与安装

- `build.sh`：在构建机（UMIDORI）克隆锁定 commit → `git apply` 补丁 →
  与 branding/、i18n/ 正本逐字节比对 → `npm ci` → `npm run build` →
  打包 `webui.zip` 并做包内断言（manifest、title、oauth 字段）→ 输出
  sha256。工具链钉版：node v24.11.1、npm 11.6.2（不符即中止）。
- `install.sh`：经注册表 API（x:Application/set，恢复管理员 Basic
  认证）把 Application 的 resourceUrl 改为自有 zip 的 `file://` 地址、
  description 改为 `SuzuMail Admin`，并读回验证。**禁自动更新口径**：
  服务器仅在 unpack(update) 时才重新抓取 resourceUrl；resourceUrl 一旦
  指向本地固定文件，后续刷新只会重复解包同一自有包，永不回拉上游
  未品牌化包（autoUpdateInterval 保持默认，刷新源即本地文件本身）。
  注意：install 前须把 zip 放到服务器进程/容器可读路径（测试栈为
  容器挂载 `/etc/stalwart/` 下）。

## 测试栈验证（p0，UMIDORI /root/suzumail-p0）

验证环境：UMIDORI /root/suzumail-p0（Stalwart 1.2.0 容器，127.0.0.1:19080），
2026-12-02。改动前已备份 p0 配置（stalwart/etc/config.json.bak-brand03-*）；
Application 原值（上游 URL）已记录，可回滚。

1. 安装：zip 放入容器挂载 /etc/stalwart/webui-suzu-b3f5.zip（宿主机
   /root/suzumail-p0/stalwart/etc/），install.sh 经 x:Application/set 改
   resourceUrl=file:///etc/stalwart/webui-suzu-b3f5.zip、
   description=SuzuMail Admin，读回一致；urlPrefix {/admin,/account} 未变。
2. 重启测试栈 Stalwart 后 /admin/ 返回：title `SuzuMail Admin`、新资产
   index-Bj8BB5MW.js；/admin/logo.svg 为 Suzu 铃铛 SVG（#F39800）；
   /admin/favicon.ico 的 sha256 与 branding/favicon.ico 一致
   （6de38e91…）；/account/ 返回 200 且为同一 SPA。
3. 无头 Chrome（CDP）实渲染 /admin/login：标题 `登录 · SuzuMail Admin`、
   页面文本“SuzuMail / 登录 / 输入您的账户名以继续 / 继续”、
   document lang=zh-CN —— 默认中文与 Logo 字标确证。
4. 语言切换：写入与用户菜单 chooseLanguage 相同的 localStorage 键
   （suzumail-admin-locale=en）后刷新，页面变为 `Sign in · SuzuMail Admin`、
   英文文案、lang=en —— 切英正常且持久化路径有效（菜单本身在登录后
   TopBar，本次以同键机制验证，未做登录后菜单点击，见缺口）。
5. 包内扫描：全部 JS 中 `stalw.art`、`Stalwart WebUI`、
   `Stalwart Web Interface`、`Welcome to Stalwart` 计数均为 0；
   oauth-client.json 读回 client_name=SuzuMail Admin、redirect_uris 与
   post_logout_redirect_uris 与上游一致（注：/admin/oauth-client.json
   直取为 404 属服务器设计——该文件由服务器作为客户端文档模板在内部
   使用，登录流程已实际据此构造 client_id 并到达服务器 /login）。
6. 登录后验证缺口（如实记录）：p0 测试栈的 OIDC 配置禁用了客户端
   元数据文档（CIMD），OAuth 授权在服务器 /login 报
   “Client metadata documents are disabled”，无法完成登录后界面与
   schema 中文映射的实机点验。A/B 对照确证与本包无关：把 Application
   临时改回上游 zip 并重启后，上游包在同栈同流程报同一错误；对照后
   已恢复自有包并复验 title/资产。生产 Sakura 的 OIDC 实际配置不在
   本包只读探针范围内（其 /admin 同版 bundle 已确证），登录后验收
   需在 BRAND-DEPLOY 阶段于生产或已启用 CIMD 的环境补做。
7. 构建机纪律：构建经 flock /tmp/suzumail-build.lock 串行（排在
   BRAND-01/02 之后）、nice -n 10；构建前后 suzutrader-prod 均
   healthy；Sakura 生产机全程只读，未做任何写入/重启。

## 已知偏差与缺口

- schema 中文化为部分覆盖（见 i18n/COVERAGE.md 缺口 1–4）：enum 标签、
  长句 description、低频 label、服务器动态错误原文仍为英文。
- 登录页（OAuth 授权页）由服务器端模板渲染，不在本包（WebUI SPA）
  范围；其品牌归 BRAND-01 登录 SPA 线。
- 版本号保持上游 2.1.2（manifest 兼容要求），界面显示为
  “SuzuMail Admin v2.1.2”。
