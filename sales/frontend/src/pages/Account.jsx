import React, { useEffect, useState } from "react";
import { api, navigate, LOGIN_URL, readAccessToken } from "../api.js";
import { useI18n } from "../i18n.jsx";
import { Logo, PasswordField, Spinner } from "../components/common.jsx";
import "./pages.css";

export function ForgotPassword() {
  const { t } = useI18n();
  const [address, setAddress] = useState("");
  const [sending, setSending] = useState(false);
  const [accepted, setAccepted] = useState(false);
  const [rateLimited, setRateLimited] = useState(false);

  const send = async () => {
    setSending(true);
    setRateLimited(false);
    try {
      await api.passwordReset(address.trim());
      setAccepted(true);
    } catch (err) {
      if (err.status === 429) setRateLimited(true);
      else setAccepted(true); // 统一受理：不披露账户是否存在（§G）
    } finally {
      setSending(false);
    }
  };

  return (
    <main className="wrap page">
      <div className="center-col narrow auth-col">
        <Logo size={48} />
        <h1 className="page-title">{t("forgot.title")}</h1>
        <p className="muted">{t("forgot.intro")}</p>
        <div className="field">
          <label htmlFor="forgot-address">{t("forgot.addressLabel")}</label>
          <input
            id="forgot-address"
            className="input"
            type="email"
            autoComplete="email"
            placeholder="name@nopei.com"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
          />
        </div>
        {accepted ? (
          <div className="notice success">
            {t("forgot.accepted")}
            <br />
            {t("forgot.unverifiedNote")}{" "}
            <a href={LOGIN_URL}>{t("forgot.goConfirm")}</a>
          </div>
        ) : null}
        {rateLimited ? (
          <div className="notice warning">{t("forgot.rateLimited")}</div>
        ) : null}
        <button
          className="btn btn-primary btn-block"
          disabled={sending || !address}
          onClick={send}
        >
          {sending ? <Spinner small /> : null}
          {sending ? t("forgot.sending") : t("forgot.send")}
        </button>
        <div style={{ textAlign: "center", marginTop: 16 }}>
          <a href={LOGIN_URL}>{t("forgot.backLogin")}</a>
        </div>
      </div>
    </main>
  );
}

export function ResetPassword() {
  const { t } = useI18n();
  const [token] = useState(() => readAccessToken());
  const [state, setState] = useState(null); // {state, address}
  const [password, setPassword] = useState("");
  const [password2, setPassword2] = useState("");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!token) {
      setState({ state: "invalid" });
      return;
    }
    api
      .resetState(token)
      .then(setState)
      .catch(() => setState({ state: "invalid" }));
  }, [token]);

  const mismatch =
    password && password2 && password !== password2
      ? t("checkout.passwordMismatch")
      : "";

  const submit = async () => {
    setBusy(true);
    setError("");
    try {
      await api.resetConfirm({
        token,
        password,
        password_confirm: password2,
      });
      setDone(true);
    } catch (err) {
      if (err.code === "PASSWORD_MISMATCH") setError(t("checkout.passwordMismatch"));
      else if (err.code === "PASSWORD_POLICY") setError(t("checkout.passwordWeak"));
      else setError(t("reset.invalid"));
      setBusy(false);
    }
  };

  return (
    <main className="wrap page">
      <div className="center-col narrow auth-col">
        <Logo size={48} />
        <h1 className="page-title">{t("reset.title")}</h1>
        {!state ? (
          <p className="muted">{t("reset.verifying")}</p>
        ) : done ? (
          <>
            <div className="notice success">{t("reset.success")}</div>
            <a className="btn btn-primary btn-block" href={LOGIN_URL}>
              {t("forgot.backLogin")}
            </a>
          </>
        ) : state.state !== "valid" ? (
          <>
            <div className="notice danger">
              {t(`reset.${state.state === "used" ? "used" : state.state === "expired" ? "expired" : "invalid"}`)}
            </div>
            <button
              className="btn btn-secondary btn-block"
              onClick={() => navigate("/forgot-password")}
            >
              {t("reset.reapply")}
            </button>
          </>
        ) : (
          <>
            {state.address ? (
              <p className="muted num">{state.address}</p>
            ) : null}
            <PasswordField
              id="reset-pw1"
              label={t("reset.newPassword")}
              value={password}
              onChange={setPassword}
            />
            <PasswordField
              id="reset-pw2"
              label={t("reset.confirmPassword")}
              value={password2}
              onChange={setPassword2}
              error={mismatch}
            />
            {error ? <div className="notice danger">{error}</div> : null}
            <button
              className="btn btn-primary btn-block"
              disabled={busy || password.length < 12 || password !== password2}
              onClick={submit}
            >
              {busy ? <Spinner small /> : null}
              {busy ? t("reset.submitting") : t("reset.submit")}
            </button>
            <div style={{ textAlign: "center", marginTop: 16 }}>
              <a href={LOGIN_URL}>{t("forgot.backLogin")}</a>
            </div>
          </>
        )}
      </div>
    </main>
  );
}
