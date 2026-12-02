# WebAdmin 中文化覆盖率报告（BRAND-03，2026-12-02；2026-12-03 返工附录见文末）

## 口径一：客户端 UI 字典（i18next）
- 上游唯一语言资源 `src/i18n/en.json`：679 个叶子键（678 原有 + 本批新增 `language`）。
- 本批新增 `src/i18n/zh.json`：679/679 键全译，键集与 en 完全一致（脚本比对：missing 0、extra 0）。
- 插值参数 `{{...}}` 逐键比对：不一致 0。
- 默认语言：简体中文（zh）；用户菜单可切换 English；选择存 localStorage
  (`suzumail-admin-locale`)，优先于服务器账号 locale；账号 locale 仅在无本地
  选择且属于 {zh, en} 时生效（`src/i18n/index.ts` 的 setLocale）。
- 品牌串已中文化/品牌化：bootstrap 欢迎语、version.label（SuzuMail Admin
  v{{version}}）、logo alt 等。

## 口径二：服务器 schema 驱动的动态文案（映射字典）
机制结论（探针）：上游 WebUI **没有** schema 标签映射层——表单标题、分区
标题、字段 label/description、列表名、布局名均由服务器 `/api/schema`
以英文直接下发并原样渲染（FieldRow/DynamicForm/schemaStore 读回确证）。
本批在客户端新增映射层 `src/i18n/schemaZh.ts`：schemaStore 保存原始
schema，渲染用 schema 经 `localizeSchema()` 深拷贝后按显示属性
（forms: title/label/keyLabel/description；lists: title/subtitle/label/
singularName/pluralName；layouts: name/title；objects: description）
查字典替换；语言切换时自动重译。字段 `name`、配置键、权限名、API 标识
不改（walk 按区段限定键集，字段 name 不在其中）。

数据来源：测试栈 p0 实际下发的 /api/schema（2026-12-02，gzip 189,915 B，
解压后 forms 433 / fields 382 / lists 83 / layouts 3 / enums 204）。

- schema 全部不同文案串：5,321（其中 enum.label 3,357、field.label 1,164、
  section.title 308、object.description 136、layout.item 132、form.title 69、
  list.singular/plural 67+67、list.column 11、keyLabel 9、layout.name 1；
  另 schemas 内长句 property description 未计入字典目标）。
- 本批字典 `i18n/schema-zh.json`：425 条。
- 主要设置区子集（导航/列表/分区/字段/对象，共 2,121 个不同串、4,461 次
  出现）：键覆盖 422/2,121 = 19.9%；按出现频次加权覆盖 2,645/4,461 = 59.3%。
- 全量口径：422/5,321 = 7.9%（键）。

## 已知缺口（如实记录）
1. enum 变体 label（3,357 个，多为权限/枚举值显示名）未译——映射层明确
   不处理 enums，避免误译程序标识；管理界面中此类下拉/徽章仍显示英文。
2. `schemas` 内 property 长句 description（字段帮助文本）未译：字典仅含
   短标签；长句逐条翻译未在本批范围内完成，字段下方说明仍为英文。
3. 低频字段 label（约 1,700 个不同串）未译，命中字典外时回退英文原文。
4. 服务器返回的动态错误文本（JMAP error 描述等）不在客户端字典范围，
   仍为服务器英文（jmapErrors 客户端文案已译，服务器原文不译）。
以上缺口不影响中英硬门中的「UI 静态文案中文默认 + 可切英」；schema 区
为「主要设置区已覆盖、长尾未覆盖」状态，后续批次可按频次表继续扩字典
（频次表生成方法见 build 记录：/api/schema 抽取 → Counter 排序）。

---

## 返工附录（2026-12-03，GPT 技术审查 M-01 关闭）

上文四项「已知缺口」已在本批全部关闭，口径如下（数据源：候选同版实例
实际下发的 /api/schema，1,003,436 B，与生产同为 v1.2.0 社区版候选）：

- 扩展盘点（walk 键集扩充后）：不同显示串 **7,433** 条——forms
  title/label/keyLabel/description/**subtitle/placeholder/valueLabel**、
  lists title/subtitle/label/singularName/pluralName、layouts name/title、
  objects description、fields properties 的 **description**、enums 的
  **label 与 explanation**、schemas 的 **variants[].label**。
- 字典 `i18n/schema-zh.json`：**6,854** 条（原 425 条全部保留、冲突 0），
  覆盖盘点内 6,830 条；其余 604 条为按口径保留原文（协议名、配置常量、
  时区标识、无字母串等，含字典内恒等条目 318 条）；**未覆盖 0**；
  占位符（`{...}`/`%s` 等）不一致 0。
- 缺口 1（enum label）关闭：enums 仅映射 label/explanation，**name（提交
  值）永不映射**。实证：管理界面把账户区域设置由英文标签改为中文标签
  「日本的日语区域设置。」保存后，服务器存储值读回为 `ja-JP`。
- 缺口 2（长句 description）关闭：fields description 与 schemas
  variants label 均已纳入 walk 并全量翻译；判别器（@type）选择器标签
  来自 schemas variants label，已实测全中文。
- 缺口 3（长尾）关闭：全量盘点未覆盖 0（见上）。
- 缺口 4（动态错误）关闭：`src/lib/jmapErrors.ts` 新增
  `localizeServerError`——仅 zh 生效；精确映射表＋模式映射表（枚举越界、
  解析失败、已存在、必填为空等），未知错误保留服务器原文并加后缀
  「（服务器原文提示）」（i18n 键 `jmapErrors.serverOriginalNote`，en/zh
  字典各 680 叶子键齐平）。实证：创建非法域名时界面显示
  「Invalid domain name （服务器原文提示）」。
- 验收形态：候选实例实登 WebAdmin（中文）逐面核查——账户列表、账户编辑
  表单（区段/字段/说明/判别器/枚举下拉 400+ 项）、设置页 x:Http（含
  subtitle）、创建域名表单，均为中文；英文模式不受影响（映射层仅 zh
  生效）。证据：suzumail-deploy/research/brand-rework-evidence-20261203.md。
