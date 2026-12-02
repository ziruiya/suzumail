# SuzuMail 售卖站（Sales）

契约正本：SUZUMAIL-SALES-V1.0（`~/workspace/suzumail-deploy/research/sales-contract-v1-20261202.md`）。
部署形态（契约 §A）：独立容器 `suzumail-sales`（FastAPI＋前端同服务、SQLite WAL、独立用户/订单库，不与 Xboard 同步）。

## SALES-01 批次范围（本目录当前状态）

只含后端基础层：**独立数据库、价表引擎、库存投影、锁名、容量准入**。
订单/支付/自动开户/找回密码/前端页面不在本批（SALES-02 起）。

```
backend/
  pyproject.toml
  sales_api/
    db.py           SQLite(WAL) 连接＋编号 SQL 迁移运行器
    migrations/     0001_init.sql（价表/保留名/投影/锁名/报价/容量全表）
    names.py        地址名规范化与校验（§B）
    reserved.py     保留名七类种子（45 个 exact）与判定
    pricing.py      价表数据（版本化）＋报价引擎＋价格快照（§C）
    seed_data.py    幂等种子入口：python -m sales_api.seed_data --db <path>
    inventory.py    address_inventory 投影、60s 对账同步口径、120s 新鲜度（§B）
    claims.py       address_claims 原子锁名全生命周期（§B/§I-04 机制）
    capacity.py     容量准入闸门＋容量预留记账（§E U-07）
    availability.py 可用性决策枚举 INVALID/OCCUPIED/AVAILABLE/UNKNOWN_STALE
    app.py          FastAPI 骨架（仅 /healthz，公开接口随后续批次）
  tests/            pytest 全套＋handcalc.py 双法核对表
```

## 如何跑测试

```bash
cd sales/backend
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q
PYTHONPATH=. .venv/bin/python tests/handcalc.py   # 手算表 vs 引擎，20 例
```

## 口径与解释项（与契约的衔接决定，逐条留痕）

1. **锁名一行一地址**：address_claims 以 normalized_address 为主键；过期/释放后
   同一行就地复用为新 claim（version 递增）。历史 claim 流水不在本表留存，
   审计流水归 SALES-07 的 audit_events。
2. **20GB 字节定义**：plans.quota_bytes = 20,000,000,000（十进制 GB）。
   契约要求字节精确、不做 GB/GiB 静默换算；此定义须在 SALES-02 与 Stalwart
   侧实际写入的配额值对账后锁定。
3. **特征规则定义**（§C 只给类别与倍率，细则在此定版）：
   连续＝len≥3、同类字符（全数字或全字母）、码位严格单调 ±1；
   重复及规律＝全同字符，或 len≥4 的 ABAB 型周期重复（两字符不同）；
   纯数字乘数仅 len≥3（与契约一致）；乘数相同时 feature_kind 标注优先级
   吉利＞连续＞重复＞词典＞纯数字。
4. **名单种子为首发集**：词典词 20 个、吉利组合 12 个（含 99、999），均存
   pricing_features 表按 pricing_version 版本化，后续扩充走新版本，不改旧版本。
   顶级稀缺名（如 8、888、666）公式价照常可算，是否改走 premium_inventory
   人工指定价由运营登记决定（登记即覆盖公式并留痕）。
5. **保留名 prefix 规则**：机制已实现（match_type='prefix'），首期不种任何
   prefix 行——避免误伤（如 admin 前缀会误杀 admin1 类正常名）；需要时逐条评审落表。
6. **Stalwart 投影同步的字段映射为 TODO**：StalwartInventorySource 按
   x:Account/query＋x:Account/get 形态实现，对 name/email/aliases 防御性提取；
   确切字段形态待 SALES-02 在 p0 测试栈实证后收紧。同步引擎本身（全量替换、
   失败不推进成功时间、内部行隔离）已由 FakeSource 测试全覆盖。
7. **PREMIUM_INQUIRY 按不可售处理**：契约 §I-06 定「尚未定价的特殊库存暂不
   上架」，故可用性返回 OCCUPIED、报价抛 NotQuotable；与 RESERVED 同口径对外
   （统一「已被占用」，不泄露类别）。
8. **报价有效期 15 分钟**：与 CHECKOUT 锁名窗对齐（契约未单独给报价 TTL，
   此为本批裁量，SALES-03 下单链如需调整再改）。
9. **容量 committed 注入**：admission_check 的 committed_quota_bytes 由调用方
   注入（Stalwart 既有账户配额合计）；SALES-01 无 mail_accounts 表（归 SALES-02），
   本批以参数口径交付并有测试覆盖各组成部分。

## SALES-01 交付说明

- 制作方：**Muse 备选制作**。原因：施工时 UMIDORI 被并行品牌包的 Rust 构建
  占满（load 20+ 持续，Codex 探针 exec 在该环境下未能完成），为守 UMIDORI
  构建纪律（并发 1、生产优先）切换备选制作；Codex 路线未用完额度问题不成立，
  是环境饱和问题。GPT 复审照常执行（见审查留档）。
- 文件清单：backend/sales_api/ 11 个模块＋1 个迁移；tests/ 6 个测试文件＋
  handcalc.py；pyproject.toml；本 README。
- 测试结果：pytest **43 passed**；handcalc 双法核对 **20 例 0 不一致**
  （含契约 5 示例、季/半年/三年总价、两处 .5 四舍五入案）。
- 验收硬点自证：同名并发锁名 16 线程抢占恰好 1 成功（test_claims）；
  投影过期 121 秒未知地址返回 UNKNOWN_STALE、绝不 AVAILABLE（test_availability）；
  已付款 claim 永不被 sweep/释放（test_claims）；容量 80% 阈值边界恰好
  等于上限时准入、超 1 字节拒绝（test_capacity）。
- 延后实证（已登记，非静默缺口）：StalwartInventorySource 对 p0 测试栈的
  活体同步一单——UMIDORI 饱和期间未跑，归 SALES-02 开户链实证时一并完成
  （SALES-02 本就必须连 p0 管理 API）。
- UI_REVIEW: NOT_APPLICABLE（纯后端批次，契约 §J-X）。
