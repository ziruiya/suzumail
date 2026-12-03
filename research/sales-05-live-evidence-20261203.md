# SALES-05 活体证据：改密后会话撤销实证（2026-12-03）

环境：UMIDORI p0 测试栈（真实 Stalwart v1.2.0），脚本
`sales/backend/tests/live_evidence_sales05.py`，走销售侧真实代码
路径（StalwartClient 指针 patch 改密 + 二级凭据撤销 + 登录验证）。
正式运行结果：**20 PASS / 1 LIMIT / 0 FAIL**，收尾 p0 账户集恢复
基线 {admin, aux, loadtest, scanner}。

## §G 六项实证矩阵

| # | 契约要求 | 结论 | 证据 |
|---|---------|------|------|
| 1 | 旧密码不能登录 | ✅ 原生即时 | 改密后旧密码 IMAP 登录被拒 |
| 2 | 旧 Webmail/JMAP 会话失效 | ✅ 原生即时 | 改密前签发的 OAuth access token 改密后立即 401（令牌内嵌 credential_version＝主密码 secret 哈希，校验路径比对） |
| 3 | 访问/刷新令牌与应用密码按策略撤销 | ✅ 原生＋销售侧补强 | refresh token 改密后 invalid_grant；应用密码由销售侧撤销步显式删除（指针置 null），删除后新登录被拒、其已建 IMAP 会话被撤销 |
| 4 | 已建立 IMAP/SMTP 连接终止或失效 | ⚠️ IMAP ✅ / SMTP 原生限制 | IMAP：主密码会话改密后下一命令即 BYE「Account access changed」；应用密码会话在其凭据删除后失效。SMTP：已建会话在凭据删除后仍可发信——SMTP 栈无会话复核机制（源码无 assert_session_access 引用），**无等效实现，如实登记为原生限制**；风险界定：新连接凭据删除后即时被拒，已建提交会话短命 |
| 5 | 新密码可登录 | ✅ | 无 TOTP 账户 verify_user_login 成功；TOTP 账户以新密码＋TOTP 设备流登录成功 |
| 6 | 邮件数据不变 | ✅ | 改密前后 INBOX 计数 1→1 |

## 关键机制结论（探针 12 轮 + 源码定论）

- **改密必须用指针 patch**（`credentials/<key>/secret`）：整对象写
  credentials 是整图替换——会删掉应用密码、抹掉 TOTP（现行旧实现
  的真实行为，本批已修）。掩码 secret「****」整对象写入被服务器
  拒绝。指针 patch 只换主密码 secret，TOTP 与通行密钥结构保全；
  改密后设备流「新密码＋原 TOTP」登录成功实证保全。
- OAuth 令牌失效是校验路径驱动的即时失效（access token 校验时
  比对 credential_version）；已建 IMAP 会话的撤销是缓存刷新驱动
  的最终一致（实测改密后即时或紧随其后即失效）。
- TOTP 账户的主密码不能用于 IMAP 登录是协议设计（IMAP 登录不
  传 mfa_token，带 TOTP 的主密码校验必 MissingMfaToken）——
  TOTP 账户的密码正确性验证走 Web 表单/设备流，不走 IMAP。
- Bulwark（Webmail）会话依附 JMAP/OAuth 令牌面，令牌即时失效
  即覆盖其会话面；未单独做 Bulwark HTTP 会话实测（登记）。

## 探针阶段附带发现（如实记录）

- totp_rs 对 TOTP 密钥有最低长度要求：10 字节测试密钥在所有
  URL 格式下校验失败，20 字节 RFC 向量密钥立即通过。探针早期
  多轮「新密码登录失败」实为此项与 MFA 混杂，非 patch 损坏。
- p0 防爆破按源 IP 持久封禁：探针的多次失败登录把宿主机网关
  IP 封禁（容器重启不清），与 2026-12-02 生产事故同机制；
  活体脚本因此改在 p0 容器网络内执行。生产运维含义已在
  2026-12-02 热修中处理（clientIpSource 口径），此处仅登记。
- 动态 OAuth 客户端注册端点 POST /auth/register；登录批准
  端点为 POST /api/auth（管理 API 前缀），LoginResponse 以
  JSON type 字段表达结果（verified/mfaRequired/failure），
  HTTP 200 不等于成功。

---

## R2 段（2026-12-03，GPT R1 裁决 M-07 关闭实证）

环境：自有构建 Stalwart（社区 feature 集 rocks+sqlite，含
crates/smtp M-07 补丁，镜像 suzumail/stalwart:1.2.0-suzu-smtp1）
一次性栈 suzumail-p0smtp（全新存储——社区构建依法不能打开
SEL 版创建的存储，故同版新建；域由脚本自建）。脚本：
tests/live_evidence_sales05_smtp.py（栈内网络运行）。

结果：**9 PASS / 0 FAIL**

| 断言 | 结果 |
|---|---|
| A 改密前应用密码 SMTP 会话可发信 | PASS |
| A 销售路径撤销二级凭据（removed=1） | PASS |
| A 已建会话保持连接、撤销后提交被拒 | PASS（即时，530 5.7.0 "Authentication credentials have changed or been revoked"——补丁原文） |
| A 已撤销应用密码新登录被拒 | PASS |
| A 新主密码新登录可发信 | PASS |
| 未认证入站 MX 投递不受影响 | PASS |
| B 改密前主密码 SMTP 会话可发信 | PASS |
| B 已建会话保持连接、改密后提交被拒 | PASS（即时，530 同上） |
| 证据账户清理无残留 | PASS |

对照基线：未补丁的上游 v1.2.0（p0/SEL 栈）同一场景下已建
SMTP 会话在凭据删除后仍可发信（R1 段探针 12 实证）——补丁
前后差异成立，M-07 关闭断言（旧会话拒、新凭据通、他域/入站
不受影响、已接受邮件不追回）全部满足。

注：§G 六项证据（R1 段）取自 p0/SEL 栈；本 R2 段取自补丁
社区构建栈，两者环境差异如实标注。Bulwark HTTP 会话与通行
密钥活体检查仍按既定口径留部署/联合验收台账。

---

## R3 段（2026-12-03，GPT R2 裁决 M-07-R1 关闭实证）

环境：自有构建 Stalwart（镜像 suzumail/stalwart:1.2.0-suzu-smtp2
＝R2 补丁＋queue_message 入队前复核），一次性栈 suzumail-p0smtp
（全新存储）。脚本：tests/live_evidence_sales05_midtx.py
（原始 SMTP 分阶段对话，断言具体拒绝码与文案）。

结果：**8 PASS / 0 FAIL**（另 BDAT 臂 SKIP，见下）

| 断言 | 结果 |
|---|---|
| EHLO / 应用密码 AUTH | PASS（250 / 235） |
| 撤销前 MAIL FROM / RCPT TO | PASS（均 250） |
| 事务中途销售路径改密＋撤销二级凭据（removed=1） | PASS |
| 撤销后 DATA 整封提交 | PASS——以 **530 5.7.0 "Authentication credentials have changed or been revoked"** 拒绝（补丁原文，断言码＋文案，非任意异常） |
| 对照：新密码完整事务正常入队 | PASS（250） |
| 证据账户清理无残留 | PASS |

BDAT 说明：本配置未宣告 CHUNKING，BDAT 臂 SKIP。补丁的复核
点位于 DATA 与 BDAT 共用的唯一入队函数 queue_message
（session.rs 两处调用），BDAT 启用时同一硬门生效；本轮未为
未启用路径单独造证据，如实登记。

回归：R2 段 SMTP 臂脚本在 smtp2 镜像复跑 **9 PASS / 0 FAIL**。

## R4 段（2026-12-03，GPT R3 裁决 M-07-R1-R1 关闭实证）

环境：自有构建 Stalwart（镜像 suzumail/stalwart:1.2.0-suzu-smtp3
＝R3 补丁＋在 `.queue()` 实际提交前、queue_quotas 之后再复核
一次），一次性栈 suzumail-p0smtp（全新存储）。

### 最终入队前复核（处理窗口内撤销）——DATA 臂

受控阻塞点：x:MtaHook（Stage::Data，url=http://hookserver:8901/，
timeout 30000ms，对象创建后经 x:MtaHook/get 读回核验 stages=
{"data": true}；hookserver 固定延迟 10s 回 accept；对象生效需
重启 stalwart 加载，重启后对照组实测延迟 10.1s 证实生效）。
脚本：tests/live_evidence_sales05_window.py

结果：**5 PASS / 0 FAIL**

| 断言 | 结果 |
|---|---|
| 对照组：hook 阻塞 10s 但不撤销 → 正常入队 | PASS（250，elapsed=10.1s） |
| 实验组：发送进入 hook 窗口后（3s 时）销售路径改密＋撤销二级凭据 | PASS（removed=1） |
| hook 释放后、实际入队前复核拒绝整封 | PASS——**530 5.7.0 "Authentication credentials have changed or been revoked, please re-authenticate."**（最终入队复核补丁原文） |
| BDAT 探测（显式 EHLO 后读 esmtp_features） | PASS——465 端口宣告 chunking，BDAT 臂必须执行（见下） |
| 证据账户清理无残留 | PASS |

### BDAT 分阶段臂

脚本：tests/live_evidence_sales05_bdat.py（原始套接字 BDAT
<size> LAST 分块，同 hook 窗口口径）。

结果：**4 PASS / 0 FAIL**

| 断言 | 结果 |
|---|---|
| 对照组：BDAT 被 hook 延迟后正常入队 | PASS（250 "2.0.0 Message queued"，elapsed=10.0s） |
| 窗口内撤销执行 | PASS（removed=1） |
| BDAT 最终入队前复核拒绝 | PASS——530 5.7.0（同补丁原文） |
| 证据账户清理无残留 | PASS |

注：midtx 脚本所用端口未宣告 CHUNKING（其 BDAT 臂 SKIP），
465 端口宣告 CHUNKING——BDAT 实证以 465 端口本臂为准，GPT R3
对旧探测方式（未显式 EHLO）的修正要求已落实。

### 回归（smtp3 镜像，hook 已删除并重启卸载后复跑）

- R2 段 SMTP 臂（live_evidence_sales05_smtp.py）：**9 PASS / 0 FAIL**
- R3 段事务中途臂（live_evidence_sales05_midtx.py）：**8 PASS / 0 FAIL**
