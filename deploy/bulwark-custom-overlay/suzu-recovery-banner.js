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
    confirmedAccounts: {}, // 已确认账户集合：不再对其发现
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
    return fetch(url, opts).then(
      function (r) {
        window.clearTimeout(timer);
        return r;
      },
      function (e) {
        window.clearTimeout(timer);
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
      return (
        (res.methodResponses &&
          res.methodResponses[0] &&
          res.methodResponses[0][1] &&
          res.methodResponses[0][1].ids) ||
        []
      );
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
      return (
        (res.methodResponses &&
          res.methodResponses[0] &&
          res.methodResponses[0][1] &&
          res.methodResponses[0][1].list) ||
        []
      );
    });
  }

  function markersFromMails(list) {
    // M6-4：主题命中之外，发件人必须是系统发件人——邮箱内容是
    // 不可信输入，普通来信里的 #marker= 文本不进入发现流程。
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

  // 返回值语义（M6-8）：数组＝权威结果（可为空）；null＝传输失败
  // 未知，调用方不得据此改变已显示状态。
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
        // 失败不推翻主腿的空结果（主腿已权威答复「无此主题」）。
        return queryIds(accountId, {}, 10)
          .then(function (ids) {
            return getMails(accountId, ids);
          })
          .then(function (recent) {
            return markersFromMails(recent);
          })
          .catch(function () {
            return [];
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
  function checkStatus(markerId) {
    return salesPost("/api/v1/sales/recovery-banner/status", {
      marker_id: markerId,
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
    // 异步结果在落地前被丢弃。
    state.gen++;
    state.markerId = null;
    state.email = null;
    state.accountId = null;
    state.phase = "idle";
    clearResendTimer();
    hideBanner();
  }

  function stop() {
    if (state.timer) {
      window.clearInterval(state.timer);
      state.timer = null;
    }
    clearResendTimer();
  }

  /* ---------------- 动作 -------------------------------------------- */

  function applyStatus(s, gen) {
    // 按代际落状态：gen 与当前代际不符的结果一律丢弃（M6-3）。
    if (gen !== state.gen) return;
    if (s.email) state.email = s.email;
    if (s.state === "pending") {
      if (state.phase !== "resending") showPending();
    } else if (s.state === "expired") {
      if (state.phase !== "resending") showExpired();
    } else if (s.state === "confirmed") {
      if (state.accountId) state.confirmedAccounts[state.accountId] = true;
      state.phase = "confirmed";
      hideBanner();
      state.markerId = null;
      state.accountId = null;
      state.gen++;
      maybeStopAll();
    }
    // unknown：不改变已显示状态，留待下轮发现重试（M6-8）。
  }

  function maybeStopAll() {
    // 全部候选账户都已确认 → 停轮询（原「确认即停」语义按账户
    // 推广）；仍有未确认候选时继续发现。
    var candidates = candidateAccounts();
    for (var i = 0; i < candidates.length; i++) {
      if (!state.confirmedAccounts[candidates[i].accountId]) return;
    }
    if (candidates.length) stop();
  }

  function doResend() {
    if (!state.markerId || state.phase === "resending") return;
    state.phase = "resending";
    var gen = state.gen;
    var t = texts();
    var oldMarker = state.markerId;
    var accountId = state.accountId;
    showNotice(t.busy);
    salesPost("/api/v1/sales/recovery-banner/resend", {
      marker_id: oldMarker,
    })
      .then(function (r) {
        if (gen !== state.gen) return;
        if (r.status === 200 && r.data && r.data.state === "confirmed") {
          applyStatus({ state: "confirmed", email: r.data.email }, gen);
          return;
        }
        if (r.status !== 200) {
          showExpired(t.retry);
          return;
        }
        showNotice(t.resent);
        // M6-5：服务端回传的 marker_id 是权威后继，直接采用并
        // 查其状态；应答无后继（旧服务端）才轮询邮箱兜底。
        if (r.data && r.data.marker_id && r.data.marker_id !== oldMarker) {
          state.markerId = r.data.marker_id;
          checkStatus(state.markerId).then(function (s) {
            if (gen !== state.gen) return;
            if (s.state === "pending") {
              if (s.email) state.email = s.email;
              showPending();
            } else if (s.state === "unknown") {
              // 无权威答复：落到可再次操作的终态，不许停在
              // resending 假死（M6-6）。
              showExpired(t.retry);
            } else {
              applyStatus(s, gen);
            }
          }).catch(function () {
            if (gen === state.gen) showExpired(t.retry);
          });
          return;
        }
        // 兜底轮询：只接受「与旧句柄不同且能查到非 invalid 状态」
        // 的句柄；到界必须落终态并恢复可操作横幅（M6-6）。
        var tries = 0;
        clearResendTimer();
        state.resendTimer = window.setInterval(function () {
          tries++;
          if (gen !== state.gen) {
            clearResendTimer();
            return;
          }
          if (tries > RESEND_MAX_TRIES || state.phase === "confirmed") {
            clearResendTimer();
            if (state.phase !== "confirmed") showExpired(t.retry);
            return;
          }
          if (!accountId) return;
          findMarkers(accountId).then(function (markers) {
            if (gen !== state.gen || markers === null) return;
            var fresh = markers.filter(function (x) {
              return x !== oldMarker;
            });
            if (!fresh.length) return;
            var candidate = fresh[0];
            checkStatus(candidate).then(function (s) {
              if (gen !== state.gen) return;
              if (s.state === "invalid" || s.state === "unknown") return;
              clearResendTimer();
              state.markerId = candidate;
              if (s.state === "pending") {
                // resending 期间 applyStatus 不渲染 pending，
                // 这里直接落到待确认横幅（恢复重发按钮）。
                if (s.email) state.email = s.email;
                showPending();
              } else {
                applyStatus(s, gen);
              }
            }).catch(function () {
              /* 单轮失败不落终态，继续轮询至到界（M6-6） */
            });
          });
        }, RESEND_POLL_MS);
      })
      .catch(function () {
        if (gen === state.gen) showExpired(t.retry);
      });
  }

  /* ---------------- 发现循环 ---------------------------------------- */

  // 在一个账户里找第一个有权威状态（非 invalid/unknown）的句柄。
  function discoverInAccount(accountId, gen) {
    return findMarkers(accountId).then(function (markers) {
      if (markers === null || !markers.length) return null;
      var chain = Promise.resolve(null);
      markers.forEach(function (mid) {
        chain = chain.then(function (found) {
          if (found) return found;
          return checkStatus(mid).then(function (s) {
            return s.state === "invalid" || s.state === "unknown"
              ? null
              : { mid: mid, s: s };
          });
        });
      });
      return chain;
    });
  }

  function discover() {
    if (state.discovering) return;
    var candidates = candidateAccounts();
    if (!candidates.length) {
      // 无任何候选账户（已登出）：绑定若在，整体重置（M6-3）。
      if (state.accountId) resetBinding();
      return;
    }
    // 绑定账户已不在候选集合（登出/被移除）→ 先重置再重新发现。
    if (
      state.accountId &&
      !candidates.some(function (c) {
        return c.accountId === state.accountId;
      })
    ) {
      resetBinding();
    }
    state.discovering = true;
    var gen = state.gen;
    var chain = Promise.resolve(null);
    candidates.forEach(function (cand) {
      chain = chain.then(function (bound) {
        if (bound) return bound;
        if (state.confirmedAccounts[cand.accountId]) return null;
        // 已绑定某账户时，只跟踪该账户（首个有权威标记的账户
        // 胜出，直到其确认或消失）；未绑定时逐个候选尝试。
        if (state.accountId && state.accountId !== cand.accountId) {
          return null;
        }
        return discoverInAccount(cand.accountId, gen).then(function (found) {
          return found ? { accountId: cand.accountId, found: found } : null;
        });
      });
    });
    chain
      .then(function (hit) {
        state.discovering = false;
        if (gen !== state.gen || !hit) return;
        state.accountId = hit.accountId;
        state.markerId = hit.found.mid;
        applyStatus(hit.found.s, gen);
      })
      .catch(function () {
        state.discovering = false;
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

