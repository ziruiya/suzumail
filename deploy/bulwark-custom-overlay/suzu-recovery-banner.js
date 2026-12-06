/*
 * SuzuMail 恢复邮箱确认横幅（2026-12-06 验证后移改令；R5 凭据分离）。
 *
 * 由 Bulwark 覆盖层补丁 R12 把 loader 注入应用外壳 chunk 后加载。
 * 逻辑：登录态下经 Bulwark 自身的 JMAP 代理在当前账户邮箱里找
 * 「请确认您的恢复邮箱」标记信，提取其中非凭据的标记句柄
 * #marker= 后向销售 API 查状态：
 *   pending   → 顶部横幅：提示确认链接已发至恢复邮箱本身＋「重新
 *               发送」；确认只认恢复邮箱里那封信的链接（落点页），
 *               横幅不持有、也无法使用确认凭据（R5/M-01）
 *   expired   → 横幅＋「重新发送」（重签后轮询新标记信接续）
 *   confirmed → 不显示（确认后横幅消失、再登录也不再出现）
 * 句柄只在内存与请求体里出现，不落 storage、不进 URL。
 */
(function () {
  "use strict";

  var MARKER_SUBJECT = "请确认您的恢复邮箱";
  // Stalwart 的 subject 全文索引对中文子串不命中（2026-12-06 活体实证：
  // {subject:"请确认"} 返回空、{subject:"Please confirm your recovery"}
  // 命中）。服务端过滤改用主题的英文半句，另加客户端兜底扫描（见
  // findMarkers），两条腿任一命中即可。
  var MARKER_SUBJECT_EN = "Please confirm your recovery e-mail";
  var POLL_MS = 15000;
  var RESEND_POLL_MS = 5000;
  var state = {
    markerId: null,
    email: null,
    phase: "idle", // idle | pending | expired | confirmed | resending
    el: null,
    timer: null,
    discovering: false,
  };

  function salesBase() {
    try {
      var override = window.localStorage.getItem("suzu-sales-base");
      if (override) return override.replace(/\/$/, "");
    } catch (e) { /* ignore */ }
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

  /* ---------------- JMAP（经 Bulwark 同源代理，cookie 鉴权） -------- */

  function currentAccountId() {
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
            owners[key].jmap
          ) {
            return owners[key].jmap;
          }
        }
      }
    } catch (e) { /* ignore */ }
    return null;
  }

  function jmap(methodCalls) {
    return fetch("/api/account/stalwart/jmap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        using: ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
        methodCalls: methodCalls,
      }),
    }).then(function (r) {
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
          properties: ["subject", "bodyValues"],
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

  function markersFromMails(list, subjectMustMatch) {
    var markers = [];
    (list || []).forEach(function (mail) {
      if (subjectMustMatch) {
        var subject = mail.subject || "";
        if (
          subject.indexOf(MARKER_SUBJECT) < 0 &&
          subject.indexOf(MARKER_SUBJECT_EN) < 0
        ) {
          return;
        }
      }
      var values = mail.bodyValues || {};
      for (var k in values) {
        if (!Object.prototype.hasOwnProperty.call(values, k)) continue;
        var mid = extractMarkerId(values[k] && values[k].value);
        if (mid && markers.indexOf(mid) < 0) markers.push(mid);
      }
    });
    return markers;
  }

  function findMarkers(accountId) {
    // 主腿：服务端 subject 过滤（英文半句，Stalwart 索引可命中）。
    return queryIds(accountId, { subject: MARKER_SUBJECT_EN }, 5)
      .then(function (ids) {
        return getMails(accountId, ids);
      })
      .then(function (list) {
        var markers = markersFromMails(list, true);
        if (markers.length) return markers;
        // 兜底腿：服务端过滤落空时，扫最近 10 封在客户端按主题匹配，
        // 不依赖服务器全文索引的分词行为。
        return queryIds(accountId, {}, 10)
          .then(function (ids) {
            return getMails(accountId, ids);
          })
          .then(function (recent) {
            return markersFromMails(recent, true);
          });
      })
      .catch(function () {
        return [];
      });
  }

  /* ---------------- 销售 API ---------------------------------------- */

  function salesPost(path, payload) {
    return fetch(salesBase() + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify(payload),
    }).then(function (r) {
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

  function checkStatus(markerId) {
    return salesPost("/api/v1/sales/recovery-banner/status", {
      marker_id: markerId,
    }).then(function (r) {
      return r.status === 200 ? r.data : { state: "invalid" };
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

  /* ---------------- 动作 -------------------------------------------- */

  function doResend() {
    if (!state.markerId || state.phase === "resending") return;
    state.phase = "resending";
    var t = texts();
    var oldMarker = state.markerId;
    showNotice(t.busy);
    salesPost("/api/v1/sales/recovery-banner/resend", {
      marker_id: oldMarker,
    })
      .then(function (r) {
        if (r.status === 200 && r.data && r.data.state === "confirmed") {
          state.phase = "confirmed";
          hideBanner();
          stop();
          return;
        }
        if (r.status !== 200) {
          showExpired(t.retry);
          return;
        }
        showNotice(t.resent);
        // 轮询邮箱等新标记信到达（新句柄），接续状态跟踪；确认动作
        // 仍只在恢复邮箱的邮件链接上完成。
        var tries = 0;
        var iv = window.setInterval(function () {
          tries++;
          if (tries > 12 || state.phase === "confirmed") {
            window.clearInterval(iv);
            return;
          }
          var accountId = currentAccountId();
          if (!accountId) return;
          findMarkers(accountId).then(function (markers) {
            var fresh = markers.filter(function (x) {
              return x !== oldMarker;
            });
            if (fresh.length) {
              window.clearInterval(iv);
              state.markerId = fresh[0];
              checkStatus(state.markerId).then(function (s) {
                if (s.email) state.email = s.email;
                if (s.state === "pending") showPending();
                else if (s.state === "confirmed") {
                  state.phase = "confirmed";
                  hideBanner();
                  stop();
                } else showExpired();
              });
            }
          });
        }, RESEND_POLL_MS);
      })
      .catch(function () {
        showExpired(t.retry);
      });
  }

  /* ---------------- 发现循环 ---------------------------------------- */

  function discover() {
    if (state.discovering || state.phase === "confirmed") return;
    var accountId = currentAccountId();
    if (!accountId) return;
    state.discovering = true;
    findMarkers(accountId)
      .then(function (markers) {
        if (!markers.length) {
          state.discovering = false;
          return;
        }
        // 从最新开始逐个查状态，用第一个非 invalid 的句柄。
        var chain = Promise.resolve(null);
        markers.forEach(function (mid) {
          chain = chain.then(function (found) {
            if (found) return found;
            return checkStatus(mid).then(function (s) {
              return s.state === "invalid" ? null : { mid: mid, s: s };
            });
          });
        });
        return chain.then(function (found) {
          state.discovering = false;
          if (!found) return;
          state.markerId = found.mid;
          if (found.s.email) state.email = found.s.email;
          if (found.s.state === "pending") {
            if (state.phase !== "resending") {
              showPending();
            }
          } else if (found.s.state === "expired") {
            if (state.phase !== "resending") showExpired();
          } else if (found.s.state === "confirmed") {
            state.phase = "confirmed";
            hideBanner();
            stop();
          }
        });
      })
      .catch(function () {
        state.discovering = false;
      });
  }

  function stop() {
    if (state.timer) {
      window.clearInterval(state.timer);
      state.timer = null;
    }
  }

  function start() {
    discover();
    state.timer = window.setInterval(discover, POLL_MS);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) discover();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
