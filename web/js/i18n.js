import { en } from "./i18n-en.js";
import { zh } from "./i18n-zh.js";

const dictionaries = { zh, en };
let currentLanguage = resolveLanguage();

function resolveLanguage() {
  const stored = localStorage.getItem("videoAutomationLanguage");
  if (stored === "zh" || stored === "en") return stored;
  return navigator.language && navigator.language.toLowerCase().startsWith("zh") ? "zh" : "en";
}

export function language() {
  return currentLanguage;
}

/** The UI language as a BCP 47 tag, so dates shown next to UI text match it rather than the OS locale. */
export function uiLocale() {
  return currentLanguage === "zh" ? "zh-CN" : "en";
}

export function setLanguage(nextLanguage) {
  currentLanguage = nextLanguage === "en" ? "en" : "zh";
  localStorage.setItem("videoAutomationLanguage", currentLanguage);
  document.documentElement.lang = uiLocale();
  window.dispatchEvent(new CustomEvent("languagechange"));
}

export function t(key) {
  return dictionaries[currentLanguage][key] || en[key] || key;
}

/**
 * A "{count} …" message: `<key>_one` when the UI language's plural rules call 1 a singular (English: "1 setup
 * issue"), otherwise `key`. Chinese has no singular form, so it always takes `key`.
 */
export function tCount(key, count) {
  const one = new Intl.PluralRules(uiLocale()).select(count) === "one" ? dictionaries[currentLanguage][`${key}_one`] : "";
  return (one || t(key)).replace("{count}", String(count));
}

export function localizedErrorMessage(error, fallback = "") {
  const code = String(error?.payload?.error?.code || "").trim();
  if (code) {
    const key = `error.${code}`;
    const message = t(key);
    if (message !== key) return message;
  }
  return String(error?.message || fallback || "").trim();
}
