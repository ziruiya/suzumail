/*
 * suzu-oneclick.js — ONECLICK-01 (2026-12-07): 「一键配置」入口。
 *
 * Suzu-owned script, served as a static public file and loaded by
 * patch rule R27-oneclick-loader (app-shell chunks). It adds a
 * "Device setup" entry to the settings navigation (and next to the
 * main Settings link) which opens a self-contained modal:
 *
 *   - Apple (iPhone/iPad/Mac): a download button for the signed
 *     per-account .mobileconfig served by suzumail-configsvc at
 *     /config/mobileconfig?email=<addr> (same origin). The profile
 *     carries no password; Apple Mail asks for it once at install.
 *   - Windows Outlook / Android / manual Mac Mail: three-step
 *     guidance that relies on the server's native autodiscovery
 *     (Autoconfig / Autodiscover / SRV, ONECLICK-01 part A), plus a
 *     manual-parameters block as fallback.
 *
 * Account enumeration mirrors suzu-recovery-banner.js
 * (localStorage account-registry + bulwark-offline-owners). If no
 * account can be enumerated, the modal falls back to a free-form
 * e-mail input so the feature still works.
 *
 * The script is defensive by design: every DOM anchor is optional,
 * injection is idempotent (data-suzu-oneclick markers), and any
 * failure leaves the upstream UI untouched.
 */
(function () {
  "use strict";

  // The script can be loaded by two loaders (mail shell R27 and
  // settings chunks R28); boot at most once per page.
  if (window.__suzuOneclickBooted) return;
  window.__suzuOneclickBooted = true;

  var NAV_MARK = "data-suzu-oneclick-nav";
  var MODAL_ID = "suzu-oneclick-modal";

  var TEXTS = {
    zh: {
      nav: "一键配置",
      title: "把 SuzuMail 装到你的设备上",
      account: "邮箱账户",
      emailPlaceholder: "you@nopei.com",
      appleTitle: "iPhone / iPad / Mac（Apple 邮件）",
      appleBody:
        "下载专为当前账户生成的配置描述文件，安装后账户自动建好；安装过程中通常只需输入一次邮箱密码。",
      download: "下载配置描述文件",
      appleSteps:
        "下载后：iPhone 在「设置」顶部（或「设置 → 通用 → VPN 与设备管理」）打开描述文件并安装；Mac 在「系统设置 → 通用 → 设备管理」中安装。安装过程中通常会要求输入一次邮箱密码——密码不会存进描述文件。",
      appleTrustNote:
        "关于签名：此描述文件由 SuzuMail 使用自有证书签名，并非 Apple 认证的签名，iPhone 安装时可能显示「未验证」。请确认描述文件是从本页面（login.nopei.com）下载的再安装；显示「未验证」不影响安装与使用。",
      winTitle: "Windows（Outlook）",
      winSteps: [
        "打开 Outlook，选择「添加账户」。",
        "输入你的 SuzuMail 邮箱地址并继续——支持自动发现的客户端会尝试自动填写服务器设置；若未自动带出，请用下方手动参数。",
        "输入邮箱密码，完成。",
      ],
      androidTitle: "Android（Gmail / 三星邮件 / Outlook）",
      androidSteps: [
        "在邮件 App 里选择「添加账户 → 其他（IMAP）」。",
        "输入你的 SuzuMail 邮箱地址——支持自动发现的客户端会尝试自动填写服务器设置；若未自动带出，请用下方手动参数。",
        "输入邮箱密码，完成。",
      ],
      macNote:
        "Mac 也可以用上方的描述文件一键安装；或在「邮件 → 添加账户 → 其他邮件账户」里输入邮箱与密码，客户端会尝试自动带出设置；未成功时请用下方手动参数。",
      manualTitle: "手动参数（自动带出失败时）",
      manual: [
        "收件服务器（IMAP）：inbound.nopei.com，端口 993，SSL",
        "发件服务器（SMTP）：inbound.nopei.com，端口 587，STARTTLS（或 465，SSL）",
        "用户名：完整邮箱地址",
      ],
      close: "关闭",
    },
    ja: {
      nav: "デバイス設定",
      title: "SuzuMail をお使いのデバイスに設定",
      account: "メールアカウント",
      emailPlaceholder: "you@nopei.com",
      appleTitle: "iPhone / iPad / Mac（Apple メール）",
      appleBody:
        "現在のアカウント専用の構成プロファイルをダウンロードしてインストールすると、アカウントが自動で作成されます。通常、パスワードの入力は一度だけです。",
      download: "構成プロファイルをダウンロード",
      appleSteps:
        "ダウンロード後：iPhone は「設定」の上部（または「設定 → 一般 → VPNとデバイス管理」）からプロファイルを開いてインストール。Mac は「システム設定 → 一般 → デバイス管理」からインストールします。途中で通常、メールパスワードを一度だけ入力します——パスワードがプロファイルに保存されることはありません。",
      appleTrustNote:
        "署名について：このプロファイルは SuzuMail が独自の証明書で署名したもので、Apple の認証を受けた署名ではありません。iPhone では「未検証」と表示される場合があります。本ページ（login.nopei.com）からダウンロードしたものであることを確認してからインストールしてください。「未検証」と表示されても、インストールと利用に支障はありません。",
      winTitle: "Windows（Outlook）",
      winSteps: [
        "Outlook を開き、「アカウントの追加」を選択します。",
        "SuzuMail のメールアドレスを入力して進みます——自動検出に対応したクライアントでは、サーバー設定の自動入力が試みられます。自動で入力されない場合は、下の手動設定をご利用ください。",
        "メールパスワードを入力して完了です。",
      ],
      androidTitle: "Android（Gmail / Samsung メール / Outlook）",
      androidSteps: [
        "メールアプリで「アカウント追加 → その他（IMAP）」を選択します。",
        "SuzuMail のメールアドレスを入力します——自動検出に対応したクライアントでは、サーバー設定の自動入力が試みられます。自動で入力されない場合は、下の手動設定をご利用ください。",
        "メールパスワードを入力して完了です。",
      ],
      macNote:
        "Mac は上のプロファイルでも設定できます。または「メール → アカウントを追加 → その他のメールアカウント」でアドレスとパスワードを入力すると、設定の自動入力が試みられます。失敗した場合は下の手動設定をご利用ください。",
      manualTitle: "手動設定（自動入力に失敗した場合）",
      manual: [
        "受信サーバー（IMAP）：inbound.nopei.com、ポート 993、SSL",
        "送信サーバー（SMTP）：inbound.nopei.com、ポート 587、STARTTLS（または 465、SSL）",
        "ユーザー名：メールアドレス全体",
      ],
      close: "閉じる",
    },
    en: {
      nav: "Device setup",
      title: "Set up SuzuMail on your device",
      account: "Mailbox",
      emailPlaceholder: "you@nopei.com",
      appleTitle: "iPhone / iPad / Mac (Apple Mail)",
      appleBody:
        "Download the configuration profile generated for the current account; installing it creates the account automatically. You will normally enter the mailbox password just once.",
      download: "Download configuration profile",
      appleSteps:
        "After downloading: on iPhone open the profile at the top of Settings (or Settings → General → VPN & Device Management) and install it; on Mac install it under System Settings → General → Device Management. You will normally be asked for the mailbox password once during install — the password is never stored in the profile.",
      appleTrustNote:
        "About the signature: this profile is signed by SuzuMail with its own certificate, not with an Apple-trusted signing identity, so your iPhone may show it as \u201CNot Verified\u201D. Make sure you downloaded it from this page (login.nopei.com) before installing. The \u201CNot Verified\u201D label does not prevent installation or use.",
      winTitle: "Windows (Outlook)",
      winSteps: [
        "Open Outlook and choose \u201CAdd account\u201D.",
        "Enter your SuzuMail address and continue — clients that support autodiscovery will try to fill in the server settings automatically; if they are not filled in, use the manual settings below.",
        "Enter the mailbox password. Done.",
      ],
      androidTitle: "Android (Gmail / Samsung Mail / Outlook)",
      androidSteps: [
        "In your mail app choose \u201CAdd account → Other (IMAP)\u201D.",
        "Enter your SuzuMail address — clients that support autodiscovery will try to fill in the server settings automatically; if they are not filled in, use the manual settings below.",
        "Enter the mailbox password. Done.",
      ],
      macNote:
        "On a Mac you can also use the profile above; or in Mail → Add Account → Other Mail Account, enter the address and password and the client will try to fill in the settings automatically; if that fails, use the manual settings below.",
      manualTitle: "Manual settings (if auto-fill fails)",
      manual: [
        "Incoming (IMAP): inbound.nopei.com, port 993, SSL",
        "Outgoing (SMTP): inbound.nopei.com, port 587, STARTTLS (or 465, SSL)",
        "Username: your full e-mail address",
      ],
      close: "Close",
    },
  };

  function texts() {
    var lang = (document.documentElement.lang || "zh").toLowerCase();
    if (lang.indexOf("ja") === 0) return TEXTS.ja;
    if (lang.indexOf("en") === 0) return TEXTS.en;
    return TEXTS.zh;
  }

  /* -------- account enumeration (mirrors suzu-recovery-banner) --- */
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
        if (!email || seen[email]) continue;
        // The profile only needs the address itself; accept registry
        // accounts even when the offline-owner mapping is absent.
        seen[email] = true;
        out.push(email);
        void owners;
      }
    } catch (e) {
      /* ignore */
    }
    return out;
  }

  /* ----------------------------- modal --------------------------- */
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      for (var k in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, k)) {
          if (k === "text") node.textContent = attrs[k];
          else if (k === "style") node.setAttribute("style", attrs[k]);
          else node.setAttribute(k, attrs[k]);
        }
      }
    }
    (children || []).forEach(function (c) {
      node.appendChild(c);
    });
    return node;
  }

  function stepsList(items) {
    var ol = el("ol", {
      style: "margin:6px 0 0 18px;padding:0;line-height:1.55;",
    });
    items.forEach(function (s) {
      ol.appendChild(el("li", { text: s }));
    });
    return ol;
  }

  function closeModal() {
    var m = document.getElementById(MODAL_ID);
    if (m && m.parentNode) m.parentNode.removeChild(m);
    document.removeEventListener("keydown", onKey, true);
  }

  function onKey(e) {
    if (e.key === "Escape") closeModal();
  }

  function openModal() {
    closeModal();
    var t = texts();
    var accounts = candidateAccounts();
    var state = { email: accounts.length ? accounts[0] : "" };

    var download = el("a", {
      text: t.download,
      href: "#",
      style:
        "display:inline-block;background:#C25700;color:#fff;font-weight:600;" +
        "padding:10px 18px;border-radius:8px;text-decoration:none;",
    });
    function refreshDownload() {
      var email = (state.email || "").trim().toLowerCase();
      download.setAttribute(
        "href",
        "/config/mobileconfig?email=" + encodeURIComponent(email)
      );
      download.style.opacity = email ? "1" : "0.45";
      download.style.pointerEvents = email ? "auto" : "none";
    }

    var accountRow;
    if (accounts.length > 1) {
      var select = el("select", {
        style:
          "width:100%;padding:8px;border:1px solid #ccc;border-radius:8px;",
      });
      accounts.forEach(function (email) {
        select.appendChild(
          el("option", { value: email, text: email })
        );
      });
      select.addEventListener("change", function () {
        state.email = select.value;
        refreshDownload();
      });
      accountRow = select;
    } else if (accounts.length === 1) {
      accountRow = el("div", {
        text: accounts[0],
        style: "font-weight:600;word-break:break-all;",
      });
    } else {
      var input = el("input", {
        type: "email",
        placeholder: t.emailPlaceholder,
        style:
          "width:100%;padding:8px;border:1px solid #ccc;border-radius:8px;box-sizing:border-box;",
      });
      input.addEventListener("input", function () {
        state.email = input.value;
        refreshDownload();
      });
      accountRow = input;
    }

    function section(title, children) {
      var box = el("div", {
        style:
          "border-top:1px solid #e5e5e5;padding:14px 0 2px;margin-top:14px;",
      });
      box.appendChild(
        el("div", {
          text: title,
          style: "font-weight:700;margin-bottom:4px;",
        })
      );
      children.forEach(function (c) {
        box.appendChild(c);
      });
      return box;
    }

    var card = el("div", {
      role: "dialog",
      "aria-modal": "true",
      style:
        "background:#fff;color:#1b1b1b;max-width:560px;width:calc(100% - 32px);" +
        "max-height:calc(100vh - 48px);overflow:auto;border-radius:14px;" +
        "padding:22px 24px;box-shadow:0 18px 50px rgba(0,0,0,.35);box-sizing:border-box;",
    });
    var header = el("div", {
      style:
        "display:flex;justify-content:space-between;align-items:flex-start;gap:12px;",
    });
    header.appendChild(
      el("div", { text: t.title, style: "font-size:18px;font-weight:800;" })
    );
    var closeBtn = el("button", {
      text: "✕",
      "aria-label": t.close,
      style:
        "border:0;background:transparent;font-size:16px;cursor:pointer;color:#666;padding:2px 6px;",
    });
    closeBtn.addEventListener("click", closeModal);
    header.appendChild(closeBtn);
    card.appendChild(header);

    card.appendChild(
      el("div", {
        text: t.account,
        style: "margin-top:14px;font-size:12px;color:#666;",
      })
    );
    card.appendChild(accountRow);

    card.appendChild(
      section(t.appleTitle, [
        el("p", { text: t.appleBody, style: "margin:4px 0 10px;line-height:1.55;" }),
        download,
        el("p", {
          text: t.appleSteps,
          style: "margin:10px 0 0;line-height:1.55;color:#444;font-size:13px;",
        }),
        el("p", {
          text: t.appleTrustNote,
          style: "margin:8px 0 0;line-height:1.55;color:#444;font-size:13px;",
        }),
        el("p", {
          text: t.macNote,
          style: "margin:8px 0 0;line-height:1.55;color:#444;font-size:13px;",
        }),
      ])
    );
    card.appendChild(section(t.winTitle, [stepsList(t.winSteps)]));
    card.appendChild(
      section(t.androidTitle, [stepsList(t.androidSteps)])
    );
    card.appendChild(section(t.manualTitle, [stepsList(t.manual)]));

    var overlay = el("div", {
      id: MODAL_ID,
      style:
        "position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:99999;" +
        "display:flex;align-items:flex-start;justify-content:center;padding:24px 0;",
    });
    overlay.appendChild(card);
    overlay.addEventListener("click", function (e) {
      if (e.target === overlay) closeModal();
    });
    document.body.appendChild(overlay);
    document.addEventListener("keydown", onKey, true);
    refreshDownload();
  }

  /* --------------------------- injection ------------------------- */
  function makeNavButton(referenceEl) {
    var t = texts();
    var btn = document.createElement("button");
    btn.setAttribute(NAV_MARK, "1");
    btn.type = "button";
    btn.textContent = t.nav;
    if (referenceEl && referenceEl.className) {
      btn.className = referenceEl.className;
    }
    btn.style.cursor = "pointer";
    btn.style.textAlign = "left";
    btn.addEventListener("click", function (e) {
      e.preventDefault();
      openModal();
    });
    return btn;
  }

  function alreadyInjectedNear(container) {
    return !!(container && container.querySelector("[" + NAV_MARK + "]"));
  }

  function inject() {
    try {
      var path = window.location.pathname || "";
      // The R28 loader also lands in chunks the admin UI loads;
      // the entry belongs to the user webmail only.
      if (path.indexOf("/admin") !== -1) return;
      var anchors = document.querySelectorAll('a[href*="/settings"]');
      var i, a, href;
      if (path.indexOf("/settings") !== -1) {
        // Settings pages: the sub-navigation is a column of <button>
        // tabs (data-testid="settings-tab-*"), not links. Clone the
        // Account tab's classes so the entry looks native and sit
        // right after it (verified against Bulwark 1.22.1 DOM).
        var tab = document.querySelector(
          'button[data-testid="settings-tab-account"], ' +
            'button[data-testid="settings-tab-security"], ' +
            'button[data-testid="settings-tab-general"]'
        );
        if (tab && tab.parentElement && !alreadyInjectedNear(tab.parentElement)) {
          tab.after(makeNavButton(tab));
        }
      } else {
        // Elsewhere (mail view): sit next to the main Settings link.
        for (i = 0; i < anchors.length; i++) {
          a = anchors[i];
          href = a.getAttribute("href") || "";
          if (/\/settings\/?$/.test(href) && a.parentElement) {
            if (!alreadyInjectedNear(a.parentElement)) {
              a.parentElement.appendChild(makeNavButton(a));
            }
            break;
          }
        }
      }
    } catch (e) {
      /* never break the host UI */
    }
  }

  var scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.setTimeout(function () {
      scheduled = false;
      inject();
    }, 250);
  }

  function boot() {
    inject();
    var observer = new MutationObserver(schedule);
    observer.observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
    window.setInterval(inject, 3000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
