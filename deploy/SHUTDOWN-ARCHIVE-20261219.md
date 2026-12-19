# SuzuMail 下线封存说明（2026-12-19）

- 用户 2026-12-19 21:40 亲令：邮箱服务删除、所有技术和代码封存保留 GitHub、VPS 清除不续费。
- 本提交把 Sakura 生产机（133.125.53.50）部署树与本仓库的全部差分、以及机器侧独有代码/配置同步回仓：
  - 修改差分：deploy/RUNBOOK.md、deploy/config/settings-manifest.json、deploy/lib/gate.sh、deploy/proxy/Caddyfile（均为 2026-12-11 杀毒拆除与 2026-12-17 mail.suzu.party 切换后的生产形态）。
  - 机器侧独有：deploy/docker-compose.yml（生产 compose，仓内此前缺失）、deploy/lib/gate-ctl-docker.sh、deploy/proxy/Caddyfile.bak-pre-swap、deploy/proxy/static/（售卖站静态面，含 mail.suzu.party 边缘补丁包 assets/index-DiKpAPKE.js 与 .well-known/mta-sts.txt）、deploy/stalwart/etc/config.json（仅存储后端参数，无凭据）、deploy/stalwart/etc/webui-suzumail-20261203-iconfix.zip（线上 WebAdmin UI 包；基础包与仓内 webadmin-custom/webui.zip 同哈希，未重复收录）。
  - configsvc 1.1.2 certfile 修复已在仓内（deploy/oneclick-configsvc/app.py），本次核对无差分。
  - 未入仓（凭据/数据类，只进机外留底包）：.env/.sales-env 凭据原件、证书私钥、Stalwart/Bulwark 数据、sales.db、/root 备份群、restic 仓口令记录。
- 数据留底包：VM ~/workspace/suzumail-deploy/archive-20261219/ 与 UMIDORI 异地各一份，清单见该目录 MANIFEST.md（含 DNS 记录快照）。
- 本仓库随后设为 Archived 只读封存。
