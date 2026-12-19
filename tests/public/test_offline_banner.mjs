// The offline banner (web/js/offline-banner.js): shown on the window `offline` event, hidden on `online`, worded in
// the UI language and re-worded live when the language changes; its height is reserved only while it shows. Run by
// tests/public/test_offline_banner_ui.py, or directly: node --test tests/public/test_offline_banner.mjs
// There is no layout here: tools/check_offline_banner_layout.py measures the rendered page in a real browser.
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
const { renderDashboard, renderVideoLibrary } = await import("../../web/js/dashboard.js");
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

test("the height it takes is published while it shows, however the text wraps", () => {
  const observers = [];
  globalThis.ResizeObserver = class {
    constructor(callback) { this.callback = callback; observers.push(this); }
    observe(element) { this.element = element; }
  };
  try {
    let lineHeight = 30.4;
    const element = { ...banner(), getBoundingClientRect() { return { height: this.hidden ? 0 : lineHeight }; } };
    const published = new Map();
    const root = { style: { setProperty: (name, value) => published.set(name, value) } };
    const win = fakeWindow();
    installOfflineBanner(element, { win, nav: { onLine: true }, root });
    assert.equal(observers.length, 1);
    assert.equal(observers[0].element, element);
    const height = () => { observers[0].callback(); return published.get("--offline-banner-height"); };
    assert.equal(height(), "0px");
    win.fire("offline");
    assert.equal(height(), "30.4px");
    lineHeight = 47.8; // wrapped on a narrow window, or by a longer translation
    assert.equal(height(), "47.8px");
    win.fire("online");
    assert.equal(height(), "0px", "nothing stays reserved");
  } finally {
    delete globalThis.ResizeObserver;
  }
});

test("the banner is a row of the page, and what sticks below the top bar follows it", async () => {
  const css = (await readFile(new URL("../../web/css/style.css", import.meta.url), "utf8")).replace(/\/\*[\s\S]*?\*\//g, "");
  const rule = /\.offline-banner\s*\{([^}]*)\}/.exec(css)[1];
  assert.match(rule, /position:\s*sticky;/);
  assert.match(css, /--offline-banner-height:\s*0px;/);
  assert.match(css, /--header-height:\s*calc\(var\(--topbar-height\) \+ var\(--offline-banner-height\)\);/);
  // The top bar's own height and the banner under it. Anything else placed below the top bar needs --header-height.
  const uses = css.split("\n").filter((line) => line.includes("var(--topbar-height)") && !line.includes("--header-height:"));
  assert.deepEqual(uses.map((line) => line.trim()), ["top: var(--topbar-height);", "height: var(--topbar-height);"]);
});

/** Just enough of the page for Home to draw itself: #app, whose new markup brings a new search field without focus. */
function fakePage() {
  const page = { search: null, activeElement: null };
  const app = {
    set innerHTML(html) {
      page.activeElement = null;
      page.search = {
        id: "search",
        value: /id="search"[^>]* value="([^"]*)"/.exec(html)[1],
        selectionStart: 0,
        selectionEnd: 0,
        addEventListener(type, listener) { this[type] = listener; },
        focus() { page.activeElement = this; },
        setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
      };
    },
  };
  return Object.assign(page, {
    documentElement: {},
    visibilityState: "hidden",
    getElementById: (id) => ({ app, search: page.search })[id] || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    removeEventListener() {},
  });
}

test("reconnecting draws the page again without interrupting a search", async () => {
  // router.js renders the route again on `online`, and dashboard.js keeps what is being typed.
  const original = { document: globalThis.document, fetch: globalThis.fetch };
  const page = fakePage();
  globalThis.document = page;
  globalThis.fetch = async () => { throw new TypeError("Failed to fetch"); };
  const context = { signal: AbortSignal.abort() }; // draw the page only: no data, no polling
  try {
    const leave = await renderDashboard(null, context);
    assert.equal(page.activeElement, null, "opening Home does not take the focus");
    const first = page.search;
    first.focus();
    first.value = "podcast";
    first.input();
    first.setSelectionRange(3, 5);

    leave(); // the router ends the old view before it draws the new one
    await renderDashboard(null, context);
    assert.notEqual(page.search, first, "the page was drawn again");
    assert.equal(page.activeElement, page.search, "the new field has the focus");
    assert.deepEqual([page.search.value, page.search.selectionStart, page.search.selectionEnd], ["podcast", 3, 5]);

    await renderVideoLibrary(null, context);
    assert.equal(page.activeElement, null, "another page does not take the focus");
  } finally {
    Object.assign(globalThis, original);
  }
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
