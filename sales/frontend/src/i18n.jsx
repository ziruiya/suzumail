import React, { createContext, useContext, useMemo, useState } from "react";
import zh from "./locales/zh.js";
import ja from "./locales/ja.js";
import en from "./locales/en.js";

const DICTS = { zh, ja, en };
export const LANGS = [
  { code: "zh", label: "中文" },
  { code: "ja", label: "日本語" },
  { code: "en", label: "English" },
];

const I18nContext = createContext({ lang: "zh", setLang: () => {}, t: (k) => k });

export function I18nProvider({ children }) {
  const [lang, setLangState] = useState(() => {
    try {
      return localStorage.getItem("suzu-lang") || "zh";
    } catch {
      return "zh";
    }
  });
  const setLang = (code) => {
    setLangState(code);
    try {
      localStorage.setItem("suzu-lang", code);
    } catch {
      /* 偏好记忆失败不阻断使用 */
    }
    document.documentElement.lang =
      code === "zh" ? "zh-CN" : code === "ja" ? "ja" : "en";
  };
  const t = useMemo(() => {
    const dict = DICTS[lang] || zh;
    return (key, vars) => {
      let text = dict[key] ?? zh[key] ?? key;
      if (vars) {
        for (const [k, v] of Object.entries(vars)) {
          text = text.replaceAll(`{${k}}`, String(v));
        }
      }
      return text;
    };
  }, [lang]);
  return (
    <I18nContext.Provider value={{ lang, setLang, t }}>
      {children}
    </I18nContext.Provider>
  );
}

export function useI18n() {
  return useContext(I18nContext);
}

export function formatMoney(minor, t) {
  const yuan = (minor / 100).toFixed(2);
  return `${t("common.cny")}${yuan}`;
}
