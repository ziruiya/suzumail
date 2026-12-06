import React, { useEffect, useRef, useState } from "react";
import { api, navigate, LOGIN_URL } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import { Spinner } from "../components/common.jsx";
import "./pages.css";

const TERMINAL = new Set([
  "active", "provision_failed", "refunded", "expired", "cancelled",
  "partially_refunded",
]);

export default function Result() {
  const { t } = useI18n();
  const [orderNo] = useState(
    () => new URLSearchParams(window.location.search).get("order_no") || ""
  );
  const [order, setOrder] = useState(null);
  const [error, setError] = useState("");
  const [longWait, setLongWait] = useState(false);
  const startedRef = useRef(Date.now());

  // 单链轮询（UI-03/UI-23）：同一时刻只有一条执行链；页面隐藏或
  // 离线时暂停（不排新计时器），恢复可见/上线后由事件续跑；节奏
  // 60 秒内 3 秒、其后 10 秒、超 5 分钟停并提示手动刷新；终态即停。
  useEffect(() => {
    if (!orderNo) return undefined;
    let stopped = false;
    let timer = null;
    let inFlight = false;
    const tick = async () => {
      if (stopped || inFlight) return;
      if (document.hidden || !navigator.onLine) return;
      inFlight = true;
      try {
        const o = await api.order(orderNo);
        if (stopped) return;
        setOrder(o);
        if (TERMINAL.has(o.state)) {
          stopped = true;
          return;
        }
      } catch {
        if (!stopped) setError(t("common.loadFailed"));
      } finally {
        inFlight = false;
      }
      if (stopped) return;
      const elapsed = Date.now() - startedRef.current;
      if (elapsed > 5 * 60 * 1000) {
        // 硬停止（UI-03-R1）：置停止标记，恢复可见/上线也不再自动
        // 轮询，只保留手动刷新入口
        stopped = true;
        setLongWait(true);
        return;
      }
      timer = setTimeout(tick, elapsed < 60 * 1000 ? 3000 : 10000);
    };
    const resume = () => {
      if (stopped) return;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      tick();
    };
    const onVisible = () => {
      if (!document.hidden) resume();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("online", resume);
    tick();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("online", resume);
    };
  }, [orderNo, t]);

  if (!orderNo) {
    return (
      <main className="wrap page">
        <div className="notice danger">{t("common.loadFailed")}</div>
      </main>
    );
  }

  const state = order?.state;
  const titleKey =
    state === "active"
      ? "result.title.active"
      : state === "provisioning"
        ? "result.title.provisioning"
        : state === "unpaid"
          ? "result.title.unpaid"
          : state === "provision_failed"
            ? "result.title.failed"
            : state === "refund_pending"
              ? "result.title.refundPending"
              : state === "refunded"
                ? "result.title.refunded"
                : state === "confirming"
                  ? "result.title.confirming"
                  : state === "refund_failed"
                    ? "result.title.refundFailed"
                    : state === "partially_refunded"
                      ? "result.title.partiallyRefunded"
                      : state === "late_payment_review"
                        ? "result.title.latePayment"
                        : state === "renewal_pending"
                          ? "result.title.renewalPending"
                          : "result.title.expired";
  const descKey = titleKey.replace("title", "desc");

  return (
    <main className="wrap page">
      <div className="center-col result-col">
        {!order ? (
          <p className="muted" style={{ textAlign: "center" }}>
            {error || t("common.loading")}
          </p>
        ) : (
          <>
            <div className="result-icon" aria-hidden="true">
              {state === "active" ? (
                <span className="result-ok">✓</span>
              ) : state === "provisioning" || state === "confirming" ? (
                <Spinner />
              ) : state === "provision_failed" || state === "refund_pending" || state === "refund_failed" ? (
                <span className="result-warn">!</span>
              ) : (
                <span className="result-neutral">i</span>
              )}
            </div>
            <h1 className="page-title" style={{ textAlign: "center" }}>
              {t(titleKey)}
            </h1>
            <p style={{ textAlign: "center" }}>{t(descKey)}</p>
            {longWait && (state === "provisioning" || state === "confirming") ? (
              <div className="notice warning">{t("result.stillProcessing")}</div>
            ) : null}
            <div className="card result-card">
              <div className="summary-row">
                <span className="muted">{t("payment.address")}</span>
                <span>{order.address}</span>
              </div>
              <div className="summary-row">
                <span className="muted">{t("payment.orderNo")}</span>
                <span className="num small">{order.order_no}</span>
              </div>
              <div className="summary-row">
                <span className="muted">{t("payment.total")}</span>
                <span className="num">{formatMoney(order.amount_minor, t)}</span>
              </div>
              <div className="summary-row">
                <span className="muted">{t("payment.term")}</span>
                <span>{t("checkout.months", { n: order.duration_months })}</span>
              </div>
              {order.service_expires_jst ? (
                <div className="summary-row">
                  <span className="muted">{t("result.servicePeriod")}</span>
                  <span className="num">{order.service_expires_jst}</span>
                </div>
              ) : null}
            </div>
            {state === "active" ? (
              <div className="notice neutral">{t("result.confirmRecoveryNote")}</div>
            ) : null}
            <div className="result-actions">
              {state === "active" ? (
                <a className="btn btn-primary btn-block" href={LOGIN_URL}>
                  {t("result.login")}
                </a>
              ) : null}
              {state === "unpaid" ? (
                <button
                  className="btn btn-primary btn-block"
                  onClick={() =>
                    navigate(`/payment?order_no=${encodeURIComponent(orderNo)}`)
                  }
                >
                  {t("result.pay")}
                </button>
              ) : null}
              {!TERMINAL.has(state) ? (
                <button
                  className="btn btn-secondary btn-block"
                  onClick={() => window.location.reload()}
                >
                  {t("result.refresh")}
                </button>
              ) : null}
              <div className="result-sub">
                <a href="/help" onClick={(e) => { e.preventDefault(); navigate("/help"); }}>
                  {t("result.support")}
                </a>
                <a href="/" onClick={(e) => { e.preventDefault(); navigate("/"); }}>
                  {t("result.home")}
                </a>
              </div>
            </div>
          </>
        )}
      </div>
    </main>
  );
}
