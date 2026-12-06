# DEPLOY R2 补件证据索引（D-M01 演练 / D-M03 / D-M04）

批次：SuzuMail SALES-DEPLOY 授权审查 R2 补件（执行面）
授权依据：主人本人 2026-12-06 09:12 JST 于 SuzuMail 专线亲口
「放行，继续」（UMIDORI 自有 suzumail 工作树/镜像执行类操作）。
执行面：UMIDORI（100.73.177.31）；生产 Sakura 全程零写入零重启
（仅只读读回，见 §4）。部署执行仍 NOT_AUTHORIZED。

## 1. D-M01 离线加载实机演练 — CLOSED（执行依据）

- 脚本：`scripts/dm01-drill.sh`；全程日志：`logs/dm01-drill.log`。
- 步骤实证（2026-12-06 09:14 JST，UMIDORI）：
  1. 起 host-local registry（官方 `registry:2`，仅绑 127.0.0.1:5000）。
  2. 绑定镜像 `suzumail/stalwart:1.2.0-sales08r6` 原样 tag+push。
  3. registry manifest digest 读回 =
     `sha256:35eda33c8e5937515c174a1c0350352cc4f8b71d8c4b6026d04b269e3092ad08`。
  4. 删除本地 127.0.0.1:5000 引用后，按 pin
     `127.0.0.1:5000/suzumail/stalwart@sha256:35eda33c…` 拉回，
     image id 与绑定值逐字一致（日志 `IMAGE_ID_MATCH=YES`）。
  5. 拉回镜像内 `/usr/local/bin/stalwart` sha256 =
     `04c7a7c39d425c4a1dbd3ce00ea33b09dbaf7a7c8d3024f6b963322c518e044a`，
     与 R1 绑定二进制哈希一致（日志尾部补验段；首轮因镜像入口点
     为 stalwart 本体未加 --entrypoint 而打印 usage，已在同日志内
     以 --entrypoint sha256sum 复验通过，如实保留两段记录）。
- 与 build-candidate.sh 保护机制的兼容：部署 pin 必须是 registry
  manifest digest、本地 image id 只作取证——本演练的 pin 正是
  host-local registry 的 manifest digest，语义完整保留；
  upgrade.sh 脚本零改动。执行日（Sakura）在目标机起同样的
  host-local registry 并重复本流程，S0 以 image id＋二进制哈希
  双读回为硬门。

## 2. D-M03 商业入口技术硬门 — CLOSED

实现：`sales/backend/sales_api/app.py`（改动前原文存
`scripts/app.py.pre-gate.txt` 备查），create_app 新增
`commerce_gate` / `test_subject_emails` 参数与
`SALES_COMMERCE_GATE` / `SALES_TEST_SUBJECT_EMAILS` 环境变量：

- open：正常营业。
- test：建单、支付尝试、续租建单按订单/会话绑定的**已验证恢复
  身份邮箱**与授权名单比对，名单外一律 503 `SALES_CLOSED`；
  预锁保留开放（受既有风控限流约束，预锁不产生订单与支付，
  交易面在建单/支付处按身份硬拦——保 J-02 测试主体可走真实
  前端全流程）。
- closed：预锁/建单/支付尝试/续租建单全部 503。
- 取值非法 → closed（fail-closed）。未给参数/环境时库层默认
  open（兼容既有测试与开发装配）；生产装配
  `sales/deploy/app_main.py` 强制要求显式设置，未设置拒绝启动，
  不存在静默 open 的生产路径。
- 支付回调 `/api/v1/payments/cilipay/notify` 不经过本门，任何
  模式下照常验签落账（实证见下 test 2）。

实证：`sales/backend/tests/test_deploy_r2_gate.py`（6 用例）：

1. closed：浏览面 200、预锁 503、已验证身份建单 503。
2. closed：open 期已建订单的签名回调照常 `success` 且订单落
   PAID（硬门只停新增交易、不停回调对账）。
3. test：访客建单 503；授权主体全链通过（建单→支付尝试→
   mock 回调→开通 SUCCEEDED）。
4. test：访客会话对主体订单发起支付尝试被拒且不落尝试行。
5. test：预锁开放（200），建单仍受身份门控（用例 3）。
6. 非法 gate 取值 fail-closed（建单 503）。

全量回归（本批代码）：py3.12 与 py3.13 各 **582 passed / 0
failed**（含新增 6 用例；命令与原始输出见 `logs/pytest-py312-full.log`
与 `logs/pytest-py313-full.log`）。

## 3. D-M04 Sales 镜像绑定 — CLOSED

构建正本（入仓）：`sales/deploy/Dockerfile`、
`sales/deploy/requirements.lock`、`sales/deploy/app_main.py`、
`sales/deploy/worker_main.py`、`sales/deploy/README.md`、
`sales/.dockerignore`（构建上下文 = `sales/`）。

- 基础镜像 digest 钉死：python:3.12-slim =
  `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`；
  node:24（仅前端构建 stage）=
  `sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623`。
- 依赖锁定：Python 走 requirements.lock（在钉死基础镜像内由
  pyproject 区间解析 pip freeze，21 包逐版钉死）；前端走
  package-lock.json + `npm ci`。
- 构建产物：`suzumail/sales:1.0.0-r2`，image id =
  `sha256:df581994dd52edbe2b39f234f0c959c8203c9809cd02ae22600a672970bb5cdc`
  （首建 cda87796… 因镜像内文件权限 640 导致 sales 用户不可读
  入口脚本，冒烟抓出后在 Dockerfile 加 chmod a+rX 重建——两轮
  冒烟日志均保留，终版以 df581994… 为准）。
- 冒烟（`scripts/dm04-smoke.sh`，全程 `logs/dm04-smoke.log`）：
  1. 无 SALES_COMMERCE_GATE 时 APP 拒绝启动（SystemExit 原文）。
  2. gate=test 启动：/healthz ok、SPA index 200、availability
     API 应答、未验证身份建单回 SALES_CLOSED；镜像内 DB 迁移
     33/33（max 0033_sales08_r2），DB 文件属 uid 10001。
  3. 删除权威账本（SUZUMAIL_DELETION_AUTHORITY_PATH）以镜像内
     真实函数回环：initialize_authority → record_authoritative_
     deletion(True) → load 读回 1 条，账本文件属 uid 10001。
  4. WORKER 同镜像启动存活（Up 12s＋started 日志），与 APP 为
     同一 image id（同版本要求）。
  5. 镜像内 sales_api 导入与锁定版本读回（fastapi 0.165.2 /
     uvicorn 0.55.0 / httpx 0.29.0，与 lock 一致）。

## 4. 目标机身份复核（只读，2026-12-06 09:36 JST）

Sakura（133.125.53.50）只读读回：hostname `mail.nopei.com`、
Docker 29.1.3、生产五容器 healthy（stalwart 1.2.0-suzu.2 /
bulwark 1.22.1-suzu.3 与 R1 包记录一致）、根盘余 88G、
MemAvailable 1222MiB（≥700MiB 门）。Sales 镜像尚未上传目标机
（按 runbook 属 DEPLOY S2 动作，本批未执行）；S2 落位后须在
目标机复录 image id 与本索引绑定值比对，不一致即停。

## 5. 本批未动

- SALES-01～08 已签收代码除 app.py 硬门新增外零改动（硬门为
  路由层新增分支，默认 open 与既有行为一致，全量回归证明）。
- 生产 Sakura 零写入零重启；未向 cilipay 发起任何真实交易；
  J-02 真金验收仍属 DEPLOY S8 硬门，本批未执行。
