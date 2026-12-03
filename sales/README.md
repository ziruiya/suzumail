# SuzuMail 售卖站（Sales）

契约正本：SUZUMAIL-SALES-V1.0（`~/workspace/suzumail-deploy/research/sales-contract-v1-20261202.md`）。
部署形态（契约 §A）：独立容器 `suzumail-sales`（FastAPI＋前端同服务、SQLite WAL、独立用户/订单库，不与 Xboard 同步）。

## SALES-03 批次增量（支付链，§D/U-04）

- `sales_api/migrations/0008_payments.sql`：payment_attempts / payment_events / refunds 三表（资金事实以 payment_events 为准、退款以 refunds 台账为准；商户密钥绝不落库）。
- `sales_api/payments.py`：cilipay 经典协议客户端（mapi 下单/查单/退款，transport 可注入）；MD5 签名与金额整数分换算；支付尝试（同尝试复用 out_trade_no、确定失败才换号）；通知处理（验签→核 pid→金额→交易号冲突→单事务落事件＋mark_paid＋锁转 PAID_PROVISIONING＋幂等入队，落账后才回 success；重复事件只落 DUPLICATE 行）；迟到付款进 LATE_PAYMENT_REVIEW、同订单第二笔真实付款自动登记退款台账；主动对账（15 分钟内 45 秒节奏、期限必查、其后每小时、过期后 24 小时内续查）；退款链（U-04 必退四类＋无理由政策拒绝、审核/执行两步、部分退款、网关失败与结果未知分别处置）；每日资金汇总。
- `sales_api/app.py`：落地 `GET|POST /api/v1/payments/cilipay/notify`（商户配置只从环境变量 SALES_CILIPAY_PID/KEY/API_BASE 注入，未配置一律回 fail）。
- 测试：`tests/test_sales03_payments.py`、`tests/test_sales03_refunds.py`、`tests/payment_fixtures.py`（假网关）。
- 未做（按批界）：新 pid 未在 cilipay 生产开设（准备清单在部署侧 research/sales-03-pid-prep-20261202.md，待父级确认后执行）；J-02 真金实测不在本批。
- 返工 R1 附记（接管收尾，GPT R1 裁决 M-01～M-09）：资金事件全程单一写事务（不同交易并发收敛为一应用＋一重复付款）；付款事务内同步锁名转 PAID_PROVISIONING＋容量预留转 PAID、归属异常进人工状态不入队；重复判定全量资金身份核验（收敛包装共用同一函数）＋mapi 登记交易号绑定；退款原子领取执行权、结果未知进 MANUAL_REVIEW 不自动重试、余额事务内重验＋绑原始 APPLIED 事件；关单须全部尝试当场确认未付且不凭查单释放地址/容量（锁名转资金保护）；尝试 UNKNOWN 先对账/禁换号、下单意图预标记、对账覆盖全部未决尝试与已完成订单、每日汇总分列真实收款/重复通知/实际退款；HTTP 入口拒绝重复参数、异常统一回 fail、网关消息脱敏。测试增至 `tests/test_sales03_rework_r1.py`（22 项关闭断言）＋并发三景，全量 215 passed（本机＋UMIDORI 双环境）。
- 返工 R2 附记（GPT R2 裁决残余 M-04-R1～M-09-R1；M-01～M-03 已关闭）：未知退款只能经对账裁决原语收敛（refund_adjudications 持久化结论/证据/操作员，普通批准禁入、批准与结果回写全代次条件、EXECUTING 崩溃遗留超时收敛、退款应答缺 code 归未知）；退款逐笔绑定资金事件全字段核验＋逐事件余额、迟到付款补偿独立入口（kind=LATE_PAYMENT）；关单证据快照＋关单前新鲜度复核、锁名归属校验与保护失败告警、期限届满即按迟到口径（不等订单状态被扫）；非 FAILED 尝试全面禁换号、下单执行权改 SUBMITTING 在途态原子领取（20 并发提交恰一次 mapi 实测）、UNKNOWN 重提只认网关结构化未创建证明（code=-3，不再靠消息子串）、mapi 缺 code 归未知；人工责任按尝试逐个登记、实际退款按 executed_at 归属日汇总（申请量分开）；审计/日志全路径脱敏（httpx 日志 key 过滤器）、notify 端点完整异常边界。测试 `tests/test_sales03_rework_r2.py` 20 项，全量 235 passed（本机＋UMIDORI 双环境）。
- 返工 R3 附记（GPT R3 裁决残余 M-04-R1-R1～M-09-R1-R1；M-05-R1 已关闭，累计 4/9）：退款远端调用前加执行权最终栅栏（状态＋领取代次复核，回收→裁决重批→他人领取后旧执行者不得再发起远端退款）、退款应答 code 类型非法归未知；查单身份核验覆盖已付/未付全部分支（缺失或异单号一律不作资金事实/关单证据）、关单快照纳入尝试代次防状态往返；下单领取后、远端调用前以入口时刻＋真实流逝复核订单状态与支付期限、SUBMITTING 崩溃遗留超时收敛回 UNKNOWN 并接入对账与 submit 恢复路径；人工责任去重查询与插入同写事务（20 并发恰一条实测）；异常链断链（from None＋transport 统一脱敏出口）、日志脱敏过滤器下沉 handler 层覆盖 httpcore 子日志器。测试 `tests/test_sales03_rework_r3.py` 11 项，全量 246 passed（本机＋UMIDORI 双环境）。

- 返工 R4 附记（GPT R4 裁决残余 M-04-R1-R1-R1／M-07-R1-R1-R1／M-09-R1-R1-R1；R4 时累计关闭 6/9，本批目标关闭剩余 3 项；R5 复审实际关闭 2 项（M-04、M-09），M-07 剩超时回收后远端重提缺口（M-07-R1-R1-R1-R1）留 R6 关闭）：退款重新批准（CONFIRMED_NOT_REFUNDED）新增旧执行者终止证明硬门——裁决原语必须同时收到 executor_termination_evidence_ref（旧执行者已终止或已可靠隔离的证明引用，如受控人工终止记录）并落 refund_adjudications 新列，无证明拒绝裁决、继续 MANUAL_REVIEW；退款应答码分级：0 成功、负整数＝协议结构化错误归 FAILED、正整数未定义码归未知进人工复核（R2 的 KeyEchoRefundGateway 夹具随之由 code=1 改 -1 以合新口径，其 FAILED 脱敏验收点不变）；下单执行代次全链保护——payment_attempts 新增独立列 submit_generation（迁移 0010），领取 SUBMITTING 时递增并返回保存、mapi 前以 _submit_execution_fence 复核代次归属、成功/失败/传输异常/资格拦截四种回写全部绑定代次，超时回收改口径为「不推定旧执行者终止」（迟到发起被栅栏拦、迟到回写被代次条件拦）；_call_transport 取消 GatewayError 透传分支，一切 transport 异常统一脱敏转换＋from None 断链。测试 `tests/test_sales03_rework_r5.py` 10 项（终止证明关闭断言、退款码分级、代次栅栏、阻塞 mapi 迟到三态不覆盖 B、GatewayError 直抛/带链脱敏），全量 256 passed（本机＋UMIDORI 双环境），handcalc 20 例 0 不一致。
- 返工 R6 附记（GPT R5 裁决唯一残余 M-07-R1-R1-R1-R1，按方案 A 关闭；R5 时累计关闭 8/9，本批关最后 1 项）：超时回收后的远端重提保护——`recover_stale_submitting` 与 submit_attempt 内联回收在把 SUBMITTING 收敛回 UNKNOWN 时同时置 `resubmit_guard=1`（迁移 0011 新增保护标记与解除落账三字段）；带保护的尝试只许查单（查单见已付仍照常处理资金事件，不吞真实收款），即使查单 not_found 也不得同号重提，`_claim_submit_execution` 对带保护的 UNKNOWN 尝试一律拒绝领取作兜底；唯一解除入口 `release_resubmit_guard` 与 M-04 终止证明同源硬门——必须附旧执行者已终止或已可靠隔离的证明引用（空白拒绝），解除时证明引用/解除人/解除时刻落尝试行并写审计事件；解除后重提仍受执行代次全链保护（旧代次栅栏失效、迟到回写不覆盖）。测试 `tests/test_sales03_rework_r6.py` 5 项关闭断言（无证明只许查单/附证明解除后恰一次同号 mapi、内联回收同样带保护、带保护查单已付照常落账、解除前置条件、代次保护不回归）；既有测试随新口径更新三处并如实披露：R3 的 `test_m07r2_stale_submitting_recovers` 改为回收后先断言无证明不得重提、附证明解除后同号重提成功，R5 的 `_late_response_scenario` 与 `test_m07r3_claim_generation_and_fence` 在 B 重新领取/重提前插入附证明解除（迟到三态与代次断言不变）。制作方说明：本批首选 Codex 在 UMIDORI 三度因沙箱只读挂载（Errno 30）未能落笔，按备选路线由 Muse 制作。全量 261 passed（本机＋UMIDORI 双环境），handcalc 20 例 0 不一致。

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
- 文件清单：backend/sales_api/ 11 个模块＋2 个迁移；tests/ 7 个测试文件＋
  handcalc.py；pyproject.toml；本 README。
- 测试结果：pytest **43 passed**；handcalc 双法核对 **20 例 0 不一致**
  （含契约 5 示例、季/半年/三年总价、两处 .5 四舍五入案）。
- 验收硬点自证：同名并发锁名 20 线程抢占恰好 1 成功（test_claims）；
  投影过期 121 秒未知地址返回 UNKNOWN_STALE、绝不 AVAILABLE（test_availability）；
  已付款 claim 永不被 sweep/释放（test_claims）；容量 80% 阈值边界恰好
  等于上限时准入、超 1 字节拒绝（test_capacity）。
- 延后实证（已登记，非静默缺口）：StalwartInventorySource 对 p0 测试栈的
  活体同步一单——UMIDORI 饱和期间未跑，归 SALES-02 开户链实证时一并完成
  （SALES-02 本就必须连 p0 管理 API）。
- UI_REVIEW: NOT_APPLICABLE（纯后端批次，契约 §J-X）。

## R1 返工记录（GPT 复审 REJECT → M-01～M-07，FIX_SCOPE 冻结）

GPT R1 裁决：SALES01 REJECTED、MUSTFIX 7（P0×3/P1×4）、解释项 9/9 通过
（8 ACCEPT＋#9 有条件）、SALES01_REWORK: AUTHORIZED。返工逐项对应：

- **M-01 资金未决保护**：address_claims 新增 funds_unresolved 持久化标志
  （迁移 0002）；未决锁不被 expire_sweep 释放、create_claim 不可覆盖、
  可用性恒为 OCCUPIED；释放须 release_claim(..., funds_safe=True)
  （已记录的资金安全裁决）；置位走 set_funds_unresolved（带代次条件）。
  expire_sweep 的 protected 参数保留为附加防线。
- **M-02 归属与代次**：convert/mark_paid/release 全部改为会话/订单归属＋
  阶段＋expected_version 条件更新，旧订单迟到付款/释放改不动新归属的锁；
  create_claim 只许 CHECKOUT 类型，ACCOUNT/RESERVED/TOMBSTONE 走
  create_system_claim（无 TTL）；PAID_PROVISIONING 只能由 mark_paid 转入。
- **M-03 容量原子准入**：正式入口 admit_and_reserve（同一 BEGIN IMMEDIATE
  事务内重算＋写预留，并发只成一单）；admission_check 降为只读预览；
  PAID 容量普通释放拒绝，须 release_paid_capacity(refund_approved=True)；
  配额必须为正整数。
- **M-04 投影并集**：address_inventory 改（地址＋来源）复合主键，内部占用
  与 Stalwart 占用并存、查询取并集，同步只替换 stalwart:* 行；同步加防
  迟到覆盖（started_at 早于已落库的成功同步 → superseded 作废）。
- **M-05 价表版本纪律**：seed_pricing 同版本差异即抛 PricingVersionConflict
  （改价须新建版本）；规则乘数（pure_numeric/sequence/repeat）入
  pricing_rules 版本化定义、引擎只读库；quote() 执行 minimum_term_months
  （BelowMinimumTerm）；报价快照补 plan_code/plan_version/quota_bytes/
  currency 四列；零价/负价拒绝。价表批准记录：契约 §1 U-11，用户
  2026-12-02 21:00 拍板定版（分档价表＋乘数＋租期折扣即 §C 定版值）。
- **M-06 锁名资格闸门**：create_claim 在写事务内重查保留名/精品策略/
  库存占用/新鲜度（CHECKOUT 阶段库存未知或过期拒绝，reason=
  INVENTORY_STALE；PRE_CHECKOUT 免新鲜度、转正时补全量重查）；
  normalize_and_validate 先验原始输入 ASCII 再小写归一（堵 K U+212A
  被 lower 成 k 的绕过）。
- **M-07 容量失败关闭**：sales_enabled 首次种子默认 false（须运营显式
  开启）；committed 未知（None/负数）、backup_ok 非 True、relay_ok 非
  True、开关缺失——任一成立即拒绝准入（COMMITTED_UNKNOWN /
  BACKUP_INSUFFICIENT / RELAY_UNCONFIRMED）。
- 返工后测试：pytest **59 passed**（原 43 场景全保留＋tests/test_rework.py
  16 项对 GPT 冻结清单）；handcalc 双法核对仍 **20 例 0 不一致**；
  同名并发锁名测试加压至 20 线程恰好 1 成功；容量并发争最后一份配额
  8 线程恰好 1 个预留（test_rework）。

## R2 返工记录（GPT R2 复审 REJECT → M-01-R1～M-07-R1，范围冻结）

GPT R2 裁决：SALES01 REJECTED、残余 MUSTFIX 7（均为 -R1 深化项，NEW 0）、
PRICING_USER_APPROVAL: CLOSED；M-04 多来源并集、M-05 多个子项、M-07 五子项
已 PASS。返工逐项对应（迁移 0003）：

- **M-01-R1 正式锁默认保护**：phase=CHECKOUT 的 claim 创建/转正即
  funds_unresolved=1——TTL 只结束支付窗口、不解除归属；到期不被 sweep
  释放、不可被覆盖，须 mark_paid 或 release_claim(funds_safe=True) 解除。
  预锁保持 0、到期正常释放。
- **M-02-R1 归属联合约束**：mark_paid 要求 claim 已绑定同一 order_id
  （空订单锁不得被认领）、类型 CHECKOUT＋阶段 CHECKOUT＋代次全符，同订单
  重复通知幂等返回 True；release_claim 新增 owner_ref 必填（须等于
  order_id 或 checkout_session_id），且只许释放 claim_type=CHECKOUT，
  ACCOUNT/RESERVED/TOMBSTONE/PAID 一律拒绝；convert 强制 order_id 非空。
- **M-03-R1 预留内部化＋共同事务**：删除公开 reserve_capacity，只剩内部
  原语 _insert_reservation（调用方事务内使用）；db.immediate() 改可重入，
  create_claim＋admit_and_reserve 可由外层包成共同事务（回滚联动已测）；
  release_paid_capacity 的放行参数改名 compensation_approved，口径为已落
  记录的实际资金补偿裁决。
- **M-04-R1 同步失败毒化新鲜度**：inventory_sync_state 加 last_attempt_at/
  last_attempt_ok（迁移 0003）；真实同步失败置 ok=0，is_fresh 立即转假
  （未知地址回落 UNKNOWN_STALE）；superseded 不记 attempt、不毒化新快照；
  成功同步置 ok=1 恢复新鲜。
- **M-05-R1 档位最低租期＋人工价版本绑定＋旧库兼容**：新增
  pricing_tier_policies（版本化，首发全档 1 个月），quote() 取档位与单
  地址两者更严；人工价须 premium.pricing_version 与报价版本一致（列在
  0001 已存在、另带 approved_by/at 授权记录，存量 NULL 由迁移 0003 回填）；
  seed_pricing 改为逐数据集比对：非空且不一致才冲突，为空则回填——
  0001 时代旧库升级自动补 rules/policies。
- **M-06-R1 入口自验**：create_claim/create_system_claim 先
  normalize_and_validate 原样校验（直传 K/大写/非法字符 reason=INVALID_NAME
  拒绝）；phase 只许 PRE_CHECKOUT/CHECKOUT；预锁与正式锁都要求库存新鲜。
- **M-07-R1 输入契约＋硬顶＋升级重关＋交接**：AdmissionInputs 打包
  （committed/host/backup/relay/observed_at），观察超 300 秒或缺失
  INPUTS_STALE；disk_stop_percent 判定硬顶 80%；迁移 0003 升级时强制
  sales_enabled 重置 false；handover_paid_reservation 把已付预留交接给
  账户（状态 HANDED_OVER，预留侧不再计、改由 committed 侧记账）。
- 返工后测试：pytest **70 passed**（新增 tests/test_rework_r2.py 11 项定向
  反例逐条对应 GPT 的 R3 最小验收清单）；handcalc 仍 20 例 0 不一致。

## R3 返工记录（GPT R3 复审 REJECT → 封顶清单 3 项）

GPT R3 裁决：M-01-R1 / M-04-R1 / M-05-R1 / M-06-R1 **CLOSED**（累计关闭 4），
残余封顶 3 项（M-02/M-03/M-07-R1-R1，NEW_MUSTFIX 0）。返工（迁移 0004）：

- **M-02-R1-R1 阶段归属不变量**：create_claim 强制——CHECKOUT 须非空
  order_id；PRE_CHECKOUT 须非空 checkout_session_id 且不得带 order_id，
  违反抛 ValueError（堵「无订单正式锁＝无人可认领的永久阻塞锁」）。
- **M-03-R1-R1 事务约束**：_insert_reservation 实际校验受控事务
  （db.controlled_txn_active），事务外直调抛 RuntimeError 不落库；
  db.immediate() 加 rollback-only 标记：内层异常即使被外层捕获，外层
  退出时整体回滚并抛 RuntimeError，杜绝部分提交。
- **M-07-R1-R1 交接代次确认**：capacity_reservations 加 handover_generation
  （迁移 0004），交接时递增全局代次并 stamp（仅成功交接递增）；
  AdmissionInputs 加 committed_generation；active_reserved_quota 对
  HANDED_OVER 行在「快照代次 >= 交接代次」前继续计数——交接与新观察
  之间宁双计不漏计。
- 返工后测试：pytest **74 passed**（新增 tests/test_rework_r3.py 4 项封顶
  反例）；handcalc 仍 20 例 0 不一致。

## SALES-02 交付说明（开户链：活体同步/凭据预置/自动开户/任务队列）

- 制作方：**Muse 备选制作**。原因与 SALES-01 同：UMIDORI 被并行品牌包
  Rust 构建长期占满（开工 load 25–40），Codex 探针 exec 在 100 秒内未
  完成一条极简指令（无应答退出），为守构建纪律（并发 1、生产优先）
  切换备选；GPT 复审照常执行。
- 新增模块：stalwart_client.py（管理 API 客户端：分页取尽、方法级
  错误抛错、get notFound 判不完整、四类地址占用、建户/配额/删户）、
  credentials.py（Argon2id/PBKDF2 PHC、密码策略、预置存取/取用/销毁）、
  verification.py（恢复邮箱验证：令牌摘要存储/一次性/30 分钟/60 秒
  冷却、Outbox 调度抹除令牌）、orders.py（订单落库与状态迁移原语）、
  provisioning.py（开户 Saga：租约单执行、权威查重、标记接管、
  30s/2m/5m/15m/30m 退避、UNKNOWN 对账、权益单事务落账）、
  committed.py（committed 实算快照：字节与代次同源＋防贴标签审计）。
  inventory.py 的 StalwartInventorySource 改走新客户端收紧；
  claims.py 新增 convert_paid_to_account_claim；迁移 0005 建
  customers/orders/credential_presets/recovery_identities/
  verification_tokens/notification_outbox/mail_accounts/subscriptions/
  entitlement_ledger/provisioning_jobs/provisioning_steps/audit_events。
- 测试：pytest **110 passed**（SALES-01 的 74 全保留＋新增 36：
  test_stalwart_client 9、test_credentials 4、test_verification 6、
  test_provisioning 10、test_committed 4、test_inventory_live 3）；
  handcalc 仍 20 例 0 不一致。仿真器 tests/jmap_emulator.py 按 p0
  实测响应形状复刻并带故障注入（响应丢失/传输失败/被拒/方法错误/
  notFound/配额改写）。
- 活体证据（p0 测试栈，tests/live_evidence.py）：**11/11 PASS**，
  全文存档 suzumail-deploy/research/sales-02-live-evidence-20261202.md。
  SALES-01 延后六项全关：字段映射（账户/别名/列表/列表别名全覆盖）、
  分页完整、方法级错误识别、异常不作空集、配额 20,000,000,000 写读
  一致、权威查重不覆盖；SALES-00 遗留 Argon2id 必测一单已实证
  （PHC 导入＋IMAP 登录＋错密被拒），PBKDF2 回归通过；全链开户后
  committed 快照含 20GB 且代次与交接一致、violations 为空。
- 口径与裁量（本批留痕）：
  1. 主体归属标记：建户 description 写 `suzumail-sales order
     <order_no>`，写结果未知时靠标记＋地址＋本订单记录三重核对接管。
  2. §E 步 7「新账户限流」：社区版无逐账户限流对象，本批落
     mail_accounts.sending_tier='L1' 元数据并核验 roles=User 非管理员；
     冷启动限额的实际执行接线归 SALES-07 风控批（与 §H 字段口径一致）。
  3. 恢复邮箱验证令牌 TTL 30 分钟（契约未单独定值，取 §G 找回令牌
     同级严苛度）；验证邮件经 notification_outbox 交付，真实 SMTP
     投递接线随部署批（调度器接口已定，测试用注入 sender）。
  4. 订单/支付尝试/资金事件表归 SALES-03；本批 orders 只落 §D 主
     状态机骨架与 mark_paid 原语，SALES-03 的通知/查单处理将调用它。
  5. committed 基线（非销售既有账户配额）由运营测量注入快照函数，
     销售账户部分一律实算；基线测量本身随部署批在生产侧落数。
- UI_REVIEW: NOT_APPLICABLE（纯后端批次，契约 §J-X）。
- 与 SALES-03 的衔接点：①cilipay 通知/查单处理函数验签后调
  orders.mark_paid＋enqueue_provisioning（重复通知幂等已备）；
  ②D-08 第 1/5/6 项带新 pid 的活体复核（探针遗留清单）；
  ③payment_attempts/payment_events/refunds 三表在本批未建，归 03；
  ④开通成功通知的真实 SMTP 投递与退信处理随 03/部署批接线。

## SALES-02 R1 返工记录（GPT R1 REJECTED → M-01～M-08 封顶返工）

GPT R1 裁决 SALES02: REJECTED（全文存档 suzumail-deploy/research/
sales02-gpt-verdict-r1-20261202.txt），五项义务关账状态：义务 3
（配额字节）CLOSED、义务 4（committed 真实绑定）CLOSED；义务 1/2/5
经下列返工补齐后送 R2 复审。返工内容（迁移 0006：
credential_presets.expires_at、notification_outbox.token_id、
subscriptions.anchor_jst）：

- M-01（P0）执行权真互斥：领取改为单写事务内状态复核＋条件更新，
  领取者固定 (worker_id, execution_epoch)；步骤记录、主体登记、
  状态迁移、权益落账全部以 epoch＋lease_owner 条件写入，旧执行者
  写入一律被拒（_LostExecution）；远端长操作前续租＋守卫。不声称
  epoch 能撤销已发出的网络请求——远端靠 UNKNOWN＋标记接管收敛。
- M-02（P0）归属链全绑定：建户前与落账事务内两次核对订单类型
  （PURCHASE）/付款状态（PAID）/锁名/容量预留（order_id 由建单同
  事务回填、地址一致、HANDED_OVER 只许已交付本订单账户）/恢复
  身份（同客户、已验证、格式合法、不得等于所购地址本身）。
- M-03（P0）完成原子性：权益落账＋订单 COMPLETED＋任务 SUCCEEDED
  ＋最终步骤记录同一事务提交；入队改单事务 INSERT OR IGNORE＋
  读回（并发重复事件收敛同一 job）；恢复入口先识别已交付状态并
  收敛 SUCCEEDED，不再用首次前置条件误判已完成订单。
- M-04（P1）同步完整性：分页加 queryState 一致性、重复 id、无
  进展、total 对账（get 改 id 集合精确比对）；主体缺 emailAddress
  或别名 domainId 不可解析整轮失败关闭；占用读取的域名映射一律
  现取（refresh），不许长期缓存支撑「地址不存在」结论。
- M-05（P1）凭据生命周期：预置 TTL 48 小时；未付款/已关闭到期
  销毁，已付款＋任务未终结受限保留至 7 天硬顶强制销毁＋告警
  审计；未付款订单取消（orders.cancel_order）同事务销毁预置；
  落账必须检查销毁结果（失败不完成订单）；迟到付款且预置已销毁
  → MANUAL_REVIEW（CREDENTIAL_PRESET_UNAVAILABLE），不恢复旧
  哈希，后续走 SALES-05 重新设密。**口径**：此处「销毁」是逻辑
  清除（状态置 DESTROYED＋phc_hash 置 NULL）；SQLite WAL 与备份
  文件中可能残留旧页，物理擦除靠 WAL checkpoint/备份轮换周期，
  不在本批保证范围内。
- M-06（P1）接管与核验强化：接管只认主账户（kind=account），
  别名/列表占用一律人工；任何配额写入前全量核验主体（id、订单
  标记、主地址、@type=User、roles 白名单恰为 User、credentials
  含 Password 条目），核验不过转人工且零写副作用。
- M-07（P1）Outbox 秘密闭环：outbox 行绑定 token_id；确认成功/
  重签时联动取消旧令牌待发邮件并抹除原文；调度改原子领取
  （PENDING→SENDING 条件更新）防多调度器重复发送；发送前复核
  令牌仍有效，失效即取消＋抹除不发送；SENT/FAILED/CANCELLED
  终态一律抹除令牌原文；投递语义为至少一次。
- M-08（P1）JST 自然月：租期按 Asia/Tokyo 墙钟加月后转 UTC 存
  库，订阅行落 anchor_jst 锚点；GPT 反例（2027-01-31 01:00 JST
  ＋1 月 → 2027-02-28 01:00 JST）与闰年/季度/36 个月均有断言。
- 能力描述纠正（GPT 专项）：committed.snapshot_violations 只核对
  已纳入账户的缺失与配额一致性，**不能证明任意快照总额未被
  篡改**，committed.py docstring 与本文件口径已同步收紧。
- 返工后测试：pytest **141 passed**（110 全保留＋新增
  tests/test_sales02_rework.py 31 项 M-01～M-08 定向反例）；
  handcalc 仍 20 例 0 不一致；活体证据因 provisioning 大改已重跑
  （见 research/sales-02-live-evidence-20261202.md 更新版）。

## SALES-02 R2 复审与 R3 返工记录（GPT R2 REJECTED → 五项封顶残余）

GPT R2 裁决 SALES02: REJECTED（全文存档 research/
sales02-gpt-verdict-r2-20261202.txt，5,973 字）：M-04/M-06/M-08
CLOSED，义务 1（STALWART_LIVE_SYNC）CLOSED、义务 3/4 维持
CLOSED；剩余五项均为已实现机制的定点残余（NEW_MUSTFIX_COUNT: 0，
FIX_SCOPE_FREEZE: APPROVED），R3 逐项关闭（迁移 0007）：

- M-01-R1（P0）实时时钟：run_job/run_due_jobs 新增可注入 clock，
  领取/栅栏/续租/写入/终态一律 tick() 取当前时刻（生产接线传
  utc_now，入口 now 只作领取时刻）；_transition 补 _guard 租约
  有效性检查；凭据取用（take/peek）纳入执行权栅栏事务。反例：
  租约过期后同执行者续租/迁移均被拒；执行中时钟推进过租约 →
  LOST_EXECUTION 停手（未建户、凭据未取用），新执行者接管完成；
  run_due_jobs 逐任务以 tick() 判到期。
- M-02-R1（P0）落账重读订单：_step_record 在事务内重新读取当前
  订单，先做关键字段快照一致性检查（ORDER_SNAPSHOT_DIVERGED），
  再以当前订单跑归属链；首次远端创建前同样重读＋复核。反例：
  开户期间 payment_status 被改为 REFUNDED → 落账以 ORDER_NOT_PAID
  转人工、零权益提交；quota_bytes 被改 → DIVERGED 转人工。
- M-03-R1（P0）入队与终态原子化：enqueue 的订单 PROVISIONING
  回填移入入队事务，且只许从 NOT_STARTED/PROVISIONING 推进（迟到
  重复入队不降级已完成订单）；FAILED/MANUAL_REVIEW 终态＋订单
  状态＋告警审计改走 _terminal 单事务。反例：两处原分界点注入
  异常 → 整体回滚（无孤儿 job、终态不分叉）。
- M-05-R1（P1）清扫原子化：expire_presets 改逐条写事务内重读
  预置/订单/任务当前状态再决策＋销毁＋审计；迁移 0007 为历史行
  补齐 expires_at＝created_at＋48h（代码层对 NULL 亦同口径兜底）。
  语义分层已写明：48 小时＝新导入截止（过期 Saga 拒绝导入），
  48h–7d 仅恢复材料保留，7 天硬顶以 created_at 起算不延长。
- M-07-R1（P1）Outbox 崩溃恢复：迁移 0007 加 claimed_at/claim_id
  领取归属；dispatch 开头回收超 10 分钟的 SENDING（令牌有效退回
  PENDING、失效/不可核验 CANCELLED＋抹除）；一切结果回写以
  claim_id 条件匹配，被取消的行旧调度器写不回、不复活、不重写
  令牌原文；PENDING 的历史验证邮件（token_id 为 NULL）安全清理
  （取消＋抹除，绝不寄出不可核验旧令牌）。
- 返工后测试：pytest **155 passed**（141 全保留＋新增
  tests/test_sales02_rework_r3.py 14 项 R1 残余定向反例）；
  handcalc 仍 20 例 0 不一致；活体证据已随本候选复跑（见
  research/sales-02-live-evidence-20261202.md R3 复跑段）。

## SALES-02 R3 复审与 R4 返工记录（GPT R3 REJECTED → 两项时间边界残余）

GPT R3 裁决 SALES02: REJECTED（全文存档 research/
sales02-gpt-verdict-r3-20261202.txt，4,343 字）：M-02/03/05-R1
CLOSED、义务 2 CLOSED（累计义务 4/5），仅剩两项定点时间边界
残余（NEW_MUSTFIX_COUNT: 0），R4 逐项关闭（无新迁移）：

- M-01-R1-R1（P0）：①_step_create 的最后一道续租栅栏移到
  domain_id_for（可能阻塞的远端查询）之后、create_account 之前；
  ②时钟解析统一 _resolve_tick：显式 clock 优先，显式 now 视为
  主动注入的固定时钟（仅测试/受控回放），两者皆省略时 run_job/
  run_due_jobs 默认真实 UTC 时钟——正式入口不再因省略参数退回
  固定启动时间。反例：域名解析返回前推进时钟过租约 →
  LOST_EXECUTION 且 create_account 零调用；省略时间参数的正式
  入口以真实时钟完整执行（步骤时间戳落在真实当前时刻窗口内）。
- M-07-R1-R1（P1）：dispatch_outbox 改逐封 tick()：每封领取时
  取 claimed_at、sender 前以当前时刻复核令牌有效性、sent_at 以
  发送完成时刻落盘；时钟解析同上（默认真实时钟）。反例：第一
  封发送期间推进时钟 31 分钟 → 第二封令牌过期，CANCELLED＋
  抹除原文，sender 未收到第二封。
- 返工后测试：pytest **158 passed**（155 全保留＋新增
  tests/test_sales02_rework_r4.py 3 项）；handcalc 仍 20 例 0
  不一致；活体证据已随本候选复跑（见 research/
  sales-02-live-evidence-20261202.md R4 复跑段）。

## SALES-02 R4 复审与 R5 返工记录（GPT R4 REJECTED → 两项单点遗漏）

GPT R4 裁决 SALES02: REJECTED（全文存档 research/
sales02-gpt-verdict-r4-20261202.txt，3,431 字）：两项残余主体
修复均通过，各剩一处调用链遗漏（NEW_MUSTFIX_COUNT: 0），R5
定点关闭（无新迁移）：

- M-01-R1-R1-R1（P0）：run_due_jobs 向 run_job 下传时改传已解析
  的 tick（clock=tick），不再传原始 clock——此前默认入口下
  run_job 会按 now=moment 把实时时钟退化为固定时刻。反例：经
  默认 run_due_jobs 入口（省略 now/clock，monkeypatch utc_now
  为可推进时钟）执行，域名解析期间推进 400 秒 →
  LOST_EXECUTION、create_account 零调用。
- M-07-R1-R1-R1（P1）：dispatch_outbox 在调用 sender 前重读当前
  行，复核 status='SENDING'、claim_id 与本次领取一致、claimed_at
  未超领取期限，任一不符直接跳过（不发送、不回写）。反例：领取
  后模拟他人回收重领（claim_id 被替换）→ sender 调用次数 0，
  行状态保持新领取者的 SENDING。
- 返工后测试：pytest **160 passed**（158 全保留＋新增
  tests/test_sales02_rework_r5.py 2 项）；handcalc 仍 20 例 0
  不一致；活体证据已随本候选复跑（见 research/
  sales-02-live-evidence-20261202.md R5 复跑段）。

## SALES-02 关账（GPT R5 签收，2026-12-02）

GPT R5 裁决（全文存档 research/sales02-gpt-verdict-r5-20261202.txt）：
**SALES02: ACCEPTED、SALES02_FINAL_SIGNOFF: APPROVED**——累计
必修 8/8 关闭、五项义务 5/5 CLOSED（活体同步/哈希导入与凭据
生命周期/20GB 配额写读/committed 真实绑定/Saga 幂等与执行权）、
剩余必修 0 项、不开启 R6。批准候选 c5b609b3（pytest 160 passed、
handcalc 20 例 0 不一致、活体 11/11 PASS）。**SALES03_
CONSTRUCTION: AUTHORIZED**（cilipay 订单/支付验签/通知/查单
对账/资金异常处理）；PRODUCTION_RELEASE 与 DEPLOYMENT 仍未
授权，真实商业开放与真金实测另行走门。

## SALES-05 口径（找回全链收口，2026-12-03）

- 账户访问链接的唯一规范构造＝`account_access.build_access_link`：
  令牌只进 URL 片段（`#token=…`），永不进查询串——片段不上送
  服务器、不进访问日志、不经 Referer 外带。生产 sender
  （DEPLOY 批）与一切通知面必须经此构造，不得自拼 `?token=`；
  前端三页（重置/验证/续租）片段优先读令牌、读后即抹地址栏；
  后端 uvicorn.access 装令牌脱敏过滤器作纵深防线。M-08 剩余
  （Caddy 访问日志配置、生产 sender 落地）仍归 DEPLOY 批。
- 改密走 StalwartClient 指针 patch（只换主密码 secret，TOTP
  保全）；改密后撤销步删除全部二级凭据并做一次新密码登录
  验证；撤销失败落 PASSWORD_RESET_REVOCATION_FAILED 审计，
  不静默、不回滚改密。会话撤销原生/补强矩阵与 SMTP 原生限制
  见 research/sales-05-live-evidence-20261203.md。
- 人工解除改密锁的 evidence 必须是 executor_termination_records
  的记录 id（绑定账户＋当前执行者、单次消费）；任意文本无效。
- 无恢复邮箱走 recovery_cases 人工核验案件：VERIFIED 才可
  执行，执行签发普通找回令牌走既有确认链，确认后回填撤销
  结果关案。

## SALES-05 R2 返工（GPT R1 裁决 M-01～M-07，2026-12-03）

- M-01：改密收敛与撤销责任同事务落盘（password_reset_revocations）；
  run_pending_revocations 为重启恢复入口，重跑不依赖明文密码；
  PASSWORD_CHANGED 通知同事务进 Outbox 不漏发。
- M-05：登录核验四分类（SUCCESS/MFA_REQUIRED=402/AUTH_FAILED/
  SERVICE_ERROR，classify_user_login）；撤销 DONE 的唯一标准＝
  二级凭据删除已读回核验，登录核验结果分开记录。
- M-02/M-03/M-04：案件执行单事务原子化（令牌 id 由签发原文摘要
  确定）；批准必须带 evidence_ref；联系邮箱先以未验证身份绑定，
  令牌确认本身构成控制权证明后才标记已验证；回填按 token_id
  精确绑定，撤销未完成停 AWAITING_REVOCATION。
- M-06：终止记录登记必须传入运营核实的 expected_executor，
  事务内复核不符不落记录。
- M-07：SMTP 已建会话撤销由自有 Stalwart 构建补齐——SMTP 会话
  保留 AccessToken，MAIL FROM 时 is_access_token_current 复核
  （crates/smtp），与 IMAP 同语义；活体断言见证据文档 R2 段。
- DEPLOY 硬门追加（GPT R1 第五节）：正式 sender 必须按 Outbox
  kind 路由模板（dispatch_outbox 当前不向 sender 传 kind，
  接线时补齐），PASSWORD_CHANGED 不得误用其他模板。

## SALES-05 R3 返工（GPT R2 裁决残余四项，2026-12-03）

- M-01-R1：撤销责任执行领取（claimed_by/claimed_at 租约 600s）
  ＋代次核验（epoch/generation 不符 → SUPERSEDED，不删不冒报）
  ＋栅栏结算（迟到结果丢弃）＋二级凭据键快照（重跑只删快照内
  键，保护重置后新增凭据）。状态集经 0017 迁移放宽。
- M-03-R1：案件执行只登记候选恢复身份（0017 candidate 列），
  账户正式身份在令牌确认（控制权证明）同一事务才切换；未确认
  路径保留原身份；无 verification_evidence_ref 的历史批准案件
  禁止执行。
- M-04-R1：案件在改密收敛事务内同步进入 AWAITING_REVOCATION；
  责任 DONE 与案件 COMPLETED 同一栅栏结算事务落地；回填绑定
  token_id+account_id+ownership_epoch。
- M-07-R1：queue_message（DATA/BDAT 共同入队点）前加凭据
  复核，事务中途撤销后整封 530 拒绝；活体分阶段证据 8/8
  （BDAT 未在本配置启用，共用同一门，如实登记 SKIP）。

## SALES-05 R4 返工（GPT R3 裁决封顶三项，2026-12-03）

- M-01-R1-R1：撤销责任领取收紧为只许 PENDING/FAILED（删除租约
  过期接管分支）；RUNNING 过期只置 UNKNOWN（迁移 0018 加状态），
  永不由恢复扫描直接接管执行；每次领取生成独立执行身份
  （exec-<uuid>），执行前栅栏复核领取权，快照落盘失败即中止；
  settle 的 executor 改必填、删除无栅栏结算旁路。UNKNOWN 释放
  唯一入口 release_revocation_unknown（REQUEUE/DONE/SUPERSEDED，
  须运营裁决并审计落账）。
- M-04-R1-R1：SUPERSEDED 不再直接置案件 COMPLETED——案件保持
  AWAITING_REVOCATION，待覆盖责任（新代次责任 DONE）在同一
  栅栏结算事务内经 complete_covered_cases_in_txn 关案（result
  记 covered_by_obligation）；无覆盖则案件不关。confirm 案件
  识别改为先按 token_id 查绑定（与身份是否变化无关），同身份
  案件可正常推进；删除 complete_case_for_token 与
  settle_case_after_revocation 两个旧回填函数。
- M-07-R1-R1：SMTP 补丁在 `.queue()` 实际提交前（queue_quotas
  之后）再复核一次凭据时效；受控阻塞点（MTA Hook Stage::Data
  固定延迟 10s）活体证明：入口复核通过后、处理窗口内撤销，
  最终入队被 530 拒绝（DATA 臂 5/5）；BDAT 探测修正为显式
  EHLO 后读宣告，465 端口宣告 CHUNKING，BDAT 分阶段臂实测
  4/4（同窗口撤销同 530 拒绝）。smtp3 镜像回归：R2 臂 9/9、
  R3 臂 8/8。证据：research/sales-05-live-evidence-20261203.md
  R4 段。
- 测试：新增 tests/test_sales05_rework_r4.py 5 项；全量
  372 passed（R3 时点 367＋5），无回归。
- GPT 送审状态：按用户 2026-12-03 亲令暂停一切 GPT 使用，
  R4 送审包已备好（research/sales05-review-r4-package-
  20261203.md），**未发送，挂起待恢复**；本批不取 GPT 签收，
  SALES05 关账以 GPT 恢复后送审裁决为准。

## SALES-05 R5 返工（GPT R4 裁决封顶两项，2026-12-03）

- M-01-R1-R1-R1：UNKNOWN 释放加证据硬门——release_revocation_unknown
  新增 expected_executor（须与失联领取者 claimed_by 一致）、REQUEUE
  须绑定经 record_revocation_termination 登记的终止/隔离记录 id
  （迁移 0019 新表 revocation_termination_records，与改密执行锁的
  executor_termination_records 同构：绑定责任/账户/失联执行者，
  释放同事务消费，未登记/错绑/已消费均拒绝）；DONE 须关联撤销
  范围读回证据引用并落 revocation_release_evidence 消费登记（同
  一引用只许用一次）。释放 detail 改为合并写入 release 子对象，
  原 detail_json（含 secondary_keys 快照）整体保留——REQUEUE 后
  重跑仍只删快照内的键。既有 R3/R4 测试的两处释放调用随新签名
  补齐执行者与证据参数（原断言不变）。
- M-04-R1-R1-R1：complete_covered_cases_in_txn 关案前逐案核验——
  覆盖责任须真实存在、同账户、状态 DONE；案件与自身责任所有权
  代次一致，覆盖责任所有权/凭据代次不低于被覆盖责任且登记不
  早于之；覆盖范围按覆盖责任的实际执行形态判定：无键枚举的
  全量撤销或唯一一次尝试的新鲜全枚举＝全量覆盖，多次尝试后
  的受限重执行＝其冻结快照键集，人工核实 DONE 只能以其落盘
  快照为据。旧范围须为覆盖范围子集才关案，证不了保留
  AWAITING_REVOCATION（GPT 反例 {1,2} 对 {3} 已入测试）。
- 测试：新增 tests/test_sales05_rework_r5.py 16 项；全量
  388 passed（372＋16，本机 venv 与 UMIDORI 隔离容器双环境
  一致），零回归。
