import React, { useEffect, useRef, useState } from "react";
import { api, navigate } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import { Spinner } from "../components/common.jsx";
import "./pages.css";

const NAME_RE = /^[a-z0-9]+(?:[.-][a-z0-9]+)*$/;

export default function Home() {
  const { t } = useI18n();
  const [name, setName] = useState("");
  // result: null | {kind: 'querying'|'available'|'occupied'|'invalid'|'failed'|'stale', data}
  const [result, setResult] = useState(null);
  const [cards, setCards] = useState(null);
  const [cardBusy, setCardBusy] = useState("");
  const [cardGone, setCardGone] = useState({});
  const versionRef = useRef(0);
  const abortRef = useRef(null);
  const slowTimerRef = useRef(null);

  useEffect(() => {
    api
      .featured()
      .then((d) => setCards(d.cards || []))
      .catch(() => setCards([]));
  }, []);

  useEffect(() => {
    if (window.location.hash === "#featured") {
      document.getElementById("featured")?.scrollIntoView();
    }
  }, [cards]);

  const runQuery = (value) => {
    const version = ++versionRef.current;
    if (abortRef.current) abortRef.current.abort();
    if (slowTimerRef.current) clearTimeout(slowTimerRef.current);
    const normalized = value.trim().toLowerCase();
    if (!normalized) {
      setResult(null);
      return;
    }
    if (normalized.length > 32 || !NAME_RE.test(normalized)) {
      setResult({ kind: "invalid" });
      return;
    }
    // 超 150ms 未返回才显示「正在查询…」（UI-21，快速返回不闪动画）
    slowTimerRef.current = setTimeout(() => {
      if (versionRef.current === version) setResult({ kind: "querying" });
    }, 150);
    const controller = new AbortController();
    abortRef.current = controller;
    api
      .availability(normalized, controller.signal)
      .then((data) => {
        if (versionRef.current !== version) return; // 旧响应不得覆盖当前输入
        if (slowTimerRef.current) clearTimeout(slowTimerRef.current);
        if (data.status === "available") setResult({ kind: "available", data });
        else if (data.status === "occupied") setResult({ kind: "occupied" });
        else if (data.status === "invalid") setResult({ kind: "invalid" });
        else setResult({ kind: "failed" });
      })
      .catch((err) => {
        if (err.name === "AbortError") return;
        if (versionRef.current !== version) return;
        if (slowTimerRef.current) clearTimeout(slowTimerRef.current);
        setResult({ kind: "failed" });
      });
  };

  const onInput = (e) => {
    const value = e.target.value;
    setName(value);
    // 输入一变立即撤销旧结果与购买入口（UI-14/UI-21）
    setResult(null);
    versionRef.current += 1;
    if (abortRef.current) abortRef.current.abort();
  };

  useEffect(() => {
    if (!name) return undefined;
    const timer = setTimeout(() => runQuery(name), 350); // 停输 350ms 防抖
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name]);

  const goCheckout = (target) => {
    try {
      sessionStorage.setItem("suzu-checkout-name", target);
    } catch { /* ignore */ }
    navigate(`/checkout?name=${encodeURIComponent(target)}`);
  };

  const rentCard = async (card) => {
    setCardBusy(card.name);
    try {
      await api.preclaim(card.name); // 点击即预锁（§I-04）
      goCheckout(card.name);
    } catch {
      // 竞态失败：禁用并移除卡片，统一「已被占用」口径
      setCardGone((g) => ({ ...g, [card.name]: true }));
      setCardBusy("");
    }
  };

  const visibleCards = (cards || []).filter((c) => !cardGone[c.name]);

  return (
    <main>
      <section className="hero">
        <div className="wrap hero-in">
          <h1 className="hero-title">{t("home.title")}</h1>
          <p className="hero-sub">{t("home.subtitle")}</p>
          <div className="big-search" role="search">
            <svg className="big-search-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <rect x="2" y="4" width="20" height="16" rx="2" />
              <path d="m22 7-10 6L2 7" />
            </svg>
            <input
              className="big-search-input num"
              value={name}
              onChange={onInput}
              placeholder={t("home.input.placeholder")}
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck="false"
              aria-label={t("home.input.placeholder")}
            />
            <span className="big-search-suffix">@nopei.com</span>
            {result?.kind === "querying" ? (
              <span className="big-search-spin"><Spinner small /></span>
            ) : null}
          </div>
          <div className="search-result" aria-live="polite">
            {result?.kind === "querying" ? (
              <span className="muted">{t("home.querying")}</span>
            ) : null}
            {result?.kind === "available" ? (
              <div className="result-available">
                <div className="result-price">
                  <span className="ok-mark" aria-hidden="true">✓</span>
                  <span className="ok-text">{t("home.available")}</span>
                  <span className="price-big num">
                    {formatMoney(result.data.monthly_minor, t)}
                  </span>
                  <span className="muted">
                    {t("home.perMonth")} ·{" "}
                    {(result.data.minimum_term_months || 1) > 1
                      ? t("home.minTermFrom", { n: result.data.minimum_term_months })
                      : t("home.monthlyRentable")}
                  </span>
                </div>
                <button
                  className="btn btn-primary"
                  onClick={() => goCheckout(result.data.name)}
                >
                  {t("home.next")}
                </button>
              </div>
            ) : null}
            {result?.kind === "occupied" ? (
              <span className="taken-text">✕ {t("home.occupied")}</span>
            ) : null}
            {result?.kind === "invalid" ? (
              <span className="taken-text">{t("home.invalid")}</span>
            ) : null}
            {result?.kind === "failed" ? (
              <span className="taken-text">
                {t("home.queryFailed")}{" "}
                <button type="button" className="link-btn" onClick={() => runQuery(name)}>
                  {t("home.retry")}
                </button>
              </span>
            ) : null}
          </div>
        </div>
      </section>

      {visibleCards.length > 0 ? (
        <section className="wrap featured-section" id="featured">
          <h2 className="section-title">{t("featured.title")}</h2>
          <p className="muted featured-sub">{t("featured.subtitle")}</p>
          <div className="featured-grid">
            {visibleCards.map((card) => (
              <article className="card featured-card" key={card.name}>
                {card.category ? <span className="tag">{card.category}</span> : null}
                <div className="featured-address">{card.address}</div>
                <div className="featured-price num">
                  {formatMoney(card.monthly_minor, t)}
                  <span className="per">{t("home.perMonth")}</span>
                </div>
                <div className="small muted">
                  {(card.minimum_term_months || 1) > 1
                    ? t("home.minTermFrom", { n: card.minimum_term_months })
                    : t("home.monthlyRentable")}
                </div>
                <div className="small muted">
                  {t("featured.minPayment")} {formatMoney(card.min_payment_minor, t)}
                </div>
                <button
                  className="btn btn-primary btn-block featured-cta"
                  disabled={cardBusy === card.name}
                  onClick={() => rentCard(card)}
                >
                  {cardBusy === card.name ? <Spinner small /> : null}
                  {t("featured.cta")}
                </button>
              </article>
            ))}
          </div>
        </section>
      ) : null}
    </main>
  );
}
