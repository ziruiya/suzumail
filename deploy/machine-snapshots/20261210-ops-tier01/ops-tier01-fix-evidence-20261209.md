# SuzuMail OPS-TIER-01 修复准备批 · 证据与送审方案（2026-12-09 夜 / 12-10 00:0x JST）

执行：Muse 子任务（父级派单「OPS-TIER-01 修复准备批」）。**本批未改任何生产权限**：生产机 Sakura 未登录、未操作；全部实验在 UMIDORI 隔离测试栈完成。生产权限变更状态保持 `OPS_TIER_01_PRODUCTION_PERMISSION_CHANGE: PENDING_REVIEW`，待 Dot 审本方案后另行授权执行。

测试环境：
- 隔离栈：UMIDORI `/root/suzumail-tier01-test/`，镜像 `suzumail/stalwart:1.2.0-sales08r6`（与生产同代 fork 候选），127.0.0.1:19090，独立空数据目录，恢复管理员仅本栈。实验毕容器已删除，脚本与 sales.db 留存于该目录可复跑（`harness.py`、`/tmp/tier_fork*.py` 为会话脚本，关键输出已全文摘录于本文）。
- 对照栈：p0 栈（`stalwartlabs/stalwart:v1.2.0` 原版）与本地镜像 `suzumail/stalwart:1.2.0-suzu.2`（2026-12-01 构建）用于角色种子对照；p0 上临时账户已删除、目录恢复原 6 账户。

---

## 1. 根因（证据级）

### 1.1 sales 代码的 TIER_SYNC 调用（确切对象/字段）

正本：仓库 `sales/backend/sales_api/sending_tier.py`（UMIDORI `/root/suzumail-oneclick-review/sales/backend/` 与 `/root/r3live/app/` 同代代码）。

- 档位标记定义（sending_tier.py:256-257）：`TIER_PERMISSIONS = {"L2": "suzuTierL2", "L3": "suzuTierL3"}`，`EXEMPT_PERMISSION = "suzuTierExempt"`（本同步永不写 Exempt，注释明示 operator-granted）。
- `sync_account_tier()`（TIER_SYNC op，remote_ops claim→plan 落盘→写→读回校验→DONE）：算出目标账户 principal 的完整 `permissions` 对象——`tier_permissions_after(before, target)` 只替换 `enabledPermissions` 中的两个 tier 标记，其余 enabled（含 Exempt）与全部 `disabledPermissions` 逐字保全——然后调用 `client.set_account_permissions(pid, after)`。
- `StalwartClient.set_account_permissions`（stalwart_client.py:427-428）＝ `_account_patch(pid, {"permissions": permissions})`，即 JMAP `x:Account/set`，`update: {<客户 principal id>: {"permissions": {"@type": "Merge", "enabledPermissions": {"suzuTierL3": true, ...}, "disabledPermissions": {...保全}}}}`，调用身份＝ sales 后端环境变量 `SALES_STALWART_API_USER`＝ **salesapi** principal。
- 失败分类：写被拒（StalwartRejected/forbidden）→ op 落 UNKNOWN/FAILED 并停摆，生命周期推进被未决 TIER_SYNC op 挡住（capacity-cleanup-20261209.md §4.1 实证 3 账户中招）。

### 1.2 Stalwart 权限模型的拒授判定点（fork 源码）

正本：fork 源码 `/root/suzumail-oneclick-review/crates/`（生产同代）。

1. 账户 create/update 且 `permissions` 或 `roles` 发生变化时，`crates/jmap/src/registry/mapping/principal.rs` 调 `Server::can_set_permissions(access_token, account)` 校验（validate_account_access / validate 路径，build_set_error 在 principal.rs:513-531 生成错误文案）。
2. `crates/common/src/auth/permissions.rs:100-170` `can_set_permissions`：计算**目标账户更新后的全部有效权限**（目标自身 permissions 对象与其角色权限合并）后调用 `AccessToken::can_grant_permissions(requested)`；其实现（permissions.rs:174-186）只有一行语义：`requested.difference(&self.effective_permissions())`——**调用者必须本人持有目标更新后有效权限集的每一个权限，差集非空即 forbidden，差集逐项列入错误文案**。没有「管理员例外」：Admin 角色类型本身不绕过此检查，起作用的只有调用者有效权限集。
3. 自定义权限定义：`crates/registry/src/schema/enums.rs:2570-2572` `SuzuTierL2=684 / SuzuTierL3=685 / SuzuTierExempt=686`；服务器发送配额执法读此三标记（`crates/common/src/send_quota.rs:152-157`：Exempt 优先，其次 L3、L2，无标记＝L1）。
4. 默认权限分配：`DefaultPermissions::default()`（permissions.rs:263-）按名字前缀分档，`suzuTier*` 不命中任何 user/group 前缀，落入兜底分支只进 **superuser（Admin 角色种子）** 集；User 角色种子永不含 suzu 标记。

### 1.3 生产为何被拒（实证链）

- 生产 salesapi 建号记录为「Admin」（deploy-execution-log-20261206.md G0：`新建账户 salesapi（Admin，销售服务凭据）`），且其建户/配额/凭据/删户/enforcement 禁用等账户更新在生产长期成功——即 salesapi 有效集覆盖 User 角色全部默认权限，唯独缺 suzu 标记。这与判定点 1.2.2 完全吻合：TIER_SYNC 写后目标有效集比 salesapi 有效集多出恰好 `suzuTierL3`（或 L2），forbidden 文案也只点名该权限。
- 角色种子对照实验（本批实测，见 §3.0）：`suzu.2`（2026-12-01）镜像新库种子的 Admin 角色＝435 权限、**不含任何 suzu 权限**；sales08r6 镜像新库种子 Admin 角色＝438 权限、含三 suzu 权限。角色对象是**首次建库时落盘的持久对象，换二进制不自动重种子**。生产库 2026-12-02 由早期二进制建库、其后多次换装 fork 候选——Admin 角色对象极可能仍是早期种子（无 suzu 标记），salesapi 虽挂 Admin 角色，有效集仍缺 suzuTierL2/L3/Exempt。
- 未排除的等效可能（对修复方案无影响，生产执行前读回即可定谳，见 §4 步骤 0）：salesapi 自身 permissions 对象带 disabledPermissions 扣减 suzu 标记；或其登录凭据（ApiKey/AppPassword）带 Disable/Replace 作用域收窄有效集（account.rs:966 对凭据权限同样走 can_grant_permissions）。

### 1.4 生产 forbidden 原文（既有实证，正本引用）

capacity-cleanup-20261209.md §4.1：

> Stalwart 回 `forbidden: You are not authorized to grant permissions: suzuTierL3`——salesapi principal 无权授予 suzuTierL2/L3 自定义权限

本批在测试栈对同一文案做了逐字复现（§3.1）。

**根因一句话：Stalwart 的授予校验要求调用者本人持有目标账户更新后的全部有效权限，而 salesapi 的有效权限集（角色种子＋自身对象）独缺 suzuTierL2/L3 两个自定义标记，故 TIER_SYNC 每次写 tier 标记必被 forbidden 拒授。**

---

## 2. 最小权限方案（送审对象）

### 2.1 方案 A（推荐，账户级单点授予）

由恢复管理员（或等效全权限通道）在生产执行**一次**：

```text
x:Account/set  update: { <salesapi principal id "g">: {
  "permissions": {"@type": "Merge",
                  "enabledPermissions": {"suzuTierL2": true, "suzuTierL3": true}}
}}
```

- 只动 **salesapi 一个账户的 permissions 对象**，新增恰好 **2 个权限**：`suzuTierL2`、`suzuTierL3`——即 TIER_SYNC 业务所需的全部且仅有的标记（sending_tier.py 的 TIER_PERMISSIONS 全集）。
- **不授予** `suzuTierExempt`（运营豁免标记，sales 同步代码永不写它；授予它反而让 salesapi 能给任意账户发无限发送豁免，属业务范围外，负测证明修后仍被拒，§3.3）。
- **不改任何角色对象**（Admin/User 角色零变更，其他同角色账户零波及）；**不改 salesapi 的 roles**（不升不降）；不是 Admin 全权扩张——salesapi 既有权限集一字不动，只补它本来就被业务要求行使、却独缺的两个标记。
- 原理：补齐后 salesapi 有效集 ⊇ 客户账户（User 角色＋任一 tier 标记）的更新后有效集，can_grant_permissions 差集为空，TIER_SYNC 放行；对 Exempt 及其他任何超出集的授予，差集仍非空、继续 forbidden。

### 2.2 备选方案 B（不推荐，仅登记）

给 Admin 角色对象补三 suzu 权限（或仅 L2/L3）：波及**全部** Admin 角色账户（admin 本人账户及未来所有管理员），且 Exempt 若一并补入等于所有管理员可发豁免；范围大于 A，无收益。仅当生产读回证明 salesapi 实际走自定义角色且账户级 Merge 被其角色语义覆盖时才需重议——执行前读回（§4 步骤 0）会先排除此情形。

### 2.3 已知副作用（如实登记）

- salesapi 自身有效集从此含 suzuTierL3 标记：若有人以 salesapi 身份经 SMTP submission 发信，其自身发送档位按 L3 计量（500/日、100/时）。salesapi 是售卖后端 API 身份、从不作发信身份（发信身份是独立的 noreply 账户，不在本方案范围、零变更）；该副作用不产生客户可见行为变化。salesapi 的 JMAP 管理能力、登录方式、凭据均不变。
- 修后 salesapi 对**已带标记**的账户也能正常做 permissions 更新（含降档清标记、enforcement 禁用叠加）——修复前它连「移除标记」都会被同一校验拒绝（§3.1 附带实证），这是修复的应有之义。

---

## 3. 测试栈实证（sales08r6 隔离栈，2026-12-09 夜）

栈内对象：domain `tier01.local`(b)；`salesapi`(b，roles={"@type":"Admin"})；`cust01`(c，roles={"@type":"User"})。为模拟生产状态，先以恢复管理员把 Admin 角色 d 的三 suzu 权限摘除（435 权限、suzu=[]，与 suzu.2 早期种子逐项同构），其余与生产同构（salesapi 挂 Admin 角色、客户挂 User 角色）。

### 3.0 前置对照（新库种子）

| 镜像 | Admin 角色权限数 | 含 suzu 标记 |
|---|---|---|
| suzumail/stalwart:1.2.0-suzu.2（2026-12-01） | 435 | 无 |
| suzumail/stalwart:1.2.0-sales08r6（新库） | 438 | suzuTierL2/L3/Exempt 全有 |
| sales08r6＋摘除模拟（＝生产模拟态） | 435 | 无 |

原版 p0 栈另测：原版 Stalwart 根本不认识 suzuTier* 键（admin 写入回 `invalidPatch: Invalid key for object property permissions/enabledPermissions`）——该问题只存在于 fork 权限集，修复也只能在 fork 语义内做。

### 3.1 复现（生产模拟态，salesapi 身份）

```text
CLEAN-CUST（恢复管理员重置 cust01 permissions={"@type":"Inherit"}） => updated
REPRO-CLEAN-L3: x:Account/set update {c: {permissions: {Merge, enabled:{suzuTierL3:true}}}} 以 salesapi 调用
  => {"notUpdated": {"c": {"type": "forbidden",
      "description": "You are not authorized to grant permissions: suzuTierL3"}}}
GETPERMS c => {"@type": "Inherit"}        ← 远端保持 L1，与生产症状一致
```

附带实证（同一校验的另一面）：cust01 预先带 suzuTierL2 时，salesapi 连把它**降回 L1**（移除标记）也被拒：`forbidden: You are not authorized to grant permissions: suzuTierL2`——因为校验对象是更新后完整有效集与既有对象的合并校验路径，缺标记的调用者对带标记账户的 permissions 对象整体失去写权。此点说明该缺口还会挡未来一切「已晋级账户的权限类维护」。

### 3.2 修复应用与正向链（JMAP 层）

```text
FIX-SALESAPI（恢复管理员对 salesapi 执行方案 A） => updated
GETPERMS-SALESAPI b => {"@type":"Merge","enabledPermissions":{"suzuTierL2":true,"suzuTierL3":true},"disabledPermissions":{}}
GRANT-L2（salesapi） => updated； GETPERMS c => enabled {"suzuTierL2": true}
GRANT-L3（salesapi） => updated； GETPERMS c => enabled {"suzuTierL3": true}（L2 标记按同步语义被替换）
DEMOTE-L1（salesapi 清空标记） => updated； GETPERMS c => enabled {}
```

### 3.3 越权负测（修后，salesapi 身份）——方案外权限仍被拒 ✔

```text
NEG-EXEMPT: 给 cust01 授 suzuTierExempt
  => {"notUpdated": {"c": {"type": "forbidden",
      "description": "You are not authorized to grant permissions: suzuTierExempt"}}}
NEG-SELF-EXEMPT: salesapi 给自己加 suzuTierExempt
  => {"notUpdated": {"b": {"type": "forbidden", ... "suzuTierExempt"}}}；salesapi 对象保持仅 L2/L3
```

### 3.4 TIER_SYNC 全链（真实 sales 代码，sync_account_tier）

容器内以 oneclick-review 正本代码＋真实 StalwartClient（salesapi 凭据）对隔离栈运行 `sending_tier.sync_account_tier`，sales.db 中账户 `acct-tier01`（principal c，account_kind=COMMERCIAL）：

```text
SYNC L2 => APPLIED
REMOTE AFTER L2: {"@type":"Merge","enabledPermissions":{"suzuTierL2":true},"disabledPermissions":{"emailSend":true}}
SYNC L3 => APPLIED
REMOTE AFTER L3: {"@type":"Merge","enabledPermissions":{"suzuTierL3":true},"disabledPermissions":{"emailSend":true}}
TIER_OF_REMOTE: L3
account_remote_ops: ("TIER_SYNC","DONE","TIER_SYNC:acct-tier01:L2:791790719052"),
                    ("TIER_SYNC","DONE","TIER_SYNC:acct-tier01:L3:c27475dc6d72")
```

授予→同步→远端读回 L3 生效全链通过；同步前后 `disabledPermissions {emailSend:true}`（此前 enforcement 回归步所加）逐字保全，证明 tier 同步不冲掉既有限制。服务器侧档位解析以 send_quota.rs 标记语义为准（L3＝500/日、100/时，冻结表），账户 permissions 读回即执法依据（SALES-08 R3 已有同口径 SMTP 实发矩阵证据，本批不重复 500 封实发）。

### 3.5 既有职责回归（修后，salesapi 身份）——全部通过

```text
REG-CREATE  建户 reg01 => created id d
REG-QUOTA   改配额 2GB→3GB => updated
REG-ENFORCE-DISABLE  对 cust01 叠加 disabledPermissions {emailSend:true} => updated，读回保全
REG-DELETE  删 reg01 => destroyed [d]
```

---

## 4. 生产执行手順（就绪，待 Dot 授权后执行；本批未执行）

前置：gate 保持 test；执行窗口内 sales-worker 可短停（防 TIER_SYNC 并发重试），或直接在线执行（单次原子 set，无并发写 salesapi 对象者）。

0. **执行前读回定谳**（只读）：以 salesapi 管理通道（或恢复管理员临时通道）读回生产 salesapi principal（id g）完整对象：roles、permissions（含 disabledPermissions）、凭据类型与各凭据 permissions 作用域；并读回 Admin 角色对象 enabledPermissions 是否含 suzu 三标记。目的：确认缺口形态与 §1.3 一致（预期：有效集独缺 suzu*）。若读回显示 salesapi 已持有 L2/L3 却仍被拒（与预期矛盾），**停手回报**，不执行步骤 2。
1. **备份**：把 salesapi 与 Admin 角色对象的完整 JSON 读回存入 Sakura `/root/muse-backups-<YYYYMMDD>-ops-tier01/`，同置本方案文件副本。
2. **变更**（恢复管理员或主人批准的临时全权限通道执行，salesapi 不能自授——负测 §3.3 同理，自授 Exempt 被拒，自授 L2/L3 在修前同样被 can_grant 拒于自身有效集之外，必须外部授予）：对 principal g 执行 §2.1 的方案 A 单次 `x:Account/set`（Merge，仅 enabledPermissions 两键）。验收响应 `updated: {g: null}`；遇 notUpdated 立即停手并按 §5 回滚评估（未生效即无状态变化）。
3. **生效读回**：读回 g 的 permissions 对象逐字核对（Merge、enabled 恰为 {suzuTierL2,suzuTierL3}、disabled 与变更前一致、roles 未变）。
4. **生产活体验收**（受控测试账户，正本裁决 §四关闭条件口径）：用一个生产测试账户走 salesapi 身份 TIER_SYNC：L1→L2 同步 APPLIED＋远端读回 L2；L2→L3 同步 APPLIED＋远端读回 L3；再同步回目标档位。确认无新 TIER_SYNC op 停摆；对既有卡死 op 按 remote_ops 既有裁决路径（证据门＋resolve_remote_op）逐个收敛，不裸改状态。
5. **回归抽查**：salesapi 通道建一个一次性探针账户→改配额→销毁（沿用 G8-E02 既有探针规程），确认既有职责不退化；noreply/scanner/user/admin 四账户对象读回与变更前一致（本变更不应触碰它们）。

## 5. 回滚手順（就绪）

单步原子回滚，任一时刻可执行：

```text
x:Account/set  update: { g: { "permissions": <步骤 1 备份的 salesapi 原 permissions 对象原文> } }
```

（预期原对象为 `{"@type":"Inherit"}` 或既有 Merge 对象，原文回写即恢复。）回滚后读回逐字比对备份；回滚副作用仅为 TIER_SYNC 恢复修前被拒状态（已知症状），不影响任何已落远端标记的客户账户（其标记由客户自身对象承载，与 salesapi 对象无关）、不影响订单/资金/权益台账。无需重启任何容器（permissions 对象变更即时生效，salesapi 下一次请求即用新有效集；其既有会话如被缓存，重启 sales 容器一次即可强制刷新——执行时以步骤 4 的实测为准）。

## 6. 影响面评估

| 对象 | 波及 |
|---|---|
| salesapi（g） | permissions 对象 +2 标记；自身发送档位名义变 L3（§2.3，非发信身份，无客户可见变化）；管理能力对其余权限零增减（负测：Exempt 仍拒） |
| 客户账户（现存 0 个销售账户；服务账户 admin/noreply/scanner/user） | **零直接变更**——不写任何其他 principal；仅此后 TIER_SYNC 可正常把应得档位写到目标客户 |
| 角色对象（Admin/User 等） | 零变更（方案 A 不动角色；方案 B 已弃） |
| Stalwart 服务/容器 | 无重启、无配置变更、无镜像变更；单次 JMAP set |
| sales 后端代码/DB | 零代码变更、零迁移；卡死 TIER_SYNC op 按既有裁决路径收敛（属 OPS-TIER-01 关闭验收范围，单独留痕） |
| 资金/订单/权益台账 | 零触碰 |
| 安全面 | 新增能力严格限于「给账户写 L2/L3 两个发送档位标记」；豁免标记、角色授予、其他账户对象写入面均未扩大（§3.3 负测实证）。salesapi 凭据泄露时的增量风险：攻击者可把任一账户发送档位提到 L3（500/日）——与修前其已有的建户/改配额/禁用/删户能力相比属同级增量，且档位提升本身受 sales 台账闸门之外的服务器硬表封顶（L3 即最高档） |

## 7. 状态块（送审）

```text
OPS_TIER_01_ROOT_CAUSE: CONFIRMED_EVIDENCED (caller-must-hold-all-effective-permissions check, crates/common/src/auth/permissions.rs can_grant_permissions; salesapi effective set lacks suzuTierL2/L3)
OPS_TIER_01_FORBIDDEN_VERBATIM_REPRODUCED: PASS ("You are not authorized to grant permissions: suzuTierL3")
OPS_TIER_01_FIX_PLAN: ACCOUNT_LEVEL_MERGE_GRANT_L2_L3_TO_SALESAPI_ONLY
OPS_TIER_01_SUPERADMIN_ESCALATION: NOT_USED
OPS_TIER_01_EXEMPT_GRANT: NOT_INCLUDED (negative test: still forbidden after fix)
OPS_TIER_01_TESTSTACK_TIER_SYNC_CHAIN: PASS (L2 APPLIED, L3 APPLIED, ops DONE, remote readback L3, disabledPermissions preserved)
OPS_TIER_01_REGRESSION_SALESAPI_DUTIES: PASS (create/quota/enforce-disable/delete)
OPS_TIER_01_PRODUCTION_PERMISSION_CHANGE: PENDING_REVIEW (not executed; runbook + rollback ready in this file §4/§5)
OPS_TIER_01_PRODUCTION_PRECHECK_READBACK: REQUIRED_AT_EXECUTION (§4 step 0)
```

MARKER: SUZUMAIL-OPS-TIER01-FIX-EVIDENCE-20261209
