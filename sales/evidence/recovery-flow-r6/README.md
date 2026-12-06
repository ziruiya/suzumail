# Recovery-flow 证据包（R5＋R6，2026-12-06）

本目录与 ../recovery-flow-r5/ 为购买流程修正批的原始证据，供独立
读回（R5 裁决 M-04 要求）。全部文件产生于 UMIDORI 隔离测试环境，
未触碰生产。

## R6（M-03 预验证入口＋浏览器实走）

- pytest-py313.log / pytest-py312.log：R6 代码全量回归原始输出，
  双环境各 **591 passed**（590＋新增预验证用例 1，零回归）。运行器
  为隔离容器 python:3.13-slim / python:3.12-slim 挂载
  sales/backend 执行 `pytest -q`。
- build-sales-r6.log：suzumail/sales:1.0.0-r6 的 docker build 原始
  日志；产物 image id
  sha256:c1ec71ae341f0cb5ad6ccb3b5262d25b7d9f1da6433b1e251e70e75f7778f2c8。
- shot-r6-1-preverify-notice.png：gate=test 隔离栈（名单＝
  livebuyer9@example.com）真实浏览器结账页：填恢复邮箱提交后出现
  「验证邮件已发送到您的恢复邮箱…完成验证后回到本页再次提交
  购买」提示，未建单。
- shot-r6-2-landing-confirmed.png：点验证邮件链接的落点页
  「恢复邮箱已确认」（令牌取自测试栈 mailbox 记录，全程未改 DB）。
- shot-r6-3-payment-page.png：回结账页再次提交→建单成功进入付款
  页（订单 SMFFF357B6F283AB7678E0DCEEA42D63BE）。
- shot-r6-4-provisioned.png：mock 支付完成→「开通成功」，
  gateone9@nopei.com 已开通。死锁解除全程浏览器实走。

## R5（凭据分离批，目录 ../recovery-flow-r5/）

- pytest-py313.log / pytest-py312.log：R5 代码全量回归原始输出，
  双环境各 **590 passed**（582 基线＋8，零回归）。
- build-sales-r5.log：suzumail/sales:1.0.0-r5 构建日志；image id
  sha256:69165f8d62f67aa51f9e10bb4aa316c5cbc785586d137afa27bd6c02804a4cdc。
- build-bulwark-suzu6.log：suzumail/bulwark:1.22.1-suzu.6 构建日志
  （R12 injected=3、--check already=3）；image id
  sha256:bcb13aae9454551fe5a8f3b0138af33c38e55ccec0f33cf233ed3590a002364b。
- shot-r5-1-banner-pending.png：邮箱界面顶部横幅（pending）：只有
  「重新发送确认信」按钮、无确认按钮，文案引导去恢复邮箱点链接。
- shot-r5-2-landing-success.png：恢复邮箱令牌落点页确认成功。
- shot-r5-3-after-confirm-reload.png：确认后回邮箱刷新，横幅不再
  出现。
