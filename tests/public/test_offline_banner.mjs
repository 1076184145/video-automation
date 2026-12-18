// The offline banner (web/js/offline-banner.js): shown on the window `offline` event, hidden on `online`, worded in
// the UI language and re-worded live when the language changes. Run by tests/public/test_offline_banner_ui.py, or
// directly: node --test tests/public/test_offline_banner.mjs
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test", onLine: true } });

/** A window that keeps its listeners, so tests can fire `offline`, `online` and setLanguage's `languagechange`. */
function fakeWindow() {
  const listeners = new Map();
  return {
    addEventListener(type, listener) { listeners.set(type, [...(listeners.get(type) || []), listener]); },
    dispatchEvent(event) { (listeners.get(event.type) || []).forEach((listener) => listener(event)); return true; },
    fire(type) { this.dispatchEvent({ type }); },
  };
}
globalThis.window = fakeWindow();
globalThis.document = { documentElement: {} };

const i18n = await import("../../web/js/i18n.js");
const { installOfflineBanner } = await import("../../web/js/offline-banner.js");
const { en } = await import("../../web/js/i18n-en.js");
const { zh } = await import("../../web/js/i18n-zh.js");

const EN_TEXT = "You appear to be offline. Local features may still work. Some online features may be unavailable.";
const ZH_TEXT = "当前网络似乎已断开。本地功能可能仍可使用，部分在线功能可能受限。";

const banner = () => ({ hidden: false, textContent: "stale" });

test("online at start: the banner is hidden and empty", () => {
  const element = banner();
  installOfflineBanner(element, { win: fakeWindow(), nav: { onLine: true } });
  assert.equal(element.hidden, true);
  assert.equal(element.textContent, "");
});

test("offline at start: the banner shows right away", () => {
  const element = banner();
  installOfflineBanner(element, { win: fakeWindow(), nav: { onLine: false } });
  assert.equal(element.hidden, false);
  assert.equal(element.textContent, en["app.offline_banner"]);
});

test("offline and online events show and hide it", () => {
  const element = banner();
  const win = fakeWindow();
  installOfflineBanner(element, { win, nav: { onLine: true } });
  win.fire("offline");
  assert.equal(element.hidden, false);
  assert.equal(element.textContent, EN_TEXT);
  win.fire("online");
  assert.equal(element.hidden, true);
  assert.equal(element.textContent, "");
});

test("switching the language while offline re-words it live", () => {
  const element = banner();
  installOfflineBanner(element, { win: window, nav: { onLine: true } });
  window.fire("offline");
  try {
    i18n.setLanguage("zh");
    assert.equal(element.textContent, ZH_TEXT);
    assert.equal(element.hidden, false);
    i18n.setLanguage("en");
    assert.equal(element.textContent, EN_TEXT);
  } finally {
    i18n.setLanguage("en");
    window.fire("online");
  }
  assert.equal(element.hidden, true);
});

test("both languages carry the text, each in its own language", () => {
  assert.match(en["app.offline_banner"], /^[\x20-\x7e]+$/, "English is plain ASCII");
  assert.match(zh["app.offline_banner"], /[\u4e00-\u9fff]/, "Chinese is Chinese");
  assert.notEqual(en["app.offline_banner"], zh["app.offline_banner"]);
});

test("the text never claims that the local service is down", () => {
  // `offline` is about the network: the API on this computer may well still answer.
  assert.doesNotMatch(en["app.offline_banner"], /unreachable|service|server|API/i);
  assert.doesNotMatch(zh["app.offline_banner"], /无法连接|服务|接口/);
});

test("no English banner text is hard-coded in the stylesheet any more", async () => {
  const css = await readFile(new URL("../../web/css/style.css", import.meta.url), "utf8");
  assert.doesNotMatch(css, /content:\s*"Offline/i);
  assert.match(css, /\.offline-banner\[hidden\]\s*\{\s*display:\s*none;\s*\}/);
  const html = await readFile(new URL("../../web/index.html", import.meta.url), "utf8");
  assert.match(html, /<div class="offline-banner" id="offline-banner" role="status" hidden><\/div>/);
});
