import React, { useEffect, useRef, useState } from "react";
import { useI18n, LANGS } from "../i18n.jsx";
import { LOGIN_URL, navigate } from "../api.js";
import bellUrl from "../assets/branding/suzu-bell.svg";
import "./components.css";

export function Logo({ size = 32 }) {
  return (
    <span className="logo" style={{ width: size, height: size }}>
      <img src={bellUrl} alt="" width={size} height={size} />
    </span>
  );
}

export function Header() {
  const { t, lang, setLang } = useI18n();
  return (
    <header className="site-header">
      <div className="wrap header-in">
        <a
          className="brand"
          href="/"
          onClick={(e) => {
            e.preventDefault();
            navigate("/");
          }}
        >
          <Logo size={32} />
          <span className="brand-name">SuzuMail</span>
        </a>
        <div className="header-actions">
          <select
            className="lang-select"
            aria-label="Language"
            value={lang}
            onChange={(e) => setLang(e.target.value)}
          >
            {LANGS.map((l) => (
              <option key={l.code} value={l.code}>
                {l.label}
              </option>
            ))}
          </select>
          <a className="header-link" href="/renew" onClick={(e) => { e.preventDefault(); navigate("/renew"); }}>
            {t("nav.renew")}
          </a>
          <a className="btn btn-primary header-login" href={LOGIN_URL}>
            {t("nav.login")}
          </a>
        </div>
      </div>
    </header>
  );
}

export function Footer() {
  const { t } = useI18n();
  const go = (path) => (e) => {
    e.preventDefault();
    navigate(path);
  };
  return (
    <footer className="site-footer">
      <div className="wrap footer-grid">
        <div className="footer-brand">
          <div className="brand">
            <Logo size={24} />
            <span className="brand-name">SuzuMail</span>
          </div>
          <p className="small muted">{t("footer.about")}</p>
        </div>
        <nav>
          <h4>{t("footer.product")}</h4>
          <a href="/" onClick={go("/")}>{t("footer.rent")}</a>
          <a href="/#featured" onClick={go("/#featured")}>{t("footer.featured")}</a>
          <a href={LOGIN_URL}>{t("footer.login")}</a>
          <a href="/renew" onClick={go("/renew")}>{t("footer.renew")}</a>
        </nav>
        <nav>
          <h4>{t("footer.support")}</h4>
          <a href="/help" onClick={go("/help")}>{t("footer.help")}</a>
          <a href="/forgot-password" onClick={go("/forgot-password")}>{t("footer.forgot")}</a>
          <a href="/help#contact" onClick={go("/help")}>{t("footer.contact")}</a>
        </nav>
        <nav>
          <h4>{t("footer.legal")}</h4>
          <a href="/terms" onClick={go("/terms")}>{t("footer.terms")}</a>
          <a href="/privacy" onClick={go("/privacy")}>{t("footer.privacy")}</a>
          <a href="/refund-policy" onClick={go("/refund-policy")}>{t("footer.refund")}</a>
        </nav>
        <nav>
          <h4>{t("footer.open")}</h4>
          <a href="/licenses" onClick={go("/licenses")}>{t("footer.licenses")}</a>
        </nav>
      </div>
      <div className="wrap footer-bottom small muted">© {t("footer.rights")}</div>
    </footer>
  );
}

export function Spinner({ small }) {
  return <span className={`spinner${small ? " small" : ""}`} aria-hidden="true" />;
}

// 密码输入（UI-17）：独立可见切换、支持粘贴与密码管理器、四段强度条（仅辅助反馈）
export function PasswordField({
  id, label, value, onChange, error, autoComplete = "new-password",
}) {
  const { t } = useI18n();
  const [visible, setVisible] = useState(false);
  const strength = passwordStrength(value);
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <div className="pw-wrap">
        <input
          id={id}
          className={`input${error ? " error" : ""}`}
          type={visible ? "text" : "password"}
          value={value}
          autoComplete={autoComplete}
          onChange={(e) => onChange(e.target.value)}
        />
        <button
          type="button"
          className="pw-eye"
          aria-label={visible ? "Hide password" : "Show password"}
          aria-pressed={visible}
          onClick={() => setVisible((v) => !v)}
        >
          {visible ? (
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M9.88 9.88a3 3 0 1 0 4.24 4.24" />
              <path d="M10.73 5.08A10.4 10.4 0 0 1 12 5c7 0 10 7 10 7a13.2 13.2 0 0 1-1.67 2.68" />
              <path d="M6.61 6.61A13.5 13.5 0 0 0 2 12s3 7 10 7a9.7 9.7 0 0 0 5.39-1.61" />
              <line x1="2" y1="2" x2="22" y2="22" />
            </svg>
          ) : (
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z" />
              <circle cx="12" cy="12" r="3" />
            </svg>
          )}
        </button>
      </div>
      {value ? (
        <div className="pw-strength" aria-hidden="true">
          {[1, 2, 3, 4].map((i) => (
            <span key={i} className={`seg${i <= strength ? " on" : ""}`} />
          ))}
          <span className="small muted">{t(`checkout.strength.${strength}`)}</span>
        </div>
      ) : null}
      {error ? <div className="field-error">{error}</div> : null}
    </div>
  );
}

export function passwordStrength(pw) {
  if (!pw) return 1;
  let score = 1;
  if (pw.length >= 12) score += 1;
  if (pw.length >= 16) score += 1;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw) && /\d/.test(pw)) score += 1;
  else if (/[^A-Za-z0-9]/.test(pw) && pw.length >= 12) score += 1;
  return Math.min(4, score);
}

// 倒计时（UI-16）：按服务端 expires_at 计算，不按页面打开时间
export function useCountdown(expiresAt) {
  const [remain, setRemain] = useState(null);
  const ref = useRef(null);
  ref.current = expiresAt;
  useEffect(() => {
    if (!expiresAt) {
      setRemain(null);
      return undefined;
    }
    const tick = () => {
      const left = Math.max(
        0,
        Math.floor((new Date(ref.current).getTime() - Date.now()) / 1000)
      );
      setRemain(left);
    };
    tick();
    const timer = setInterval(tick, 500);
    return () => clearInterval(timer);
  }, [expiresAt]);
  return remain;
}

export function formatClock(totalSeconds) {
  const m = Math.floor(totalSeconds / 60);
  const s = totalSeconds % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}
