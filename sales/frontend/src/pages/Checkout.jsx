import React, { useEffect, useMemo, useState } from "react";
import { api, navigate } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import {
  PasswordField, Spinner, formatClock, useCountdown,
} from "../components/common.jsx";
import "./pages.css";

function readCheckoutName() {
  const params = new URLSearchParams(window.location.search);
  const fromUrl = params.get("name");
  if (fromUrl) return fromUrl;
  try {
    return sessionStorage.getItem("suzu-checkout-name") || "";
  } catch {
    return "";
  }
}

export default function Checkout() {
  const { t } = useI18n();
  const [name] = useState(readCheckoutName);
  const [avail, setAvail] = useState(null);
  const [loadError, setLoadError] = useState("");
  const [termCode, setTermCode] = useState("month");
  const [password, setPassword] = useState("");
  const [password2, setPassword2] = useState("");
  const [recoveryEmail, setRecoveryEmail] = useState("");
  const [identityId, setIdentityId] = useState("");
  const [verified, setVerified] = useState(false);
  const [verifyBusy, setVerifyBusy] = useState(false);
  const [verifySent, setVerifySent] = useState(false);
  const [agreed, setAgreed] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState("");
  const [preclaim, setPreclaim] = useState(null);
  const remain = useCountdown(preclaim?.expires_at || null);

  const loadAvailability = () => {
    if (!name) return;
    api
      .availability(name)
      .then((d) => {
        if (d.status === "available") setAvail(d);
        else if (d.status === "occupied") setLoadError(t("checkout.occupied"));
        else if (d.status === "invalid") setLoadError(t("home.invalid"));
        else setLoadError(t("checkout.stale"));
      })
      .catch(() => setLoadError(t("common.loadFailed")));
  };

  useEffect(() => {
    loadAvailability();
    api
      .session()
      .then((s) => {
        if (s.preclaim && s.preclaim.name === name) setPreclaim(s.preclaim);
        if (s.recovery_email) {
          setRecoveryEmail(s.recovery_email);
          setVerified(Boolean(s.recovery_verified));
        }
        if (s.recovery_identity_id) setIdentityId(s.recovery_identity_id);
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name]);

  // 已验证状态只认服务端会话视图（UI-02）：session 接口返回的
  // recovery_verified 是唯一依据，不从 sessionStorage 推断。
  useEffect(() => {
    try {
      sessionStorage.removeItem("suzu-recovery-identity");
    } catch { /* ignore */ }
  }, []);

  // 最低租期（UI-01）：默认选中第一个合法租期
  useEffect(() => {
    if (!avail) return;
    const min = avail.minimum_term_months || 1;
    const legal = (avail.terms || []).filter((x) => x.months >= min);
    if (legal.length && !legal.some((x) => x.term_code === termCode)) {
      setTermCode(legal[0].term_code);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [avail]);

  const selectedTerm = useMemo(
    () => (avail?.terms || []).find((x) => x.term_code === termCode) || null,
    [avail, termCode]
  );

  const passwordError =
    password && password2 && password !== password2
      ? t("checkout.passwordMismatch")
      : "";

  const canSubmit =
    Boolean(avail) &&
    Boolean(selectedTerm) &&
    selectedTerm.months >= (avail?.minimum_term_months || 1) &&
    verified &&
    Boolean(identityId) &&
    password.length >= 12 &&
    password === password2 &&
    agreed &&
    !submitting &&
    !(preclaim && remain === 0);

  const sendVerify = async () => {
    setFormError("");
    setVerifyBusy(true);
    try {
      const r = await api.startRecovery(recoveryEmail.trim());
      setIdentityId(r.identity_id);
      if (r.verified) setVerified(true);
      else setVerifySent(true);
    } catch {
      setFormError(t("checkout.recoveryRequired"));
    } finally {
      setVerifyBusy(false);
    }
  };

  const submit = async () => {
    setFormError("");
    setSubmitting(true);
    try {
      let idem = "";
      try {
        idem = sessionStorage.getItem("suzu-idem") || "";
        if (!idem) {
          idem = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
          sessionStorage.setItem("suzu-idem", idem);
        }
      } catch { /* ignore */ }
      const order = await api.createOrder({
        name,
        term_code: termCode,
        password,
        password_confirm: password2,
        recovery_identity_id: identityId,
        idempotency_key: `web-${idem}-${name}-${termCode}`,
        terms_accepted: agreed,
      });
      try {
        sessionStorage.removeItem("suzu-idem");
      } catch { /* ignore */ }
      navigate(`/payment?order_no=${encodeURIComponent(order.order_no)}`);
    } catch (err) {
      const map = {
        OCCUPIED: t("checkout.occupied"),
        STALE: t("checkout.stale"),
        CAPACITY: t("checkout.capacity"),
        SALES_CLOSED: t("checkout.capacity"),
        PASSWORD_POLICY: t("checkout.passwordWeak"),
        PASSWORD_MISMATCH: t("checkout.passwordMismatch"),
        RECOVERY_UNVERIFIED: t("checkout.recoveryRequired"),
      };
      setFormError(map[err.code] || t("checkout.genericError"));
      setSubmitting(false);
    }
  };

  if (!name) {
    return (
      <main className="wrap page">
        <div className="notice danger">{t("home.invalid")}</div>
        <a href="/" onClick={(e) => { e.preventDefault(); navigate("/"); }}>
          {t("checkout.backToSearch")}
        </a>
      </main>
    );
  }

  return (
    <main className="wrap page">
      <a className="small" href="/" onClick={(e) => { e.preventDefault(); navigate("/"); }}>
        ← {t("checkout.backToSearch")}
      </a>
      <h1 className="page-title">{t("checkout.title")}</h1>
      {loadError ? <div className="notice danger">{loadError}</div> : null}
      {!avail && !loadError ? <p className="muted">{t("common.loading")}</p> : null}
      {avail ? (
        <div className="checkout-grid">
          <div className="checkout-form">
            <section className="checkout-block">
              <div className="small muted">{t("checkout.address")}</div>
              <div className="checkout-address">{avail.address}</div>
              <div className="small muted">
                {t("checkout.baseMonthly")} {formatMoney(avail.monthly_minor, t)}
              </div>
              {preclaim ? (
                <div
                  className={`claim-bar${remain !== null && remain <= 60 ? " urgent" : ""}`}
                  role="status"
                >
                  {remain === 0
                    ? t("checkout.claimExpired")
                    : remain !== null && remain <= 60
                      ? t("checkout.claimCountdownUrgent", { time: formatClock(remain) })
                      : t("checkout.claimCountdown", { time: formatClock(remain ?? 0) })}
                  {remain === 0 ? (
                    <>
                      {" "}
                      <button
                        type="button"
                        className="link-btn"
                        onClick={() => window.location.reload()}
                      >
                        {t("checkout.recheck")}
                      </button>
                    </>
                  ) : null}
                </div>
              ) : null}
            </section>

            <section className="checkout-block">
              <h3>{t("checkout.term")}</h3>
              <div className="term-grid" role="radiogroup" aria-label={t("checkout.term")}>
                {avail.terms.map((term) => {
                  const offPct = Math.round((10000 - term.discount_bps) / 100);
                  const belowMin = term.months < (avail.minimum_term_months || 1);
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
                          ? ` · ${t("checkout.minTerm", { n: avail.minimum_term_months })}`
                          : ""}
                      </span>
                      <span className="term-total num">{formatMoney(term.total_minor, t)}</span>
                    </button>
                  );
                })}
              </div>
            </section>

            <section className="checkout-block">
              <h3>{t("checkout.password")}</h3>
              <PasswordField
                id="pw1"
                label={t("checkout.password")}
                value={password}
                onChange={setPassword}
              />
              <div className="field-hint" style={{ marginTop: -12, marginBottom: 16 }}>
                {t("checkout.passwordHint")}
              </div>
              <PasswordField
                id="pw2"
                label={t("checkout.passwordConfirm")}
                value={password2}
                onChange={setPassword2}
                error={passwordError}
              />
            </section>

            <section className="checkout-block">
              <h3>{t("checkout.recovery")}</h3>
              <div className="field">
                <label htmlFor="recovery-email">{t("checkout.recovery")}</label>
                <input
                  id="recovery-email"
                  className="input"
                  type="email"
                  autoComplete="email"
                  value={recoveryEmail}
                  disabled={verified}
                  onChange={(e) => setRecoveryEmail(e.target.value)}
                />
                <div className="field-hint">{t("checkout.recoveryHint")}</div>
              </div>
              {verified ? (
                <div className="notice success">✓ {t("checkout.verified")}</div>
              ) : (
                <>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={verifyBusy || !recoveryEmail}
                    onClick={sendVerify}
                  >
                    {verifyBusy ? <Spinner small /> : null}
                    {verifyBusy ? t("checkout.sending") : t("checkout.sendVerify")}
                  </button>
                  {verifySent ? (
                    <div className="notice neutral" style={{ marginTop: 12 }}>
                      {t("checkout.verifySent")}
                    </div>
                  ) : null}
                </>
              )}
            </section>

            <section className="checkout-block">
              <h3>{t("checkout.terms")}</h3>
              <label className="agree-row">
                <input
                  type="checkbox"
                  checked={agreed}
                  onChange={(e) => setAgreed(e.target.checked)}
                />
                <span>{t("checkout.termsAgree")}</span>
              </label>
              <p className="small-print">{t("checkout.smallPrint")}</p>
            </section>

            {formError ? <div className="notice danger">{formError}</div> : null}
          </div>

          <aside className="checkout-summary card">
            <h3>{t("checkout.summary")}</h3>
            <div className="summary-row">
              <span className="muted">{avail.address}</span>
            </div>
            <div className="summary-row">
              <span>{t("checkout.term")}</span>
              <span>{selectedTerm ? t(`checkout.term.${selectedTerm.term_code}`) : "-"}</span>
            </div>
            <div className="summary-row total">
              <span>{t("checkout.total")}</span>
              <span className="summary-total num">
                {selectedTerm ? formatMoney(selectedTerm.total_minor, t) : "-"}
              </span>
            </div>
            <button
              className="btn btn-primary btn-large btn-block"
              disabled={!canSubmit}
              onClick={submit}
            >
              {submitting ? <Spinner small /> : null}
              {submitting ? t("checkout.creating") : t("checkout.payNow")}
            </button>
          </aside>
        </div>
      ) : null}

      {/* 移动端吸底栏（UI-08）：金额＋确认并支付，不遮挡输入 */}
      {avail ? (
        <div className="sticky-bar">
          <span className="num sticky-amount">
            {selectedTerm ? formatMoney(selectedTerm.total_minor, t) : ""}
          </span>
          <button className="btn btn-primary" disabled={!canSubmit} onClick={submit}>
            {t("checkout.payNow")}
          </button>
        </div>
      ) : null}
    </main>
  );
}
