import React, { useEffect, useMemo, useState } from "react";
import { api, navigate, readAccessToken } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import { Spinner } from "../components/common.jsx";
import "./pages.css";

function addMonthsPreview(info, months) {
  if (!info.service_expires_at || info.lifecycle_status === "DELETED") return null;
  const expiry = new Date(info.service_expires_at);
  const now = new Date();
  const continuous = info.in_grace || expiry > now;
  const base = continuous ? expiry : now;
  const anchor = continuous && info.service_anchor_at ? new Date(info.service_anchor_at) : base;
  // §F / SALES-06：以 JST 墙钟计算自然月，沿用原日期锚点。
  const jstOffset = 9 * 60 * 60 * 1000;
  const jstBase = new Date(base.getTime() + jstOffset);
  const jstAnchor = new Date(anchor.getTime() + jstOffset);
  const targetMonth = jstBase.getUTCMonth() + months;
  const lastDay = new Date(Date.UTC(jstBase.getUTCFullYear(), targetMonth + 1, 0)).getUTCDate();
  jstBase.setUTCMonth(targetMonth, Math.min(jstAnchor.getUTCDate(), lastDay));
  return new Date(jstBase.getTime() - jstOffset);
}

export default function Renew() {
  const { t } = useI18n();
  const [address, setAddress] = useState("");
  const [sending, setSending] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const [rateLimited, setRateLimited] = useState(false);
  const [info, setInfo] = useState(null);
  const [linkError, setLinkError] = useState("");
  const [termCode, setTermCode] = useState("month");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState("");
  const lifecycleNotice = {
    GRACE: "renew.graceNotice",
    SUSPENDED: "renew.retentionNotice",
    DELETION_PENDING: "renew.deletionNotice",
    DELETED: "renew.deletedNotice",
  }[info?.lifecycle_status];
  // 删除执行未决（EXECUTING / UNKNOWN / MANUAL）：明确提示暂不可续租
  // 并禁用付款入口（后端 renewal_info.deletion_blocked）。
  const deletionBlocked = !!info?.deletion_blocked;

  // 邮件确认链接 /renew?token=... → 绑定会话授权
  useEffect(() => {
    const token = readAccessToken() || null;
    if (!token) {
      // 已有授权时直接读信息
      api.renewalInfo().then(setInfo).catch(() => {});
      return;
    }
    api
      .renewalBind(token)
      .then((data) => {
        setInfo(data);
        window.history.replaceState({}, "", "/renew");
      })
      .catch(() => setLinkError(t("renew.invalidLink")));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const send = async () => {
    setSending(true);
    setRateLimited(false);
    try {
      await api.renewalAccess(address.trim());
      setAccepted(true);
    } catch (err) {
      if (err.status === 429) setRateLimited(true);
      else setAccepted(true); // 统一受理口径：不披露账户是否存在
    } finally {
      setSending(false);
    }
  };

  const selectedTerm = useMemo(
    () => (info?.terms || []).find((x) => x.term_code === termCode) || null,
    [info, termCode]
  );

  // 最低租期（UI-01）：默认选中第一个合法租期
  useEffect(() => {
    if (!info) return;
    const min = info.minimum_term_months || 1;
    const legal = (info.terms || []).filter((x) => x.months >= min);
    if (legal.length && !legal.some((x) => x.term_code === termCode)) {
      setTermCode(legal[0].term_code);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [info]);
  const newExpiry = useMemo(() => {
    if (!info || !selectedTerm) return null;
    return addMonthsPreview(info, selectedTerm.months);
  }, [info, selectedTerm]);

  const create = async () => {
    setCreating(true);
    setFormError("");
    try {
      let idem = "";
      try {
        idem = sessionStorage.getItem("suzu-renew-idem") || "";
        if (!idem) {
          idem = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
          sessionStorage.setItem("suzu-renew-idem", idem);
        }
      } catch { /* ignore */ }
      const order = await api.renewalOrder({
        term_code: termCode,
        idempotency_key: `web-renew-${idem}`,
      });
      navigate(`/payment?order_no=${encodeURIComponent(order.order_no)}`);
    } catch (err) {
      if (err.code === "SESSION") setFormError(t("renew.sessionExpired"));
      else setFormError(t("checkout.genericError"));
      setCreating(false);
    }
  };

  return (
    <main className="wrap page">
      <div className="center-col">
        <h1 className="page-title">{t("renew.title")}</h1>
        {linkError ? <div className="notice danger">{linkError}</div> : null}
        {!info ? (
          <>
            <p className="muted">{t("renew.intro")}</p>
            <div className="field">
              <label htmlFor="renew-address">{t("renew.addressLabel")}</label>
              <input
                id="renew-address"
                className="input"
                type="email"
                autoComplete="email"
                placeholder="name@nopei.com"
                value={address}
                onChange={(e) => setAddress(e.target.value)}
              />
            </div>
            {accepted ? (
              <div className="notice success">{t("renew.accepted")}</div>
            ) : null}
            {rateLimited ? (
              <div className="notice warning">{t("renew.rateLimited")}</div>
            ) : null}
            <button
              className="btn btn-primary btn-block"
              disabled={sending || !address}
              onClick={send}
            >
              {sending ? <Spinner small /> : null}
              {sending ? t("renew.sending") : t("renew.send")}
            </button>
          </>
        ) : (
          <>
            <div className="card result-card">
              <div className="summary-row">
                <span className="muted">{t("payment.address")}</span>
                <span>{info.address}</span>
              </div>
              <div className="summary-row">
                <span className="muted">{t("renew.expiresAt")}</span>
                <span className="num">{info.service_expires_jst || "-"}</span>
              </div>
              <div className="summary-row">
                <span className="muted">{t("renew.monthly")}</span>
                <span className="num">
                  {formatMoney(info.monthly_minor, t)}（{t({ locked: "renew.priceLocked", pending_verification: "renew.pricePending" }[info.price_lock_status] ?? "renew.priceNow")}）
                </span>
              </div>
              {info.lifecycle_status === "SUSPENDED" && info.restore_starts_jst ? (
                <div className="summary-row">
                  <span className="muted">{t("renew.restoreStartsAt")}</span>
                  <span className="num">{info.restore_starts_jst}</span>
                </div>
              ) : null}
            </div>
            {info.lifecycle_status === "SUSPENDED" && info.restore_starts_jst ? (
              <p className="small muted" style={{ marginTop: 8 }}>
                {t("renew.restoreStartNote")}
              </p>
            ) : null}
            {lifecycleNotice ? (
              <div className="notice warning" style={{ marginTop: 16 }}>
                {t(lifecycleNotice)}
              </div>
            ) : null}
            {deletionBlocked ? (
              <div className="notice danger" style={{ marginTop: 16 }}>
                {t("renew.deletionBlocked")}
              </div>
            ) : null}
            <h3 style={{ marginTop: 24 }}>{t("checkout.term")}</h3>
            <div className="term-grid" role="radiogroup" aria-label={t("checkout.term")}>
              {info.terms.map((term) => {
                const offPct = Math.round((10000 - term.discount_bps) / 100);
                const belowMin = term.months < (info.minimum_term_months || 1);
                return (
                  <button
                    type="button"
                    key={term.term_code}
                    role="radio"
                    aria-checked={termCode === term.term_code}
                    disabled={belowMin || deletionBlocked}
                    className={`term-card${termCode === term.term_code ? " selected" : ""}${belowMin ? " disabled" : ""}`}
                    onClick={() => setTermCode(term.term_code)}
                  >
                    <span className="term-name">{t(`checkout.term.${term.term_code}`)}</span>
                    <span className="term-months small muted">
                      {t("checkout.months", { n: term.months })}
                      {offPct > 0 ? ` · ${t("checkout.discount", { pct: offPct })}` : ""}
                      {belowMin
                        ? ` · ${t("checkout.minTerm", { n: info.minimum_term_months })}`
                        : ""}
                    </span>
                    <span className="term-total num">{formatMoney(term.total_minor, t)}</span>
                  </button>
                );
              })}
            </div>
            {newExpiry ? (
              <p className="small muted">
                {t("renew.newExpiry")}：
                <span className="num">
                  {newExpiry.toLocaleString("ja-JP", { timeZone: "Asia/Tokyo" })} JST
                </span>
              </p>
            ) : null}
            {formError ? <div className="notice danger">{formError}</div> : null}
            <button
              className="btn btn-primary btn-large btn-block"
              disabled={creating || deletionBlocked || info.lifecycle_status === "DELETED"}
              onClick={create}
            >
              {creating ? <Spinner small /> : null}
              {creating ? t("renew.creating") : t("renew.confirm")}
              {selectedTerm ? ` · ${formatMoney(selectedTerm.total_minor, t)}` : ""}
            </button>
          </>
        )}
      </div>
    </main>
  );
}
