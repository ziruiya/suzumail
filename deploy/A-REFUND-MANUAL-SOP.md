# 契约附件 A-REFUND：生产退款人工流程 SOP

- 归属：SUZUMAIL-SALES-V1.0 契约附件（DEPLOY 的 G0 门要求入档，2026-12-06 备包落成）。
- **R2 修订（2026-12-06，DEPLOY R1 裁决 D-M05）**：①金额不一致改走 MANUAL_REVIEW 裁决对账（§4）；②演练与真实资金隔离（§6）；③引用纠正与部分退款状态语义与 SALES-03/07 已签收代码逐字对齐（§5、§7）。本修订只改附件、不动任何已签收代码。
- 依据事实：cilipay 讯虎（xunhupay）通道**无 API 退款**——2026-12-03 D-08 活体实证：act=refund 回 code=-1「退款失败：当前支付通道不支持API退款」，为插件未实现、非参数/权限问题（正本 research/sales-d08-live-20261203.md）。用户 2026-12-03 已裁决生产退款走人工流程口径。
- 适用范围：pid=1003（SuzuMail）全部订单的退款执行。系统内退款**裁决与台账**仍走已签收的销售后端逻辑（SALES-03/07：四类必退、审核/执行两步、退款台账 refunds 为资金事实）；本附件只规定「执行」环节因通道无 API 而改走人工的部分。

## 1. 触发与裁决（系统内，不变）

1. 必退四情形（未开通／重复收款／服务方责任／法定情形）与无理由不退政策按契约原文执行，不因人工执行而放宽或收紧。
2. 退款在销售后端完成审核（PENDING_REVIEW→批准）后进入待执行；迟到付款自动登记的退款台账同路径。
3. 进入人工/退款审核时系统已按 telegram-notify-spec 发 **E3** 通知（订单号＋下一步动作）到运营者 Telegram（@suzucs_bot，chat 920975214）——DEPLOY S7 启用后生效；启用前以管理面台账为唯一工作面。

## 2. 人工执行步骤（运营者）

1. **核对**：在销售管理面打开该退款行，核对订单号、原始支付 trade_no（网关交易号，查单一律以 trade_no 为准）、金额（整数分）、通道（1=支付宝／2=微信）。
2. **通道侧退款**：登录讯虎通道商户后台（网关 api.mac169.com 对应商户控制台），按原始 trade_no 发起原路退款；金额不得超过原始实付（部分退款按批准金额）。此步在系统外执行，**禁止**用个人转账、现金或新收款码替代原路退款。
3. **取证**：保存通道后台退款成功凭证（截图或流水号），记下通道侧退款流水号与完成时间。
4. **回写台账**：在销售管理面把该退款行落定为已执行：填通道侧流水号（外部引用）、executed_at、执行人；系统据此把**该退款行**置 `refunds.refund_status='SUCCEEDED'`，订单侧状态按 §7 的代码定义联动（全额退完与部分退款的联动规则不同，不许在本附件另设口径）。回写必须在通道侧退款成功之后，不许先记后退。
5. **通知**：台账落定触发 **E4** 退款完成通知（部分退款注明部分金额）。同时按订单留的恢复邮箱给用户发一封退款完成告知（经正式 sender、kind 路由模板）。

## 3. 时限

- 必退四情形：审核通过后 **3 个工作日内**完成通道侧退款与台账落定。
- 迟到付款的重复收款退款：登记后 **3 个工作日内**同上。
- 超时未执行：台账保持待执行并在每日资金汇总中显形；运营者须在 E3 通知线程说明原因，不许静默积压。

## 4. 异常处置

- 通道后台退款失败/被拒：不重复盲试；在台账记失败原因与凭证，转人工复核（MANUAL_REVIEW），经 E3 通道报告运营者裁决（换通道口径须用户本人批准）。
- 通道侧已退但台账回写失败：以通道流水为准补记，补记时双人字段（执行人＋凭证引用）必填，禁止无凭证落定。
- 金额不一致（通道实退≠批准金额）：**立即转 MANUAL_REVIEW，不得按实际金额直接覆盖落定**。原批准金额、退款行与原始支付事实一律冻结不动；差异经人工裁决（REFUND_ADJUDICATED，结局 CONFIRMED_REFUNDED／CONFIRMED_NOT_REFUNDED／STILL_UNKNOWN）完成对账后，才按裁决结果落定。裁决前该退款行保持 MANUAL_REVIEW 并继续占用退款额度（占用集合见 §7）。

## 5. 留痕与对账

- 每笔人工退款的完整链：系统退款行（裁决记录）＋通道流水号＋凭证引用＋executed_at＋执行人＋E4 通知，四者齐备才算关单。
- 每日资金汇总（含实际退款分列，SALES-03 既有口径）与通道后台流水每月对账一次；不一致先挂 MANUAL_REVIEW 查清，不许直接改账。
- 本 SOP 不改变任何系统内原子性/裁决规则。**引用纠正（D-M05③）**：SALES-08 签收的 REFUND_COMMIT_FACT_ATOMIC_ASSERTION 针对的是**发信额度的扣减与返还**，不是支付资金退款的原子性；本 SOP 及任何部署文件不得引它作支付退款原子性的依据。支付退款的系统内原子性与状态规则以 SALES-03/07 已签收代码为唯一依据（见 §7）。

## 6. 演练要求（DEPLOY J-02 内）——与真实资金严格隔离（D-M05②）

上线真金复测时，退款腿按本 SOP 演练流程走查（台账登记→通道侧处理路径确认→回写字段核对），是否真退该测试单按用户当日裁决。**未真实退款时：不得在生产账本中把退款行落定为 SUCCEEDED、不得发出冒充真实退款完成的 E4 通知、不得在任何记录中把演练写成退款完成**；演练记录统一标注「**演练完成、真实退款未执行**」。默认比照 2026-12-03 口径：测试单免退款结案，同样按此标注归档。

## 7. 状态语义对齐（与 SALES-03/07 已签收代码逐字一致，D-M05③）

本附件涉及的状态名与联动规则全部沿用销售后端已签收代码（sales/backend/sales_api/payments.py）的定义，本附件不另设语义：

- 退款行状态 `refunds.refund_status` ∈ {PENDING_REVIEW, APPROVED, EXECUTING, MANUAL_REVIEW, SUCCEEDED, FAILED, REJECTED}。占用退款额度的状态集合＝{PENDING_REVIEW, APPROVED, EXECUTING, MANUAL_REVIEW, SUCCEEDED}（网关明确失败 FAILED 与政策拒绝 REJECTED 不占用）；累计退款绝不超过该笔收款金额。
- 某退款行落定 SUCCEEDED 后，订单联动按累计已成功退款额判定：累计 ≥ 订单金额 → `orders.payment_status='REFUNDED'`、`orders.refund_status='REFUNDED'`、`orders.order_status='REFUNDED'`；累计 < 订单金额（部分退款）→ `orders.payment_status='PARTIALLY_REFUNDED'`，`orders.refund_status` 在仍有 ENTITLEMENT 类未终结退款行（PENDING_REVIEW／APPROVED／EXECUTING）时为 'PENDING'、否则为 'REFUNDED'。
- E4 通知以**单笔退款单**为身份在该行落定 SUCCEEDED 时发出，金额＝本笔实退金额，partial 标记＝本笔落定后订单是否尚未全额退完；逐笔落定逐笔通知。
- MANUAL_REVIEW 的裁决结局只有三种：CONFIRMED_REFUNDED／CONFIRMED_NOT_REFUNDED／STILL_UNKNOWN（审计事件 REFUND_ADJUDICATED）；STILL_UNKNOWN 保持 MANUAL_REVIEW、禁止重新执行。
