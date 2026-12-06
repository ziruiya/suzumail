# SuzuMail SALES-DEPLOY — Authorization Request Package (2026-12-06)

**Request.** Independent review of the deployment plan, candidate binding, and go-live gate evidence for the SuzuMail sales station, and a formal decision on **DEPLOYMENT / PRODUCTION_RELEASE** authorization to execute the frozen runbook (research/deploy-switch-runbook-20261203.md, steps G0→S8) as written.

**Scope discipline.** This package is preparation only. No production change has been made for DEPLOY: Sakura was touched read-only only (resource/container/listener readbacks, one in-container `sha256sum`), no DNS record was added, no container was restarted, no config was written. `DEPLOYMENT: NOT_AUTHORIZED` / `PRODUCTION_RELEASE: NOT_AUTHORIZED` remain in force until your verdict.

**Prerequisites (all closed).** SALES-01…08 batch sign-offs COMPLETE (final: SALES08_BATCH_SIGNOFF: APPROVED, MARKER SUZUMAIL-SALES08-R6-FINAL-VERDICT-20261206); BRAND sign-off APPROVED and deployed; U-10 executed on the "same entity as uid 1001" basis (D-08 record). Contract SUZUMAIL-SALES-V1.0 names SALES-DEPLOY as a separately released phase — this package is that release request.

---

## 1. Candidate binding (SERVER_CANDIDATE_REBINDING — complete)

### 1.1 Server (Stalwart) — switch target

| | Identity |
|---|---|
| Production now (read back 2026-12-06) | image `suzumail/stalwart:1.2.0-suzu.2`, image id `sha256:0d78c3eea50a84a99d0d7fc51491afefdd067fc0d9ac9bd705c9fed5e5e4177d`, binary sha256 `91e7abb4682074cb96f1d2411072782df7285b6f4316a88b9c90382c227def70` (in-container readback), compose env `CANDIDATE_IMAGE=suzumail/stalwart:1.2.0-suzu.2` |
| **DEPLOY candidate** | image `suzumail/stalwart:1.2.0-sales08r6`, image id `sha256:35eda33c8e5937515c174a1c0350352cc4f8b71d8c4b6026d04b269e3092ad08`, binary sha256 `04c7a7c39d425c4a1dbd3ce00ea33b09dbaf7a7c8d3024f6b963322c518e044a` (re-verified inside the running candidate during §2 test) |
| Code / evidence | code `53b9591fad24e38e7759eea150bf898a77304e2a`, evidence `ab95f074`, final package HEAD `2cb3f527` |

Patch lineage embodied in the candidate (single chain, no cherry-picking at deploy time): brand suzu.2 base → SALES-05 built-SMTP-session revocation (smtp3 lineage) → SALES-06 authentication.rs credential-expiry enforcement (sales06r3) → SALES-08 send_quota tier enforcement + refund/commit atomicity (sales08r2→r6, each step FROM the previous image with only `/usr/local/bin/stalwart` replaced). The full SALES-08 live matrix (tier boundaries, lifecycle states, refund races) was executed against this exact image lineage and signed in R6; the edition-stamp test in §2 ran against the final image itself.

Switch mechanics (frozen): production compose already carries the candidate mechanism (`deploy/candidate/build-candidate.sh`, `.env` `CANDIDATE_IMAGE`, `upgrade.sh`). DEPLOY transfers the bound image to Sakura, sets `CANDIDATE_IMAGE=suzumail/stalwart:1.2.0-sales08r6`, and loads it via `upgrade.sh`; image id + binary sha256 are re-read on Sakura before load and must match the table above exactly, else the step stops.

### 1.2 Webmail / WebAdmin — unchanged by the server switch

| Component | Current production identity (read back 2026-12-06) | DEPLOY treatment |
|---|---|---|
| Bulwark | `suzumail/bulwark:1.22.1-suzu.3`, image id `sha256:fea44f6874c142879deb4fb1ea71facac2431f95a6b0f05934d82b89f3023bd7` | Binary unchanged; only its public entry moves mail→login (runbook S3) |
| WebAdmin | `webui-suzumail-20261203-iconfix.zip`, sha256 `a2bcea253bb8a81561426867ed9ce2ce9447c7580ff10fedd7885b6eceb50a24` (host file readback) | Unchanged |

### 1.3 Sales application — code-bound, image built at S2

No production sales image exists yet (all live stacks ran the app on `python:3.12-slim` directly). Binding is therefore at code level: repo commit `53b9591f` (final package HEAD `2cb3f527`), the exact tree that passed 576×2 pytest and the SALES-08 joint acceptance. Runbook S2 builds `suzumail/sales` from this tree (base `python:3.12-slim`, repo `sales/` layout as in every live stack) on the build host, transfers it to Sakura, and records the resulting image id in the DEPLOY execution record **before** any traffic step (S3+). If the built image id cannot be recorded, S2 does not pass.

---

## 2. Edition / version-stamp compatibility (DEPLOY_BLOCKER — evidence attached, requesting closure)

**Test (2026-12-06, executed for this package).** The latest QUALIFIED production backup snapshot (restic, snapshot `fd6850b6f827`, 2026-12-06T08:07:36+09:00 — the same point Sakura's backup log registers as newest QUALIFIED) was restored to an isolated sandbox on UMIDORI (internal-only docker network, no published ports, no egress). The final candidate image was started on the restored production data **twice**:

- **Run 1:** ready (JMAP well-known 200; session apiUrl read back as the production value `https://inbound.nopei.com/jmap/`). Authenticated readback via the project's own emergency recovery-admin mechanism (copy only): accounts `admin@nopei.com` (Admin, 20 GiB quota, usedDiskQuota 191140), `user@nopei.com`, `scanner@nopei.com` — full objects; domain `nopei.com` — full object incl. DKIM keys and the complete dnsZoneFile. Write proof: blob upload + `Email/import` placed marker message `STAMPTEST-20261206-R1` into the admin mailbox (created id `i2aaaach`, mailbox state advanced). Graceful stop.
- **Run 2 (same, now-mutated data):** ready again; account id set identical (`['d','c','b']`); the Run-1 message was queried and read back intact (subject/receivedAt/mailboxIds).
- No edition/stamp/store-version error appeared in any log; the candidate's own RocksDB maintenance activity on the production store is recorded.
- One sandbox artifact, disclosed: inbound SMTP on the copy tempfailed at DATA (451 4.3.5) because the scan/milter chain lives on production link addresses unreachable from the isolated sandbox — not a data-compatibility signal; that path is live-proven in production and will be re-proven end-to-end by J-02.
- Queue objects: this build exposes no standalone queue-listing method (probed names recorded in evidence); the delivery queue resides in the same store that was opened/read/written across both starts, and the SMTP pipeline on the copy advanced a live connection to the DATA/scan stage.
- Hygiene: all restored production data copies and credential files used for the test were deleted from the sandbox host immediately after evidence capture; evidence contains no credential plaintext (API readbacks are server-masked).

**Evidence:** repo `sales/evidence/deploy-stamp/` (commit `56a7ad2d`): README protocol + per-run logs + probe scripts. **Claim: SERVER_EDITION_COMPATIBILITY is satisfied for candidate sales08r6; the DEPLOY_BLOCKER should be lifted.**

---

## 3. Refund manual SOP — contract annex filed (G0 item)

`research/sales-contract-annex-refund-manual-sop-20261206.md` (full text appended to the submission copy of this package). Basis: the xunhupay channel has no API refund (live-proven 2026-12-03, gateway returns code=-1 "channel does not support API refunds"); the owner ruled production refunds follow a manual process. The annex fixes: adjudication unchanged in-system (four mandatory-refund cases, refunds ledger as the financial record), manual execution in the channel merchant console against the original trade_no, evidence + external reference written back before the refund row may be marked SUCCEEDED, 3-business-day limit, E3/E4 Telegram linkage, monthly reconciliation, and a J-02 drill obligation.

## 4. Port 587 (SALES-08 R1 item O-2) — premise correction + DEPLOY treatment

The R1 note assumed production might lack an explicit 587 listener. Ground truth read back for this package (2026-12-06):

- Production compose maps `587:587` explicitly, commented "SMTP submission (STARTTLS, auth over TLS only)".
- Live socket readback on Sakura: `0.0.0.0:587` and `[::]:587` listening (full set 22/25/465/587/993/443/4190 + loopback 8080, matching the frozen set).
- Live protocol probe from UMIDORI: STARTTLS negotiates TLSv1.3, certificate verifies (code 0), EHLO returns `250-inbound.nopei.com` with `AUTH PLAIN LOGIN XOAUTH2 OAUTHBEARER` advertised.

So 587 is present, explicit, and answering. DEPLOY treatment (kept as a mandatory check, per O-2's intent): S0 re-reads the listening set against the frozen set; S5 re-probes 25/587/993 after the front-door switch; any deviation stops the step. The frozen listening set itself is **not** changed by DEPLOY.

## 5. x:Http hotfix preservation list (switch regression hard-checks)

Production x:Http currently carries the 2026-12-02 login-incident hotfix, verified IDENTICAL across the brand deployment. These are production-current values and override any repo default:

1. Proxy container IP anti-scan ban removed (real scanner bans retained) — S0 checks the ban table does not contain the proxy IP after the switch.
2. `clientIpSource = xForwardedFor`.
3. `responseHeaders` CORS set: Allow-Origin `https://mail.nopei.com` (→ the **only** value S4 may change, to `https://login.nopei.com`), Allow-Credentials `true`, full Allow-Headers/Methods set, `Vary: Origin`.
4. `usePermissiveCors = false` (unchanged, red line).

Runbook mechanics: S0 archives a full x:Http readback before any change; S4 changes exactly the one Allow-Origin value, reloads via Stalwart restart, and hard-verifies the other items are byte-identical plus a full CORS regression (preflight + credentialed JMAP session from the login origin, real login check). Prep-time note: a live x:Http readback requires the production admin credential, which only the owner holds (ACCESS.md); the values above are as recorded at hotfix time and re-verified at the brand deployment, and S0's readback-compare is a hard stop if they differ.

## 6. Resource gates (re-verified 2026-12-06 17:33 JST, Sakura read-only)

| Item | Value | Gate |
|---|---|---|
| MemAvailable | **1182 MiB** | start ≥ 700 MiB — PASS at prep time; re-read at S0 |
| Load / disk | 0.00 / 88 GiB free | — |
| Five containers actual | stalwart 99.5 + bulwark 98.3 + proxy 14.1 + scanner 17.7 + attachlimit 68.1 ≈ **297.7 MiB** | — |
| Sales placement | same compose project: `suzumail-sales` mem_limit **256m** + `suzumail-sales-worker` mem_limit **128m**, internal network only, no host ports, SQLite on its own volume | actual combined ≤ 250 MiB (test-stack steady state 38.2 MiB); post-switch 24 h MemAvailable floor ≥ 400 MiB (P1 ledger gate); on breach stop worker first, mail containers never. **R2 alignment (D-M06): the 24 h floor is an initial observation gate only — it does not replace the M-05 72 h resource observation, which runs in parallel and is recorded in the ledger as before** |

Observation for S0: stalwart/bulwark/scanner show a start time of 2026-12-06 08:07 JST with restartCount 0 — this coincides to the minute with the daily backup stop-write cycle (backup log QUALIFIED point 08:07:36). S0 must still confirm healthy duration before opening work, per runbook.

## 7. J-02 real-money retest + rollback map (runbook S8, condensed)

J-02 runs only after S1–S7 are green: one real purchase through the production front end (https://mail.nopei.com) on the ¥9.9 WeChat path → notify via the permanent on-box route (S6) → account provisioned on the **production** candidate server → E1+E2 Telegram delivered → three-way reconciliation (gateway / sales ledger / mailbox) → new address logs in at login.nopei.com and sends/receives one real message each way → refund leg drilled per Annex A-REFUND (real refund of the test order only if the owner so rules on the day; default follows the 2026-12-03 ruling). Any failed link rolls back to the nearest green state and the commercial entrance stays closed. This closes REAL_PAYMENT_ACCEPTANCE in its production form.

Rollback points (each runbook step carries its own; summary): S1 delete login DNS + cert files → S2 stop/remove the two sales services → S3 remove login Caddy block → S4 restore Allow-Origin to mail + reload + re-verify → S5 point mail block back to Bulwark → S6 remove notify handle / restore no-log state → S7 remove sales-env token + restart worker. Server candidate load via upgrade.sh retains the suzu.2 image for rollback; the x:Http S0 archive is the config rollback source.

**R2 alignment (D-M02): all rollback points are subordinate to the runbook's rollback discipline (§2 preamble)** — pre-commit (stop-write/switch/verify, isolation continuity provable) the pre-switch snapshot may be restored; **after commit and write resumption, unconditional restore of the old snapshot is forbidden** (forward-fix only, or targeted restore with proven isolation continuity; a new server having opened the production RocksDB is never assumed re-openable by the old version); **after any real payment exists, all fund facts (payment events, orders, entitlements, refund and notification ledgers) are preserved and the sales database is never rolled back directly**. Retaining the old image is not, by itself, a safe rollback capability.

## 8. Remaining DEPLOY-time gates (scheduled, not prep items)

- M-08 four items (runbook §4) are verified live during DEPLOY before the entrance opens: Caddy sensitive-URL log protection (dummy-token probe across three logs, or the no-access-log state registered), unified fragment-link constructor (code readback + one real token mail clicked through), sender kind routing (four real mails, one per kind), production sender send + injected-failure recovery. Code prerequisites were delivered inside the SALES-05/07 sign-offs; these are their production-form proofs.
- Execution-day backup set (runbook G0): Caddyfile, compose, env key list, full x:Http dump, Stalwart config export, sales DB snapshot → `/root/muse-backups-<date>-salesdeploy/` on Sakura before S1. **R2 alignment (D-M06): S0 additionally references the complete, restorable pre-switch production mail-data snapshot — the current restic QUALIFIED snapshot id and restore-point time, its integrity proof (restic check result), and the stop-write isolation proof form (backup stop-write cycle ↔ snapshot point correspondence) — re-verified at S0 as the newest QUALIFIED point before work opens.**

## 9. Decision requested

Please review this package and the frozen runbook, and rule on:
- `SERVER_CANDIDATE_REBINDING: COMPLETE` (candidate = sales08r6 as bound in §1)
- `SERVER_EDITION_COMPATIBILITY: PROVEN` (§2 evidence)
- `DEPLOYMENT: AUTHORIZED / NOT_AUTHORIZED`
- `PRODUCTION_RELEASE: AUTHORIZED / NOT_AUTHORIZED` (execution of runbook G0→S8 as written, J-02 as the final gate before the commercial entrance opens)

`PRODUCT_COMPLETION` is not requested here and remains a separate decision.

---

## Appendix — Annex A-REFUND full text

# 契约附件 A-REFUND：生产退款人工流程 SOP

- 归属：SUZUMAIL-SALES-V1.0 契约附件（DEPLOY 的 G0 门要求入档，2026-12-06 备包落成）。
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
4. **回写台账**：在销售管理面把该退款行落定为已执行：填通道侧流水号（外部引用）、executed_at、执行人；系统据此置 refund SUCCEEDED、订单 refund_status='REFUNDED'（部分退款为 PARTIALLY_REFUNDED）。回写必须在通道侧退款成功之后，不许先记后退。
5. **通知**：台账落定触发 **E4** 退款完成通知（部分退款注明部分金额）。同时按订单留的恢复邮箱给用户发一封退款完成告知（经正式 sender、kind 路由模板）。

## 3. 时限

- 必退四情形：审核通过后 **3 个工作日内**完成通道侧退款与台账落定。
- 迟到付款的重复收款退款：登记后 **3 个工作日内**同上。
- 超时未执行：台账保持待执行并在每日资金汇总中显形；运营者须在 E3 通知线程说明原因，不许静默积压。

## 4. 异常处置

- 通道后台退款失败/被拒：不重复盲试；在台账记失败原因与凭证，转人工复核（MANUAL_REVIEW），经 E3 通道报告运营者裁决（换通道口径须用户本人批准）。
- 通道侧已退但台账回写失败：以通道流水为准补记，补记时双人字段（执行人＋凭证引用）必填，禁止无凭证落定。
- 金额不一致（通道实退≠批准金额）：按实际金额落定并标注差异原因，差额另行登记，不许改原始支付事实。

## 5. 留痕与对账

- 每笔人工退款的完整链：系统退款行（裁决记录）＋通道流水号＋凭证引用＋executed_at＋执行人＋E4 通知，四者齐备才算关单。
- 每日资金汇总（含实际退款分列，SALES-03 既有口径）与通道后台流水每月对账一次；不一致先挂 MANUAL_REVIEW 查清，不许直接改账。
- 本 SOP 不改变任何系统内原子性/裁决规则；SALES-08 签收的退款原子断言（REFUND_COMMIT_FACT_ATOMIC_ASSERTION）管的是系统内扣费/退款收敛，与本人工执行环节正交。

## 6. 演练要求（DEPLOY J-02 内）

上线真金复测时，退款腿按本 SOP 完整演练一遍（台账登记→通道侧处理→回写→E4），是否真退该测试单按用户当日裁决（默认比照 2026-12-03 口径：测试单免退款结案、演练只走台账与通知链并记录）。
