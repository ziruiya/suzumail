/*
 * SuzuMail 恢复邮箱确认横幅（2026-12-06 验证后移改令；R5 凭据分离）。
 *
 * 由 Bulwark 覆盖层补丁 R12 把 loader 注入应用外壳 chunk 后加载。
 * 逻辑：登录态下经 Bulwark 自身的 JMAP 代理在账户邮箱里找
 * 「请确认您的恢复邮箱」标记信，提取其中非凭据的标记句柄
 * #marker= 后向销售 API 查状态：
 *   pending   → 顶部横幅：提示确认链接已发至恢复邮箱本身＋「重新
 *               发送」；确认只认恢复邮箱里那封信的链接（落点页），
 *               横幅不持有、也无法使用确认凭据（R5/M-01）
 *   expired   → 横幅＋「重新发送」（重签后以服务端回传的后继句柄
 *               精确接续，轮询邮箱仅作兜底）
 *   confirmed → 不显示（确认后横幅消失、再登录也不再出现）
 * 句柄只在内存与请求体里出现，不落 storage、不进 URL。
 *
 * 2026-12-07 GPT 全审 M6-1~8 健壮性返工：
 *   M6-1 请求源只许由当前页面主机名推导的 https 地址，删除
 *        localStorage 覆盖口（存储被改即可把句柄发往任意源）。
 *   M6-2 不再取「第一个缓存账户」：枚举注册表全部候选账户逐个
 *        发现，以真正持有标记信的账户为准绑定横幅状态。
 *   M6-3 状态与账户代际绑定：绑定账户消失（登出）或代际变更时
 *        整体重置，迟到的异步结果不得更新新代际的界面。
 *   M6-4 标记信必须来自系统发件人（noreply@nopei.com）且主题
 *        命中——普通来信伪造 #marker= 文本不再进入发现流程；
 *        授权判断仍全部在服务端（句柄非凭据）。
 *   M6-5 重发后继以服务端应答回传的 marker_id 为准（权威后
 *        继），邮箱轮询只作兜底且只接受能查到状态的句柄。
 *   M6-6 重发轮询必须落到有界终态：超时/失败恢复为可再次操作
 *        的过期态横幅，嵌套请求全部带 catch，重发定时器纳入
 *        状态统一清理。
 *   M6-7 全部请求带 AbortController 超时；发现单飞。
 *   M6-8 传输失败/非 200 与服务端权威 invalid 严格区分：前者
 *        记为 unknown（保留已知状态、下轮重试），不再误判为
 *        句柄失效或无标记。
 *
 * 2026-12-07 GPT 终审 R2 返工（A02–A06）：
 *   A02 发现入口先做账户生命周期检查（登出重置/确认登记按在
 *        场修剪）再单飞拒绝；落地前重验代际；多账户各自独立跟
 *        踪（state.tracked），确认后接续下一账户；全部确认只进
 *        待机标记、候选集合签名变化即恢复发现，不再永久停轮询。
 *   A03 From/主题降为扫描预筛；真实性与账户归属由服务端按可
 *        信 outbox 登记（预定投递对象）核验（状态/重发请求附带发现账户邮箱）。
 *   A04 重发独立 epoch＋完整转移表（pending/expired/confirmed/
 *        invalid/unknown 均落终态或可操作态）；发现结果在重发
 *        期间不得覆盖服务端回传的权威后继。
 *   A05 fetchWithTimeout 的超时覆盖响应体读取与解析全程。
 *   A06 JMAP 应答校验方法名/调用标签/必要字段；主腿空且兜底
 *        失败＝UNKNOWN，不冒充权威空结果。
 *
 * 2026-12-07 GPT R2 复核 R3 返工（A02-R2/A04-R2）：
 *   A02-R2 候选集合生命周期变化（包括 accountId 尚为 null 的首
 *        次发现期）一律使旧发现失效：清空候选时无条件走失效路
 *        径（不以已绑定为前提）；集合签名变化且有在途发现时先
 *        使其失效（R4 起只作废 discoverOp 令牌、不递增 gen，见
 *        下段）。每轮发现持有独立操作令牌 discoverOp，
 *        只有令牌持有者能清 discovering——旧请求不得释放新代际
 *        的单飞；落地前除 gen 外还要按**当前**候选集合复核每条
 *        结果的账户仍在场。
 *   A04-R2 epoch 拒绝前移到一切状态写入之前：gen 或 resendEpoch
 *        任一变化，迟到发现结果不得写 tracked/confirmedAccounts/
 *        markerId。重发结算（settleResend）与兜底轮询超时在落终
 *        态时递增 resendEpoch，使该操作剩余的在途结果全部失效。
 *
 * 2026-12-07 GPT R3 复核 R4 返工（A02-R3）：
 *   发现失效与重发彻底解耦：invalidateDiscovery() 不再递增共享
 *   gen，只作废 discoverOp 令牌——重发路径只认 gen＋resendEpoch，
 *   发现路径只认 discoverOp，两路失效互不相扰（R3 版递增 gen 会
 *   误杀在途重发、phase 假死 resending）。发现结果落地写状态前
 *   必须验证令牌所有权，非持有者一律丢弃。绑定真消失仍走
 *   resetBinding 整体失效。
 */
(function () {
  "use strict";

  var MARKER_SUBJECT = "请确认您的恢复邮箱";
  // Stalwart 的 subject 全文索引对中文子串不命中（2026-12-06 活体实证：
  // {subject:"请确认"} 返回空、{subject:"Please confirm your recovery"}
  // 命中）。服务端过滤改用主题的英文半句，另加客户端兜底扫描（见
  // findMarkers），两条腿任一命中即可。
  var MARKER_SUBJECT_EN = "Please confirm your recovery e-mail";
  // 标记信的系统发件人（销售 worker 的 SALES_MAIL_FROM／SMTP 身份，
  // 与 worker_main._SUBJECTS 的 RECOVERY_VERIFY_INBOX 同源）。
  var MARKER_SENDER = "noreply@nopei.com";
  var POLL_MS = 15000;
  var RESEND_POLL_MS = 5000;
  var RESEND_MAX_TRIES = 12;
  var JMAP_TIMEOUT_MS = 15000;
  var SALES_TIMEOUT_MS = 10000;
  var state = {
    markerId: null,
    email: null,
    accountId: null, // 当前绑定账户（持有标记信的账户）
    gen: 0, // 代际：重置即递增，迟到异步结果按代际丢弃
    phase: "idle", // idle | pending | expired | confirmed | resending
    el: null,
    timer: null,
    resendTimer: null,
    discovering: false,
    confirmedAccounts: {}, // 已确认账户集合（本会话内）：不再对其发现
    resendEpoch: 0, // R2/A04：重发操作代际，独立于 gen
    tracked: {}, // R2/A02：accountId → {markerId, email, state} 多账户独立跟踪
    discoverOp: null, // R3/A02：当前在途发现的操作令牌（对象身份即所有权）
    lastSignature: "", // 候选账户集合签名（发现新账户用）
    allConfirmed: false, // 全部候选已确认时的低成本待机标记
  };

  function salesBase() {
    // M6-1：只许当前页面主机名推导的 https 源（login.<域> →
    // https://mail.<域>），无任何存储覆盖口。
    var host = window.location.hostname;
    if (host.indexOf("login.") === 0) return "https://mail." + host.slice(6);
    return "https://mail.nopei.com";
  }

  var TEXTS = {
    zh: {
      title: "请进行恢复邮箱的确认",
      body: "恢复邮箱 {email} 尚未确认，未确认前不能用于找回密码。确认链接已发送到该恢复邮箱，请打开那封邮件点击链接完成确认。",
      expiredBody: "恢复邮箱 {email} 的确认链接已过期。请重新发送确认信，再打开恢复邮箱里的最新邮件完成确认。",
      resend: "重新发送确认信",
      busy: "处理中…",
      resent: "新的确认信已发送到恢复邮箱，请打开那封邮件点击链接完成确认。",
      retry: "请稍后再试。",
      confirmed: "恢复邮箱已确认。",
    },
    ja: {
      title: "復旧用メールアドレスの確認をお願いします",
      body: "復旧用メールアドレス {email} は未確認です。未確認の間はパスワード再設定に使えません。確認リンクはそのアドレス自体へ送信済みです。そのメールを開いてリンクから確認を完了してください。",
      expiredBody: "復旧用メールアドレス {email} の確認リンクは期限切れです。確認メールを再送信し、そのアドレスの最新メールから確認を完了してください。",
      resend: "確認メールを再送信",
      busy: "処理中…",
      resent: "新しい確認メールを復旧用メールアドレスへ送信しました。そのメールを開いてリンクから確認を完了してください。",
      retry: "しばらくしてからお試しください。",
      confirmed: "復旧用メールアドレスを確認しました。",
    },
    en: {
      title: "Please confirm your recovery e-mail",
      body: "Recovery e-mail {email} is not confirmed yet; it cannot be used for password recovery until confirmed. The confirmation link was sent to that address itself — open that e-mail and follow its link to confirm.",
      expiredBody: "The confirmation link for recovery e-mail {email} has expired. Resend the confirmation e-mail, then confirm from the newest message in that mailbox.",
      resend: "Resend confirmation e-mail",
      busy: "Working…",
      resent: "A new confirmation e-mail was sent to the recovery address. Open that e-mail and follow its link to confirm.",
      retry: "Please try again shortly.",
      confirmed: "Recovery e-mail confirmed.",
    },
  };

  function texts() {
    var lang = (document.documentElement.lang || "zh").toLowerCase();
    if (lang.indexOf("ja") === 0) return TEXTS.ja;
    if (lang.indexOf("en") === 0) return TEXTS.en;
    return TEXTS.zh;
  }

  /* ---------------- 带超时的 fetch（M6-7） ------------------------ */

  // R2/A05：超时必须覆盖**整个操作**——fetch resolve 只代表响应
  // 头到达，服务器只发头不发体时旧实现已清 timer、r.json() 可永
  // 久挂起（discovering/resending 假死）。现返回包装对象：timer
  // 保持武装，直到 json()/text() 完整读完/解析完（或失败）才清
  // 理；AbortController 在此之前随时可中断挂起的体读取。
  function fetchWithTimeout(url, options, timeoutMs) {
    var controller = new AbortController();
    var timer = window.setTimeout(function () {
      controller.abort();
    }, timeoutMs);
    var opts = {};
    for (var k in options) {
      if (Object.prototype.hasOwnProperty.call(options, k)) opts[k] = options[k];
    }
    opts.signal = controller.signal;
    function clear() {
      window.clearTimeout(timer);
    }
    return fetch(url, opts).then(
      function (r) {
        return {
          ok: r.ok,
          status: r.status,
          json: function () {
            return r.json().then(
              function (v) { clear(); return v; },
              function (e) { clear(); throw e; }
            );
          },
          text: function () {
            return r.text().then(
              function (v) { clear(); return v; },
              function (e) { clear(); throw e; }
            );
          },
        };
      },
      function (e) {
        clear();
        throw e;
      }
    );
  }

  /* ---------------- JMAP（经 Bulwark 同源代理，cookie 鉴权） -------- */

  // M6-2：枚举注册表里的全部候选账户（邮箱 → JMAP accountId），
  // 不再按注册表顺序取第一个。返回 [{accountId, email}]。
  function candidateAccounts() {
    var out = [];
    var seen = {};
    try {
      var owners = JSON.parse(
        window.localStorage.getItem("bulwark-offline-owners") || "{}"
      );
      var reg = JSON.parse(
        window.localStorage.getItem("account-registry") || "{}"
      );
      var accounts = (reg.state && reg.state.accounts) || [];
      for (var i = 0; i < accounts.length; i++) {
        var email = accounts[i] && accounts[i].email;
        if (!email) continue;
        for (var key in owners) {
          if (
            Object.prototype.hasOwnProperty.call(owners, key) &&
            key.indexOf(email + "@") === 0 &&
            owners[key] &&
            owners[key].jmap &&
            !seen[owners[key].jmap]
          ) {
            seen[owners[key].jmap] = true;
            out.push({ accountId: owners[key].jmap, email: email });
          }
        }
      }
    } catch (e) { /* ignore */ }
    return out;
  }

  function jmap(methodCalls) {
    return fetchWithTimeout(
      "/api/account/stalwart/jmap",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          using: ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
          methodCalls: methodCalls,
        }),
      },
      JMAP_TIMEOUT_MS
    ).then(function (r) {
      if (!r.ok) throw new Error("jmap " + r.status);
      return r.json();
    });
  }

  function extractMarkerId(text) {
    var m = /#marker=([0-9a-f]{32})/.exec(text || "");
    return m ? m[1] : null;
  }

  // R2/A06：JMAP 应答必须校验方法名、调用标签与必要字段。HTTP
  // 200 + method error（如 ["error", {...}, "q"]）在旧实现里被
  // 静默解释成空数组＝「没有邮件」，把 UNKNOWN 冒充成权威
  // EMPTY。校验不过一律抛错，由 findMarkers 归类为 UNKNOWN。
  function jmapArgs(res, methodName, tag, field) {
    var mr = res && res.methodResponses && res.methodResponses[0];
    if (!mr || mr[0] !== methodName || mr[2] !== tag) {
      throw new Error("jmap method error or mismatched response");
    }
    var args = mr[1];
    if (!args || !Array.isArray(args[field])) {
      throw new Error("jmap response missing field " + field);
    }
    return args[field];
  }

  function queryIds(accountId, filter, limit) {
    return jmap([
      [
        "Email/query",
        {
          accountId: accountId,
          filter: filter,
          sort: [{ property: "receivedAt", isAscending: false }],
          limit: limit,
        },
        "q",
      ],
    ]).then(function (res) {
      return jmapArgs(res, "Email/query", "q", "ids");
    });
  }

  function getMails(accountId, ids) {
    if (!ids.length) return Promise.resolve([]);
    return jmap([
      [
        "Email/get",
        {
          accountId: accountId,
          ids: ids,
          properties: ["subject", "bodyValues", "from"],
          bodyProperties: ["partId", "type"],
          fetchTextBodyValues: true,
        },
        "g",
      ],
    ]).then(function (res) {
      return jmapArgs(res, "Email/get", "g", "list");
    });
  }

  function markersFromMails(list) {
    // M6-4＋R2/A03：主题＋发件人匹配在这里**只是扫描预筛**（减
    // 少无谓的状态查询），不再构成真实性证明——From 与主题都是
    // 邮件内容属性、可伪造。标记真实性与目标账户归属由服务端
    // 按 outbox 登记核验（checkStatus 附带发现账户邮箱，服务
    // 端以 outbox 的 RECOVERY_VERIFY_INBOX 登记的预定投递对象为准回
    // invalid/真实状态），横幅只认服务端裁决。
    var markers = [];
    (list || []).forEach(function (mail) {
      var subject = mail.subject || "";
      if (
        subject.indexOf(MARKER_SUBJECT) < 0 &&
        subject.indexOf(MARKER_SUBJECT_EN) < 0
      ) {
        return;
      }
      var from = (mail.from && mail.from[0] && mail.from[0].email) || "";
      if (from.toLowerCase() !== MARKER_SENDER) return;
      var values = mail.bodyValues || {};
      for (var k in values) {
        if (!Object.prototype.hasOwnProperty.call(values, k)) continue;
        var mid = extractMarkerId(values[k] && values[k].value);
        if (mid && markers.indexOf(mid) < 0) markers.push(mid);
      }
    });
    return markers;
  }

  // 返回值语义（M6-8＋R2/A06）：数组＝权威结果（FOUND 或经双腿
  // 完整校验的 EMPTY）；null＝UNKNOWN（任一腿传输/方法错误）。
  // 关键修正：兜底腿存在的理由正是主腿可能因索引漏检——主腿
  // 为空且兜底腿失败时，两腿合起来什么都没证明，必须是
  // UNKNOWN，绝不冒充权威空结果。
  function findMarkers(accountId) {
    // 主腿：服务端 subject 过滤（英文半句，Stalwart 索引可命中）。
    return queryIds(accountId, { subject: MARKER_SUBJECT_EN }, 5)
      .then(function (ids) {
        return getMails(accountId, ids);
      })
      .then(function (list) {
        var markers = markersFromMails(list);
        if (markers.length) return markers;
        // 兜底腿：服务端过滤落空时，扫最近 10 封在客户端按主题
        // ＋发件人匹配，不依赖服务器全文索引的分词行为。兜底腿
        // 成功才构成权威 EMPTY/FOUND；失败即整轮 UNKNOWN。
        return queryIds(accountId, {}, 10)
          .then(function (ids) {
            return getMails(accountId, ids);
          })
          .then(function (recent) {
            return markersFromMails(recent);
          });
      })
      .catch(function () {
        return null;
      });
  }

  /* ---------------- 销售 API ---------------------------------------- */

  function salesPost(path, payload) {
    return fetchWithTimeout(
      salesBase() + path,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify(payload),
      },
      SALES_TIMEOUT_MS
    ).then(function (r) {
      return r
        .json()
        .catch(function () {
          return {};
        })
        .then(function (data) {
          return { status: r.status, data: data };
        });
    });
  }

  // M6-8：只有服务端 200 应答里的 state 才是权威（含 invalid）；
  // 非 200 与传输失败一律记 unknown，绝不冒充 invalid。
  // A03：附带发现该句柄的账户邮箱，服务端据 outbox 登记核验
  // 归属——伪造标记信（同 From/同主题/抄来的句柄）在错误账户
  // 里只会得到 invalid。
  function checkStatus(markerId, accountEmail) {
    return salesPost("/api/v1/sales/recovery-banner/status", {
      marker_id: markerId,
      account_email: accountEmail || undefined,
    })
      .then(function (r) {
        if (r.status === 200 && r.data && r.data.state) return r.data;
        return { state: "unknown" };
      })
      .catch(function () {
        return { state: "unknown" };
      });
  }

  /* ---------------- 横幅 DOM ---------------------------------------- */

  function ensureBanner() {
    if (state.el) return state.el;
    var el = document.createElement("div");
    el.id = "suzu-recovery-banner";
    el.setAttribute("role", "alert");
    el.style.cssText = [
      "box-sizing:border-box",
      "width:100%",
      "padding:10px 16px",
      "background:#fff7ed",
      "border-bottom:2px solid #f97316",
      "color:#7c2d12",
      "font:14px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif",
      "display:flex",
      "align-items:center",
      "gap:12px",
      "flex-wrap:wrap",
      "z-index:2147483000",
    ].join(";");
    var host = mountHost();
    if (host) {
      host.insertBefore(el, host.firstChild);
    } else {
      el.style.position = "fixed";
      el.style.top = "0";
      el.style.left = "0";
      el.style.right = "0";
      document.body.appendChild(el);
    }
    state.el = el;
    return el;
  }

  function mountHost() {
    // 优先挂到邮件布局根（与「跳到消息列表」无障碍链接同根），横幅
    // 占布局流内高度、把下方界面顺延，不遮挡任何控件。
    var links = document.querySelectorAll("a");
    for (var i = 0; i < links.length; i++) {
      if ((links[i].textContent || "").indexOf("Skip to message list") >= 0) {
        var node = links[i];
        while (node.parentElement && node.parentElement !== document.body) {
          node = node.parentElement;
        }
        return node.parentElement === document.body ? node : null;
      }
    }
    return null;
  }

  function hideBanner() {
    if (state.el && state.el.parentNode) {
      state.el.parentNode.removeChild(state.el);
    }
    state.el = null;
  }

  function render(message, actionLabel, onAction) {
    var t = texts();
    var el = ensureBanner();
    el.innerHTML = "";
    var title = document.createElement("strong");
    title.textContent = t.title;
    el.appendChild(title);
    var body = document.createElement("span");
    body.textContent = message;
    el.appendChild(body);
    if (actionLabel) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = actionLabel;
      btn.style.cssText = [
        "background:#f97316",
        "color:#fff",
        "border:0",
        "border-radius:6px",
        "padding:6px 14px",
        "font:inherit",
        "cursor:pointer",
      ].join(";");
      btn.addEventListener("click", onAction);
      el.appendChild(btn);
    }
  }

  function showPending() {
    state.phase = "pending";
    var t = texts();
    render(
      t.body.replace("{email}", state.email || ""),
      t.resend,
      doResend
    );
  }

  function showExpired(note) {
    state.phase = "expired";
    var t = texts();
    render(
      note || t.expiredBody.replace("{email}", state.email || ""),
      t.resend,
      doResend
    );
  }

  function showNotice(text) {
    render(text, null, null);
  }

  /* ---------------- 状态重置（M6-3 代际绑定） ---------------------- */

  function clearResendTimer() {
    if (state.resendTimer) {
      window.clearInterval(state.resendTimer);
      state.resendTimer = null;
    }
  }

  function resetBinding() {
    // 绑定账户消失（登出/切换）或代际变更：整体重置——清句柄、
    // 清邮箱、隐藏横幅、停重发轮询；已递增的 gen 让一切在途
    // 异步结果在落地前被丢弃。discovering 一并清零：在途发现
    // 的结果会被 gen 校验丢弃，单飞标记不得继续压住新代际的
    // 发现（R2/A02 竞态修正的一部分）。
    state.gen++;
    state.resendEpoch++;
    state.markerId = null;
    state.email = null;
    state.accountId = null;
    state.phase = "idle";
    state.discovering = false;
    state.discoverOp = null; // R3/A02：在途发现一并失效（令牌作废）
    clearResendTimer();
    hideBanner();
  }

  // R4/A02-R3：仅使在途发现失效——**只**作废发现自己的操作令牌
  // discoverOp 并释放其单飞，绝不递增共享 gen。R3 版递增 gen 的
  // 做法与重发状态机耦合：在途重发的应答同样按 gen 校验，签名
  // 变化触发本函数即误杀重发（应答被丢弃、phase 永久停在
  // resending 假死）。现口径：重发路径只认 gen＋resendEpoch，
  // 发现路径只认 discoverOp，两路失效互不相扰；发现结果落地时
  // 除 gen/epoch 外还须验证令牌所有权（见 discover 落地段）。
  // 当前绑定/跟踪不动——用于候选集合签名变化（账户增删/切换）
  // 时正在飞行的旧集合发现；绑定账户真正消失仍走 resetBinding
  // 整体失效（gen/epoch 递增）。
  function invalidateDiscovery() {
    state.discoverOp = null;
    state.discovering = false;
  }

  function stop() {
    if (state.timer) {
      window.clearInterval(state.timer);
      state.timer = null;
    }
    clearResendTimer();
  }

  /* ---------------- 动作 -------------------------------------------- */

  // 当前绑定账户确认完成：登记已确认、清其跟踪、隐藏横幅，并
  // 立即接续下一个仍未确认的已跟踪账户（多账户独立跟踪，A02）。
  function confirmCurrent() {
    if (state.accountId) {
      state.confirmedAccounts[state.accountId] = true;
      delete state.tracked[state.accountId];
    }
    state.phase = "confirmed";
    hideBanner();
    state.markerId = null;
    state.accountId = null;
    state.gen++;
    bindNextTracked();
    maybeStopAll();
  }

  // 绑定到下一个已跟踪的未确认账户并呈现其状态（无则保持空绑）。
  function bindNextTracked() {
    var candidates = candidateAccounts();
    for (var i = 0; i < candidates.length; i++) {
      var id = candidates[i].accountId;
      var tr = state.tracked[id];
      if (tr && !state.confirmedAccounts[id]) {
        state.accountId = id;
        state.markerId = tr.markerId;
        state.email = tr.email || state.email;
        if (tr.state === "expired") showExpired();
        else showPending();
        return;
      }
    }
  }

  function applyStatus(s, gen) {
    // 按代际落状态：gen 与当前代际不符的结果一律丢弃（M6-3）。
    if (gen !== state.gen) return;
    if (s.email) state.email = s.email;
    if (s.state === "pending") {
      if (state.phase !== "resending") showPending();
    } else if (s.state === "expired") {
      if (state.phase !== "resending") showExpired();
    } else if (s.state === "confirmed") {
      confirmCurrent();
    }
    // unknown：不改变已显示状态，留待下轮发现重试（M6-8）。
  }

  function maybeStopAll() {
    // R2/A02：不再 stop() 掉轮询定时器——「停止当前账户跟踪」
    // 不得永久停止未来账户发现（storage 事件覆盖不了本页自身
    // 写入等全部情形）。改为待机标记：全部候选已确认且候选集
    // 合签名未变时，周期 discover 只做廉价生命周期检查；新账
    // 户出现（签名变化）即自动恢复发现。
    var candidates = candidateAccounts();
    if (!candidates.length) return;
    for (var i = 0; i < candidates.length; i++) {
      if (!state.confirmedAccounts[candidates[i].accountId]) {
        state.allConfirmed = false;
        return;
      }
    }
    state.allConfirmed = true;
  }

  // R2/A04：重发结算——完整转移表。resending 态收到后继句柄的
  // 权威状态后，每个 state 都有明确落点，绝不假死：
  //   pending   → showPending（恢复可操作横幅）
  //   expired   → showExpired（直接落终态；旧实现经 applyStatus
  //               被「resending 不渲染」守卫吞掉，永久假死）
  //   confirmed → confirmCurrent（登记确认＋接续下一账户）
  //   invalid   → showExpired(retry)（句柄已失效，落可操作态）
  //   unknown   → showExpired(retry)（无权威答复，落可操作态）
  function settleResend(s, epoch, gen) {
    if (gen !== state.gen || epoch !== state.resendEpoch) return;
    // R3/A04：结算即终结本操作——先递增 epoch，使本操作剩余的
    // 在途结果（结算后才迟到的发现/状态应答）在落地前被 epoch
    // 拒绝，不得覆盖刚结算出的状态与后继句柄。
    state.resendEpoch++;
    if (s.email) state.email = s.email;
    if (s.state === "pending") {
      showPending();
    } else if (s.state === "expired") {
      showExpired();
    } else if (s.state === "confirmed") {
      confirmCurrent();
    } else {
      // invalid / unknown
      showExpired(texts().retry);
    }
  }

  function doResend() {
    if (!state.markerId || state.phase === "resending") return;
    state.phase = "resending";
    // A04：独立操作 epoch——本次重发之后到达的任何旧发现结果
    // （同 gen 内）都不得覆盖服务端回传的新后继（discover 侧以
    // phase/epoch 双重守卫，见 discover 落地段）。
    var epoch = ++state.resendEpoch;
    var gen = state.gen;
    var t = texts();
    var oldMarker = state.markerId;
    var accountId = state.accountId;
    var accountEmail = null;
    candidateAccounts().forEach(function (c) {
      if (c.accountId === accountId) accountEmail = c.email;
    });
    showNotice(t.busy);
    salesPost("/api/v1/sales/recovery-banner/resend", {
      marker_id: oldMarker,
      account_email: accountEmail || undefined, // A03 归属核验
    })
      .then(function (r) {
        if (gen !== state.gen || epoch !== state.resendEpoch) return;
        if (r.status === 200 && r.data && r.data.state === "confirmed") {
          settleResend({ state: "confirmed", email: r.data.email }, epoch, gen);
          return;
        }
        if (r.status !== 200) {
          state.resendEpoch++; // R3/A04：终态后在途旧结果失效
          showExpired(t.retry);
          return;
        }
        showNotice(t.resent);
        // M6-5：服务端回传的 marker_id 是权威后继，直接采用并
        // 按转移表结算其状态；应答无后继（旧服务端）才轮询兜底。
        if (r.data && r.data.marker_id && r.data.marker_id !== oldMarker) {
          state.markerId = r.data.marker_id;
          if (accountId && state.tracked[accountId]) {
            state.tracked[accountId].markerId = r.data.marker_id;
          }
          checkStatus(state.markerId, accountEmail).then(function (s) {
            settleResend(s, epoch, gen);
          }).catch(function () {
            settleResend({ state: "unknown" }, epoch, gen);
          });
          return;
        }
        // 兜底轮询：只接受「与旧句柄不同」的句柄，按转移表结算；
        // invalid/unknown 继续轮询，到界落可操作终态（M6-6）。
        var tries = 0;
        clearResendTimer();
        state.resendTimer = window.setInterval(function () {
          tries++;
          if (gen !== state.gen || epoch !== state.resendEpoch) {
            clearResendTimer();
            return;
          }
          if (tries > RESEND_MAX_TRIES) {
            clearResendTimer();
            // R3/A04：超时落终态时递增 epoch——本轮询周期内仍在
            // 飞行的 findMarkers/checkStatus 结果落地前将被拒绝，
            // 不得在超时后改写 markerId。
            state.resendEpoch++;
            showExpired(t.retry);
            return;
          }
          if (!accountId) return;
          findMarkers(accountId).then(function (markers) {
            if (gen !== state.gen || epoch !== state.resendEpoch) return;
            if (markers === null) return;
            var fresh = markers.filter(function (x) {
              return x !== oldMarker;
            });
            if (!fresh.length) return;
            var candidate = fresh[0];
            checkStatus(candidate, accountEmail).then(function (s) {
              if (gen !== state.gen || epoch !== state.resendEpoch) return;
              if (s.state === "invalid" || s.state === "unknown") return;
              clearResendTimer();
              state.markerId = candidate;
              if (accountId && state.tracked[accountId]) {
                state.tracked[accountId].markerId = candidate;
              }
              settleResend(s, epoch, gen);
            }).catch(function () {
              /* 单轮失败不落终态，继续轮询至到界（M6-6） */
            });
          });
        }, RESEND_POLL_MS);
      })
      .catch(function () {
        if (gen === state.gen && epoch === state.resendEpoch) {
          state.resendEpoch++; // R3/A04：终态后在途旧结果失效
          showExpired(t.retry);
        }
      });
  }

  /* ---------------- 发现循环 ---------------------------------------- */

  // 在一个账户里找第一个有权威状态（非 invalid/unknown）的句柄。
  // 状态查询附带账户邮箱做服务端归属核验（A03）。
  function discoverInAccount(cand, gen) {
    return findMarkers(cand.accountId).then(function (markers) {
      if (markers === null || !markers.length) return null;
      var chain = Promise.resolve(null);
      markers.forEach(function (mid) {
        chain = chain.then(function (found) {
          if (found) return found;
          return checkStatus(mid, cand.email).then(function (s) {
            return s.state === "invalid" || s.state === "unknown"
              ? null
              : { mid: mid, s: s };
          });
        });
      });
      return chain;
    });
  }

  function candidateSignature(candidates) {
    return candidates
      .map(function (c) {
        return c.accountId;
      })
      .sort()
      .join(",");
  }

  function discover() {
    var candidates = candidateAccounts();
    // R2/A02：**账户生命周期检查必须先于单飞拒绝**。旧顺序先看
    // discovering 就返回——A 账户发现中登出时 gen 不递增，A 的
    // 迟到结果能通过 gen 校验让旧横幅复活。现顺序：先处置登出
    // /绑定消失/确认登记过期，再决定要不要单飞返回。
    if (!candidates.length) {
      // 无任何候选账户（已登出）：R3/A02——失效**不以已绑定为
      // 前提**。首次发现期 accountId 尚为 null 时登出，旧实现因
      // `if (state.accountId)` 跳过 resetBinding、gen 不变，迟到
      // 结果能通过 gen 校验复活。现口径：只要有在途发现、既有
      // 绑定/跟踪/确认登记，或候选集合刚由非空变空（签名非空），
      // 一律走 resetBinding 使旧发现失效并递增 gen/epoch。
      if (
        state.discovering ||
        state.accountId ||
        state.lastSignature ||
        Object.keys(state.tracked).length ||
        Object.keys(state.confirmedAccounts).length
      ) {
        resetBinding();
      }
      state.confirmedAccounts = {};
      state.tracked = {};
      state.allConfirmed = false;
      state.lastSignature = "";
      return;
    }
    var signature = candidateSignature(candidates);
    // R3/A02＋R4/A02-R3：候选集合在发现飞行途中发生变化（签名
    // 与上轮不同且仍有在途发现）→ 先以 discoverOp 令牌使旧集合
    // 的发现失效（不递增共享 gen——在途重发不受影响），本轮按
    // 新集合重新发现；旧结果落地时令牌所有权校验不通过即丢弃。
    if (signature !== state.lastSignature && state.discovering) {
      invalidateDiscovery();
    }
    // 已确认登记按「在场」修剪：账户登出后其确认登记失效，重
    // 新登录须重新发现/确认（确认状态按账户＋会话管理，A02）。
    Object.keys(state.confirmedAccounts).forEach(function (id) {
      if (
        !candidates.some(function (c) {
          return c.accountId === id;
        })
      ) {
        delete state.confirmedAccounts[id];
      }
    });
    Object.keys(state.tracked).forEach(function (id) {
      if (
        !candidates.some(function (c) {
          return c.accountId === id;
        })
      ) {
        delete state.tracked[id];
      }
    });
    // 绑定账户已不在候选集合（登出/被移除）→ 先重置再重新发现。
    if (
      state.accountId &&
      !candidates.some(function (c) {
        return c.accountId === state.accountId;
      })
    ) {
      resetBinding();
    }
    // 全部已确认且候选集合未变 → 待机（仅生命周期检查，见上）；
    // 新账户出现（签名变化）自动恢复发现（A02）。
    if (state.allConfirmed && signature === state.lastSignature) return;
    if (signature !== state.lastSignature) state.allConfirmed = false;
    state.lastSignature = signature;
    if (state.discovering) return;
    state.discovering = true;
    // R3/A02：本轮发现的操作令牌——落地/异常时只有令牌仍归本轮
    // 才能清 discovering；旧请求（代际已被重置/失效）不得抢先清
    // 掉新代际的单飞标记。
    var op = {};
    state.discoverOp = op;
    var gen = state.gen;
    var epoch = state.resendEpoch;
    // A02：多账户独立跟踪——逐个候选各自发现、各自登记，不再
    // 「绑定一个就跳过其余」；横幅绑定第一个未确认命中，其余账
    // 户的跟踪结果保留在 state.tracked 里待接续。
    var results = {};
    var chain = Promise.resolve();
    candidates.forEach(function (cand) {
      chain = chain.then(function () {
        if (state.confirmedAccounts[cand.accountId]) return null;
        return discoverInAccount(cand, gen).then(function (found) {
          if (found) results[cand.accountId] = found;
          return null;
        });
      });
    });
    chain
      .then(function () {
        // R3/A02：只有令牌持有者能释放单飞——若本轮已被新代际
        // 取代（discoverOp 已换/已清），旧请求连标记都不许动。
        // R4/A02-R3：落地写状态同样必须验证令牌所有权——本轮令
        // 牌已被作废（签名变化失效/整体重置）时，无论 gen/epoch
        // 是否仍巧合一致，迟到结果一律不得写 tracked/markerId。
        var ownsOp = state.discoverOp === op;
        if (ownsOp) {
          state.discoverOp = null;
          state.discovering = false;
        }
        if (!ownsOp) return;
        // R3/A04：**写入前**的真正 epoch 拒绝——gen 或 resendEpoch
        // 任一已变（登出/集合变化/重发已开始或已结算），迟到结果
        // 一律不得写 tracked/confirmedAccounts/markerId。旧实现先
        // 写 tracked 再查 phase，重发完成后迟到的旧发现能把当前
        // markerId 覆盖回旧句柄。
        if (gen !== state.gen) return;
        if (epoch !== state.resendEpoch) return;
        // R3/A02：落地前按**当前**候选集合复核——结果所属账户
        // 已不在场（飞行途中登出/被移除）的条目逐条丢弃，不以
        // 发起时的旧集合为准。
        var currentIds = {};
        candidateAccounts().forEach(function (c) {
          currentIds[c.accountId] = true;
        });
        if (!Object.keys(currentIds).length) return;
        candidates.forEach(function (cand) {
          if (!currentIds[cand.accountId]) return;
          var found = results[cand.accountId];
          if (!found) return;
          if (found.s.state === "confirmed") {
            state.confirmedAccounts[cand.accountId] = true;
            delete state.tracked[cand.accountId];
          } else {
            state.tracked[cand.accountId] = {
              markerId: found.mid,
              email: found.s.email || cand.email,
              state: found.s.state,
            };
          }
        });
        maybeStopAll();
        // 重发进行中：发现结果只更新跟踪表，不得覆盖重发已采用
        // 的权威后继与当前横幅（A04）。
        if (state.phase === "resending") return;
        // 当前绑定仍有效（其跟踪状态未确认）→ 按其最新状态呈现。
        if (
          state.accountId &&
          state.tracked[state.accountId] &&
          !state.confirmedAccounts[state.accountId]
        ) {
          var cur = state.tracked[state.accountId];
          state.markerId = cur.markerId;
          applyStatus({ state: cur.state, email: cur.email }, gen);
          return;
        }
        if (state.accountId && state.confirmedAccounts[state.accountId]) {
          // 绑定账户刚在别处确认完成：收尾并接续下一账户。
          state.accountId = null;
          state.markerId = null;
          state.phase = "idle";
          hideBanner();
        }
        bindNextTracked();
      })
      .catch(function () {
        // R3/A02：异常释放同样只许令牌持有者（同落地段）。
        if (state.discoverOp === op) {
          state.discoverOp = null;
          state.discovering = false;
        }
      });
  }

  function start() {
    discover();
    state.timer = window.setInterval(discover, POLL_MS);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) discover();
    });
    // 注册表变化（登录/登出/增删账户）即时触发重新发现。
    window.addEventListener("storage", function (e) {
      if (
        e.key === "account-registry" ||
        e.key === "bulwark-offline-owners"
      ) {
        discover();
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();

