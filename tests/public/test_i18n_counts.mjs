// "{count} …" messages: English says "1 setup issue" / "2 setup issues" (tCount in web/js/i18n.js picks a `_one` key
// when the UI language's plural rules call for it); Chinese has no singular and keeps its one wording.
// Run by tests/public/test_i18n_counts_ui.py, or directly: node --test tests/public/test_i18n_counts.mjs
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; } };
globalThis.document = { documentElement: {} };

const i18n = await import("../../web/js/i18n.js");
const { en } = await import("../../web/js/i18n-en.js");
const { zh } = await import("../../web/js/i18n-zh.js");

test("English uses the singular for one setup issue and one missing tool", () => {
  i18n.setLanguage("en");
  assert.equal(i18n.tCount("health.pill_issues", 1), "1 setup issue");
  assert.equal(i18n.tCount("health.pill_issues", 2), "2 setup issues");
  assert.equal(i18n.tCount("health.pill_issues", 0), "0 setup issues");
  assert.equal(i18n.tCount("dashboard.health_missing_count", 1), "Setup needs attention · 1 required tool missing");
  assert.equal(i18n.tCount("dashboard.health_missing_count", 3), "Setup needs attention · 3 required tools missing");
});

test("Chinese keeps one wording for every count", () => {
  try {
    i18n.setLanguage("zh");
    assert.equal(i18n.tCount("health.pill_issues", 1), "1 项环境问题");
    assert.equal(i18n.tCount("health.pill_issues", 4), "4 项环境问题");
    assert.equal(i18n.tCount("dashboard.health_missing_count", 1), "环境需要处理 · 缺少 1 个必需工具");
  } finally {
    i18n.setLanguage("en");
  }
});

test("a key without a singular form falls back to the plain message", () => {
  i18n.setLanguage("en");
  assert.equal(i18n.tCount("app.offline_banner", 1), en["app.offline_banner"]);
});

test("every singular key has its plural key and a {count} in both languages", () => {
  for (const dictionary of [en, zh]) {
    for (const key of Object.keys(dictionary).filter((name) => name.endsWith("_one"))) {
      const base = key.slice(0, -"_one".length);
      assert.ok(dictionary[base], `${key} has no ${base}`);
      assert.match(dictionary[key], /\{count\}/, key);
    }
  }
});

test("the health pill and the Home health banner word their counts with tCount", async () => {
  const app = await readFile(new URL("../../web/js/app.js", import.meta.url), "utf8");
  const dashboard = await readFile(new URL("../../web/js/dashboard.js", import.meta.url), "utf8");
  assert.match(app, /tCount\("health\.pill_issues", count\)/);
  assert.match(dashboard, /tCount\("dashboard\.health_missing_count", /);
  assert.doesNotMatch(app + dashboard, /t\("(health\.pill_issues|dashboard\.health_missing_count)"\)/);
});
