# Bulwark i18n overlay（zh/ja 时区段补译）

## 这是什么

Bulwark 1.22.1 的 zh、ja 语言包里，设置页「语言、地区与时间」的
`settings.language_region.time_zone.*` 四个键（label / description /
auto / preview_now）上游只给了英文，从未翻译——P0 第七批人工走查
（research/p0-i18n-walkthrough.md）登记为 zh/ja 唯一成块漏译。
2026-12-01 复核：上游最新版仍是 1.22.1，且上游 main 分支的
`locales/zh/common.json`、`locales/ja/common.json` 里这四键仍是英文，
没有现成新版可升。本覆盖层在镜像构建期把这四键在 zh/ja 消息包里
改成本目录 `translations.json` 给定的译文，其余语言与功能零改动。
不改 Stalwart 源码，也不改 Bulwark 源码仓库——只改构建产物。

## 译文

| 键 | zh | ja |
|---|---|---|
| label | 时区 | タイムゾーン |
| description | 以此时区显示邮件和日历的时间，而不是浏览器报告的时区 | メールとカレンダーの時刻を、ブラウザが報告するタイムゾーンではなく、このタイムゾーンで表示します |
| auto | 自动（{zone}） | 自動（{zone}） |
| preview_now | 现在： | 現在： |

## 实现方式

Bulwark 的语言包在构建时被编译进 `/app/.next` 的 JS chunk（一文件
一语言）。`patch-bulwark-i18n.mjs` 遍历 chunk，只对能由其自身
`language_region.title`（zh=「语言、地区与时间」、ja=「言語、地域、時刻」）
正向识别为 zh/ja 的文件，把未译的英文块整块替换为译文块；识别不出
或属其他语言的文件一律不碰。脚本幂等；`--check` 模式下发现 zh/ja
仍有未译块时退出码 1；若英文源块在整个目录里都找不到（上游打包
方式变了），退出码 2 并报错，不许静默无操作。

## 构建与使用

```sh
docker build -t suzumail/bulwark:1.22.1-suzu.1 deploy/bulwark-i18n-overlay/
```

镜像标签规则：`suzumail/bulwark:<上游版本>-suzu.<n>`。部署侧
（deploy/host-mail 的 Bulwark 服务）引用此标签，不再直接引用
ghcr.io 上游标签。`deploy/install.sh` 会在拉取镜像前自动构建
本覆盖层（P3 返工补齐接线），手动构建命令同上。

## 产物身份（P3 返工登记，GPT P3-04）

- **基础镜像**：`ghcr.io/bulwarkmail/webmail:1.22.1`，digest 钉版
  `sha256:fa3f75716ebce58fdea0fe31d0202b5d42c5396ad943c774ff311556c433c307`
  （与演示站/测试栈运行容器 RepoDigests 及 `docker images --digests`
  双法核对一致，2026-12-02）。Dockerfile 的 FROM 已带此 digest，
  标签仅作可读提示。
- **覆盖层产物**：`suzumail/bulwark:1.22.1-suzu.1`。构建来源＝本仓库
  `deploy/bulwark-i18n-overlay/`（Dockerfile＋translations.json＋
  patch-bulwark-i18n.mjs，随仓库提交钉版）。UMIDORI 测试栈实建
  镜像 ID `sha256:18e2f5eac03b390638645273ba196fd587a8a090e56f7f72bd05df038ebaab74`
  （2026-12-01 构建，即 P3 终验与样品站所用产物；重建后镜像 ID
  应与此一致，不一致时先查基础镜像 digest 与补丁脚本是否被改动）。

## 升级维护（每次 Bulwark 升版必走）

1. 先查上游新版 `locales/zh/common.json` 与 `locales/ja/common.json`
   的 `settings.language_region.time_zone`：若上游已译，**退役本
   覆盖层**，部署侧改回上游标签并在本文件记一笔。
2. 若仍未译：把 Dockerfile 的 FROM 改为新版标签＋新 digest（先
   `docker pull` 后以 RepoDigests 读回 digest 填入，不许只写标签）
   后重跑构建。构建
   内含 `--check` 自检，失败即构建失败；若报退出码 2，先人工核对
   新版 chunk 结构再更新 `translations.json` 的 `source_block`。
3. 升版后按 P3 终验同法复验：zh、ja 各开一次设置页截图存档，
   确认时区段为译文。
