import React, { useEffect, useState } from "react";
import { api, navigate, LOGIN_URL, readAccessToken } from "../api.js";
import { useI18n } from "../i18n.jsx";
import { Logo, Spinner } from "../components/common.jsx";
import "./pages.css";

export function VerifyRecovery() {
  const { t } = useI18n();
  const [status, setStatus] = useState("doing");
  useEffect(() => {
    const token = readAccessToken();
    if (!token) {
      setStatus("fail");
      return;
    }
    api
      .confirmRecovery(token)
      .then(() => {
        setStatus("ok");
      })
      .catch(() => setStatus("fail"));
  }, []);
  return (
    <main className="wrap page">
      <div className="center-col narrow auth-col">
        <Logo size={48} />
        <h1 className="page-title">{t("verify.title")}</h1>
        {status === "doing" ? (
          <p className="muted">
            <Spinner small /> {t("verify.doing")}
          </p>
        ) : status === "ok" ? (
          <>
            <div className="notice success">{t("verify.ok")}</div>
            <p className="muted">{t("verify.okHint")}</p>
            <a className="btn btn-primary btn-block" href={LOGIN_URL}>
              {t("verify.goLogin")}
            </a>
            <button
              className="btn btn-secondary btn-block"
              onClick={() => navigate("/")}
            >
              {t("verify.backHome")}
            </button>
          </>
        ) : (
          <>
            <div className="notice danger">{t("verify.fail")}</div>
            <p className="muted">{t("verify.failHint")}</p>
            <a className="btn btn-primary btn-block" href={LOGIN_URL}>
              {t("verify.goLogin")}
            </a>
            <button
              className="btn btn-secondary btn-block"
              onClick={() => navigate("/")}
            >
              {t("verify.backHome")}
            </button>
          </>
        )}
      </div>
    </main>
  );
}

// 法务/帮助静态页（页脚只放真实存在的链接，UI-20）
const INFO = {
  "/terms": {
    zh: {
      title: "服务条款",
      body: [
        "SuzuMail 提供 @nopei.com 邮箱地址的付费租用服务。租用的是地址在租期内的使用权，不是买断。",
        "每个地址含 20GB 存储空间。租期自开通成功时刻起算，可按月、季、半年、三年续租。",
        "如果不续费，30天后会被清空数据，并且被重新售卖。宽限期为到期后 7 天（可登录收信、不可向外部发信），其后 23 天为冻结保留期（不可登录、拒收新信），满 30 天执行删除。",
        "禁止利用本服务发送垃圾邮件、钓鱼、恶意软件或其他违法用途；经核实可限制发信或封停账户。",
      ],
    },
    ja: {
      title: "利用規約",
      body: [
        "SuzuMail は @nopei.com メールアドレスの有料レンタルサービスです。レンタルは期間中の利用権であり、買取ではありません。",
        "各アドレスには 20GB のストレージが含まれます。期間は開通成功時点から起算し、月・3か月・半年・3年で更新できます。",
        "更新しない場合、30日後にデータが削除され、アドレスが再販売されます。猶予期間は期限後7日間（ログイン・受信可、外部送信不可）、その後23日間は凍結保持期間（ログイン不可、新規受信拒否）で、30日後に削除されます。",
        "迷惑メール、フィッシング、マルウェア等の違法な利用は禁止します。確認できた場合は送信制限やアカウント停止を行います。",
      ],
    },
    en: {
      title: "Terms of Service",
      body: [
        "SuzuMail rents @nopei.com email addresses for a fee. You rent the right to use an address during its term; it is not a purchase.",
        "Each address includes 20GB of storage. Terms start at successful activation and can be renewed monthly, quarterly, half-yearly or for three years.",
        "If you do not renew, your data will be deleted and the address resold 30 days after expiry. The first 7 days after expiry are a grace period (login and receiving allowed, no external sending), followed by a 23-day frozen retention period (no login, new mail rejected); deletion happens at day 30.",
        "Spam, phishing, malware and other unlawful use are prohibited; verified abuse may lead to sending restrictions or account suspension.",
      ],
    },
  },
  "/privacy": {
    zh: {
      title: "隐私政策",
      body: [
        "我们收集完成订单与提供服务所必需的信息：所租地址、恢复邮箱、订单与支付状态、服务期限。",
        "恢复邮箱只用于账户安全、订单与生命周期通知，不默认用于营销。",
        "支付经第三方支付服务处理，我们不保存银行卡或支付密码。",
        "邮件内容属于用户，我们不以广告目的读取或出售用户数据。",
      ],
    },
    ja: {
      title: "プライバシーポリシー",
      body: [
        "注文とサービス提供に必要な情報（レンタルアドレス、復旧用メールアドレス、注文・支払い状況、サービス期間）を収集します。",
        "復旧用メールアドレスはアカウントの安全、注文とライフサイクルの通知にのみ使い、既定でマーケティングには使いません。",
        "支払いは第三者の決済サービスが処理し、カード情報や支払いパスワードは保存しません。",
        "メールの内容はユーザーのものであり、広告目的で読んだりユーザーデータを販売したりしません。",
      ],
    },
    en: {
      title: "Privacy Policy",
      body: [
        "We collect what is needed to fulfil orders and run the service: the rented address, recovery email, order and payment status, and service term.",
        "The recovery email is used only for account security, order and lifecycle notices — not for marketing by default.",
        "Payments are processed by a third-party payment service; we do not store card details or payment passwords.",
        "Your mail content is yours. We do not read it for advertising or sell user data.",
      ],
    },
  },
  "/refund-policy": {
    zh: {
      title: "退款政策",
      body: [
        "原则上不支持无理由退款。",
        "以下情形必须退款：地址未能开通、重复收款、服务方责任导致无法使用、以及法律规定的情形。",
        "退款按原支付渠道退回；已确认重复付款的多余款项进入退款处理，不会重复交付权益。",
      ],
    },
    ja: {
      title: "返金ポリシー",
      body: [
        "原則として、理由のない返金には対応しません。",
        "次の場合は必ず返金します：アドレスが開通しなかった場合、二重請求、サービス側の責任で利用できない場合、法令で定められた場合。",
        "返金は元の支払い方法で行います。二重支払いの余分な金額は返金処理され、権利が二重に付与されることはありません。",
      ],
    },
    en: {
      title: "Refund Policy",
      body: [
        "As a rule, we do not offer refunds without cause.",
        "Refunds are always given when: the address could not be activated, you were charged twice, the service is unusable due to our fault, or the law requires it.",
        "Refunds go back through the original payment channel. Duplicate payments are refunded and never grant duplicate entitlements.",
      ],
    },
  },
  "/help": {
    zh: {
      title: "使用帮助",
      body: [
        "如何租用：在首页输入想要的邮箱名，查询可租用后进入购买页，设置密码并验证恢复邮箱，付款成功后自动开通。",
        "登录邮箱：开通后在 login.nopei.com 使用所租地址与购买时设置的密码登录。",
        "忘记密码：经售卖站「忘记密码」页向恢复邮箱申请重置链接。",
        "续租：在「续租」页经恢复邮箱确认身份后选择时长付款。",
        "联系支持：如遇开通异常，请保存订单号，并通过开通通知邮件的回复渠道联系支持。",
      ],
    },
    ja: {
      title: "ヘルプ",
      body: [
        "レンタルの流れ：ホームで希望のメール名を検索し、レンタル可能なら購入ページでパスワード設定と復旧用メールの認証を行い、支払い完了後に自動で開通します。",
        "ログイン：開通後、login.nopei.com でアドレスと購入時のパスワードでログインします。",
        "パスワードを忘れた場合：販売サイトの「パスワードをお忘れの方」から復旧用メールへ再設定リンクを申請します。",
        "更新：「更新」ページで復旧用メールによる本人確認後、期間を選んで支払います。",
        "サポート連絡先：開通異常の場合は注文番号を保存し、開通通知メールへの返信でサポートへ連絡してください。",
      ],
    },
    en: {
      title: "Help",
      body: [
        "How to rent: search a name on the home page; if available, set a password and verify a recovery email on the checkout page; the mailbox activates automatically after payment.",
        "Login: after activation, log in at login.nopei.com with your rented address and the password you set.",
        "Forgot password: request a reset link to your recovery email from the Forgot password page.",
        "Renewal: confirm your identity via the recovery email on the Renew page, choose a term and pay.",
        "Contact support: for activation issues, keep your order number and reply to the activation notice email.",
      ],
    },
  },
  "/licenses": {
    zh: {
      title: "开源许可与源代码",
      body: [
        "SuzuMail 邮件服务器基于 Stalwart（AGPL-3.0）构建。按 AGPL 要求，本服务的对应源代码可在代码仓库获取：github.com/ziruiya/suzumail。",
        "售卖站与邮件服务中使用的其他开源组件的许可声明随源代码一并提供。",
      ],
    },
    ja: {
      title: "オープンソースライセンスとソースコード",
      body: [
        "SuzuMail のメールサーバーは Stalwart（AGPL-3.0）を基に構築されています。AGPL の定めにより、対応するソースコードはリポジトリで入手できます：github.com/ziruiya/suzumail。",
        "販売サイトとメールサービスで使う他のオープンソース部品のライセンスはソースコードに同梱されています。",
      ],
    },
    en: {
      title: "Open-source licenses & source code",
      body: [
        "The SuzuMail mail server is built on Stalwart (AGPL-3.0). As required by the AGPL, the corresponding source code is available in the repository: github.com/ziruiya/suzumail.",
        "License notices for other open-source components used by the sales site and mail service ship with the source code.",
      ],
    },
  },
};

export function InfoPage({ path }) {
  const { lang } = useI18n();
  const entry = INFO[path];
  if (!entry) return null;
  const content = entry[lang] || entry.zh;
  return (
    <main className="wrap page">
      <div className="center-col" style={{ maxWidth: 760 }}>
        <h1 className="page-title">{content.title}</h1>
        {content.body.map((p, i) => (
          <p key={i}>{p}</p>
        ))}
        {path === "/help" ? (
          <p>
            <a href={LOGIN_URL}>login.nopei.com</a>
          </p>
        ) : null}
      </div>
    </main>
  );
}
