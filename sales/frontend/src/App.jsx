import React, { useEffect, useState } from "react";
import { I18nProvider } from "./i18n.jsx";
import { Header, Footer } from "./components/common.jsx";
import Home from "./pages/Home.jsx";
import Checkout from "./pages/Checkout.jsx";
import Payment from "./pages/Payment.jsx";
import Result from "./pages/Result.jsx";
import Renew from "./pages/Renew.jsx";
import { ForgotPassword, ResetPassword } from "./pages/Account.jsx";
import { VerifyRecovery, InfoPage } from "./pages/Info.jsx";
import "./styles/global.css";

const INFO_PATHS = ["/terms", "/privacy", "/refund-policy", "/help", "/licenses"];

function Router() {
  const [path, setPath] = useState(window.location.pathname);
  useEffect(() => {
    const onPop = () => setPath(window.location.pathname);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  let page;
  if (path === "/") page = <Home />;
  else if (path === "/checkout") page = <Checkout />;
  else if (path === "/payment") page = <Payment />;
  else if (path === "/payment/return" || path === "/orders/result") page = <Result />;
  else if (path === "/renew") page = <Renew />;
  else if (path === "/forgot-password") page = <ForgotPassword />;
  else if (path === "/reset-password") page = <ResetPassword />;
  else if (path === "/verify-recovery") page = <VerifyRecovery />;
  else if (INFO_PATHS.includes(path)) page = <InfoPage path={path} />;
  else page = <Home />;

  return (
    <>
      <Header />
      {page}
      <Footer />
    </>
  );
}

export default function App() {
  return (
    <I18nProvider>
      <Router />
    </I18nProvider>
  );
}
