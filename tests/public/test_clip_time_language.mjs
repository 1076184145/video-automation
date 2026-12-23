// The time fields of the clip table are written in the page's language: "1m2.5s" on an English page (as the field's
// hint says), "1分2.5秒" on a Chinese one. parseClipTime reads both, so a value shown either way is read back unchanged.
// clip-time.js itself stays free of the page (it is imported without a browser): the page passes its language.
// Run by tests/public/test_clip_time_language_ui.py, or directly: node --test tests/public/test_clip_time_language.mjs
import assert from "node:assert/strict";
import test from "node:test";

// Before any browser stand-in exists: the time helpers load and keep their Chinese default.
const { formatClipTimeInput, parseClipTime } = await import("../../web/js/clip-time.js");

test("the time helpers need no page, and write Chinese units unless told otherwise", () => {
  assert.equal(formatClipTimeInput(1.496, 3), "1.496秒");
  assert.equal(formatClipTimeInput(62.5), "1分2.5秒");
  assert.equal(formatClipTimeInput(3723), "1时2分3秒");
  assert.equal(formatClipTimeInput(1.496, 3, "en"), "1.496s");
  assert.equal(formatClipTimeInput(62.5, 1, "en"), "1m2.5s");
  assert.equal(formatClipTimeInput(3723, 1, "en"), "1h2m3s");
});

test("a time written either way is read back unchanged", () => {
  for (const value of [0, 1.496, 59.25, 62.5, 600, 3723.125]) {
    for (const language of ["en", "zh"]) {
      const shown = formatClipTimeInput(value, 3, language);
      assert.equal(parseClipTime(shown), value, shown);
      assert.equal(/[时分秒]/.test(shown), language === "zh", shown);
    }
  }
  assert.equal(parseClipTime("1分2.5秒"), 62.5);
  assert.equal(parseClipTime("1m2.5s"), 62.5);
  assert.equal(parseClipTime("01:02.5"), 62.5);
  assert.equal(parseClipTime("62.5"), 62.5);
});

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
const { renderClipRow } = await import("../../web/js/clip-editor.js");

for (const [language, start, end] of [["en", "1.496s", "1m2.5s"], ["zh", "1.496秒", "1分2.5秒"]]) {
  test(`the clip table writes its times in the page language (${language})`, () => {
    i18n.setLanguage(language);
    const row = renderClipRow({ start: 1.496, end: 62.5, duration: 61.004, keep: true }, 0, {});
    assert.ok(row.includes(`data-field="start" value="${start}"`), row);
    assert.ok(row.includes(`data-field="end" value="${end}"`), row);
  });
}

test("the English hint of the fields shows that way of writing", () => {
  i18n.setLanguage("en");
  assert.match(i18n.t("job.time_format_hint"), /1m23s/);
});
