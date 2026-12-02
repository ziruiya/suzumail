# icons/ — SuzuMail PWA／应用图标（BRAND-04b 定版产物）

规格正本：`~/workspace/suzumail-deploy/research/pwa-icon-design-20261202.md`
（GPT 定版 `SUZUMAIL_PWA_ICON_DESIGN: APPROVED`，OPEN_DESIGN_ITEMS: 0）。
品牌橙唯一标准 `#F39800`；PWA `background_color #C9D6E4`、`theme_color #F39800`。

## 本目录文件名 ↔ 规格 §6.2 产物对应

| 本目录文件 | 规格产物 | 说明 |
|---|---|---|
| `icon-192.png` | `icon-192.png` | any，圆角玻璃砖、透明外角，铃铛 63.9%／68.6% |
| `icon-512.png` | `icon-512.png` | 同上 |
| `maskable-192.png` | `maskable-192.png` | maskable，玻璃满幅不透明，铃铛宽 51.0% |
| `maskable-512.png` | `maskable-512.png` | 同上 |
| `apple-touch-icon.png` | `apple-touch-icon.png` | 180²，满幅不透明，铃铛高 62.0% |
| `favicon.svg` | `favicon.svg` | 小尺寸光学校正版矢量（透明底，82%／88%） |
| `favicon.ico` | `favicon.ico` | 16/32 光学校正版＋48 原始几何版，PNG 条目封装 |
| `favicon-32.png` | `favicon-32.png` | 光学校正矢量直接渲染 |
| `bell-512.png` | （规格外保留名） | 内容＝`master-favicon-normal-1024` 的 512 渲染：透明底原始几何铃铛（82%／88%），供一般品牌引用；**不是** PWA 图标 |

上级 `../favicon.svg` 与 `favicon.svg` 同内容（光学校正版）。

## 母版与可复现性（规格 V-14）

母版 5 件（master-any-1024／master-maskable-1024／master-apple-1024／
master-favicon-small.svg 源几何／master-favicon-normal-1024）、生成脚本
（produce.py＋trace_svg.py）、工具版本与全部产物 SHA256 存档于
`~/workspace/suzumail-deploy/research/brand04b-pwa-icons/`。
Bulwark 覆盖层副本在 `deploy/bulwark-custom-overlay/branding/`
（maskable 明/暗两名同内容＝规格的单变体口径）。
