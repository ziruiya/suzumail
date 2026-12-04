# SALES-07 证据索引（evidence/sales07/）

批次：SALES-07（风控＋Telegram 通知＋运营）；基线 c0fb879a；候选见送审包
research/sales07-r1-review-package-20261204.md。

## 文件

- `pytest-py313-full.log` — Python 3.13 全量回归原始日志：513 passed。
- `pytest-py312-full.log` — Python 3.12 全量回归原始日志：513 passed。
- `pytest-sales07-targeted.log` — SALES-07 六个新测试文件定向运行
  （-v 逐项）：53 passed（telegram 14 / telegram_chain 8 / risk 12 /
  app 3 / tier_abuse 10 / ops_backup 6）。

## 活体证据口径（Telegram 四类事件）

四类事件 E1 PAID / E2 PROVISIONED / E3 MANUAL_REVIEW / E4 REFUNDED
在测试栈内由真实业务链触发（真实签名回调付款→开通 Saga→退款
执行/裁决），outbox 恰各入队一次、分发器以记录型 sender 出口送
达，断言全在 `tests/test_sales07_telegram_chain.py`（定向日志逐项
可读）。生产启用（bot token/chat_id 注入生产配置）归 DEPLOY S7，
不在本批。

## 自测结论与证据的关系

本 INDEX 只作索引；一切结论以日志正本与仓库测试代码为准，可独
立读回（SALES-06 R3 教训：自测报告不算证据，证据正本入仓）。
