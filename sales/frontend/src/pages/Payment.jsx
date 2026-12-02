import React, { useEffect, useState } from "react";
import { api, navigate } from "../api.js";
import { useI18n, formatMoney } from "../i18n.jsx";
import { Spinner } from "../components/common.jsx";
import "./pages.css";

export default function Payment() {
  const { t } = useI18n();
  const [orderNo] = useState(
    () => new URLSearchParams(window.location.search).get("order_no") || ""
  );
  const [order, setOrder] = useState(null);
  const [method, setMethod] = useState("alipay");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = () => {
    if (!orderNo) return;
    api
      .order(orderNo)
      .then((o) => {
        setOrder(o);
        if (o.state !== "unpaid") {
          navigate(`/orders/result?order_no=${encodeURIComponent(orderNo)}`);
        }
      })
      .catch(() => setError(t("common.loadFailed")));
  };

  useEffect(load, [orderNo]);

  const pay = async () => {
    setBusy(true);
    setError("");
    try {
      const attempt = await api.startAttempt(orderNo, method);
      if (attempt.pay_target) {
        window.location.href = attempt.pay_target; // 跳转真实收银台
        return;
      }
      setError(t("payment.failed"));
      setBusy(false);
    } catch {
      setError(t("payment.failed"));
      setBusy(false);
    }
  };

  if (!orderNo) {
    return (
      <main className="wrap page">
        <div className="notice danger">{t("common.loadFailed")}</div>
      </main>
    );
  }

  return (
    <main className="wrap page">
      <div className="center-col">
        <h1 className="page-title" style={{ textAlign: "center" }}>
          {t("payment.title")}
        </h1>
        {!order ? (
          <p className="muted" style={{ textAlign: "center" }}>{t("common.loading")}</p>
        ) : (
          <div className="card pay-card">
            <div className="summary-row">
              <span className="muted">{t("payment.address")}</span>
              <span>{order.address}</span>
            </div>
            <div className="summary-row">
              <span className="muted">{t("payment.orderNo")}</span>
              <span className="num small">{order.order_no}</span>
            </div>
            <div className="summary-row">
              <span className="muted">{t("payment.term")}</span>
              <span>{t("checkout.months", { n: order.duration_months })}</span>
            </div>
            <div className="pay-total num">{formatMoney(order.amount_minor, t)}</div>
            <div className="small muted" style={{ textAlign: "center" }}>
              {t("payment.total")}（CNY）
            </div>
            {order.payment_deadline ? (
              <div className="small muted" style={{ textAlign: "center", marginTop: 8 }}>
                {t("payment.deadline")}：
                <span className="num">
                  {new Date(order.payment_deadline).toLocaleString()}
                </span>
              </div>
            ) : null}
            <div className="field" style={{ marginTop: 20 }}>
              <label>{t("payment.method")}</label>
              <div className="method-row" role="radiogroup" aria-label={t("payment.method")}>
                {["alipay", "wxpay"].map((m) => (
                  <button
                    type="button"
                    key={m}
                    role="radio"
                    aria-checked={method === m}
                    className={`method-card${method === m ? " selected" : ""}`}
                    onClick={() => setMethod(m)}
                  >
                    {t(`payment.${m}`)}
                  </button>
                ))}
              </div>
            </div>
            {error ? <div className="notice danger">{error}</div> : null}
            <button
              className="btn btn-primary btn-large btn-block"
              disabled={busy}
              onClick={pay}
            >
              {busy ? <Spinner small /> : null}
              {busy ? t("payment.redirecting") : t("payment.go")}
            </button>
            <div style={{ textAlign: "center", marginTop: 16 }}>
              <a
                href={`/orders/result?order_no=${encodeURIComponent(orderNo)}`}
                onClick={(e) => {
                  e.preventDefault();
                  navigate(`/orders/result?order_no=${encodeURIComponent(orderNo)}`);
                }}
              >
                {t("payment.viewOrder")}
              </a>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
