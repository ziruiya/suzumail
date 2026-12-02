import React, { useEffect, useMemo, useState } from "react";
import { api, navigate } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import { Spinner } from "../components/common.jsx";
import "./pages.css";

function addMonthsPreview(expiresAt, months, inGrace) {
  if (!expiresAt) return null;
  const base = new Date(expiresAt);
  const now = new Date();
  // §F 起算：有效期/宽限期内从原到期日延长；冻结期后从恢复时刻起算
  const start = inGrace || base > now ? base : now;
  const d = new Date(start);
  d.setMonth(d.getMonth() + months);
  return d;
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
  const [method] = useState("alipay");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState("");

  // 邮件确认链接 /renew?token=... → 绑定会话授权
  useEffect(() => {
    const token = new URLSearchParams(window.location.search).get("token");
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
    return addMonthsPreview(info.service_expires_at, selectedTerm.months, info.in_grace);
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
                  {formatMoney(info.monthly_minor, t)}（{t("renew.priceNow")}）
                </span>
              </div>
            </div>
            {info.in_grace ? (
              <div className="notice warning" style={{ marginTop: 16 }}>
                {t("renew.graceNotice")}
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
                    disabled={belowMin}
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
              disabled={creating}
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
