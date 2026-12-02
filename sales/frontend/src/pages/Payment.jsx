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
  const [qr, setQr] = useState(null);
  const [confirming, setConfirming] = useState(false);

  const load = () => {
    if (!orderNo) return;
    api
      .order(orderNo)
      .then((o) => {
        setOrder(o);
        if (o.state === "confirming") {
          // 资金结果未确认：不得按普通未支付/失败处理（M-07/UI-03）
          setConfirming(true);
          return;
        }
        if (o.state !== "unpaid") {
          navigate(`/orders/result?order_no=${encodeURIComponent(orderNo)}`);
        }
      })
      .catch(() => setError(t("common.loadFailed")));
  };

  useEffect(load, [orderNo]);

  // 支付目标按 pay_kind 分流（UI-03）：跳转类先校验协议白名单
  const goTarget = (kind, target) => {
    if (!target) return false;
    let url;
    try {
      url = new URL(target, window.location.origin);
    } catch {
      return false;
    }
    const allowed =
      kind === "urlscheme"
        ? ["https:", "alipays:", "alipay:", "weixin:"]
        : ["https:", "http:"];
    if (!allowed.includes(url.protocol)) return false;
    window.location.href = target;
    return true;
  };

  const pay = async () => {
    setBusy(true);
    setError("");
    try {
      const attempt = await api.startAttempt(orderNo, method);
      if (attempt.status === "UNKNOWN") {
        setConfirming(true);
        setBusy(false);
        return;
      }
      if (attempt.pay_kind === "qrcode" && attempt.pay_target) {
        setQr(attempt.pay_target); // 二维码内容在本页展示，不作跳转
        setBusy(false);
        return;
      }
      if (
        (attempt.pay_kind === "payurl" || attempt.pay_kind === "urlscheme") &&
        goTarget(attempt.pay_kind, attempt.pay_target)
      ) {
        return; // 已跳转收银台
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
            {confirming ? (
              <>
                <div className="notice warning">{t("payment.confirming")}</div>
                <button
                  className="btn btn-primary btn-large btn-block"
                  onClick={() =>
                    navigate(`/orders/result?order_no=${encodeURIComponent(orderNo)}`)
                  }
                >
                  {t("payment.viewOrder")}
                </button>
              </>
            ) : qr ? (
              <>
                <div className="notice neutral">{t("payment.qrcodeHint")}</div>
                <div className="qr-box num">{qr}</div>
                <a
                  className="btn btn-secondary btn-block"
                  href={qr}
                  target="_blank"
                  rel="noreferrer"
                >
                  {t("payment.qrcodeOpen")}
                </a>
                <button
                  className="btn btn-primary btn-large btn-block"
                  style={{ marginTop: 12 }}
                  onClick={() =>
                    navigate(`/orders/result?order_no=${encodeURIComponent(orderNo)}`)
                  }
                >
                  {t("payment.checkResult")}
                </button>
              </>
            ) : (
              <button
                className="btn btn-primary btn-large btn-block"
                disabled={busy}
                onClick={pay}
              >
                {busy ? <Spinner small /> : null}
                {busy ? t("payment.redirecting") : t("payment.go")}
              </button>
            )}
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
