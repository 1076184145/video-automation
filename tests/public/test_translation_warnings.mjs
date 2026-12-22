// The translation panel names the lines of a saved translation that were cut through, and blocks nothing.
// Run by tests/public/test_translation_warnings.py, or directly: node --test tests/public/test_translation_warnings.mjs
import assert from "node:assert/strict";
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
const { renderEnhancements } = await import("../../web/js/enhancement-panel.js");
const { fileMap } = await import("../../web/js/utils.js");

const file = (name, marks = {}) => ({ name, size_bytes: 10, modified_at: 1, ...marks });
const line = (at) => ({ start: at + 10, end: at + 14, at });
const page = (warnings, { outdated = false } = {}) => {
  const translation = file("transcript_translated_zh.json", outdated ? { from_earlier_plan: true, earlier_reason: "translation_outdated" } : {});
  const job = { files: [file("final.mp4"), translation], ...(warnings ? { translation_warnings: warnings } : {}) };
  return renderEnhancements("talk", fileMap(job), { job });
};
const notes = (html) => [...html.matchAll(/data-translation-warning="(\w+)"><span>([^<]*)</g)].map(([, language, text]) => [language, text]);

test("nothing is said without a warning", () => {
  assert.deepEqual(notes(page()), []);
  assert.deepEqual(notes(page({})), []);
  assert.deepEqual(notes(page({ zh: { count: 0, lines: [] } })), []);
});

test("the notice counts the lines, says when they are shown, and changes no button", () => {
  const without = page();
  const html = page({ zh: { count: 1, lines: [line(75.4)] } });
  assert.deepEqual(notes(html), [["zh", "Chinese: 1 line was cut through. A translation has no word times, so the line stays whole and can still say words you cut out. Check it in the translated video at 1:15."]]);
  assert.equal(html.replace(/<div class="notice" data-translation-warning.*?<\/div>/, "").replace(/\s+/g, " "), without.replace(/\s+/g, " "));

  const [[, many]] = notes(page({ zh: { count: 9, lines: [line(2), line(3725)] } }));
  assert.ok(many.startsWith("Chinese: 9 lines were cut through."));
  assert.ok(many.endsWith("at 0:02, 1:02:05, …."), many);
});

test("a translation that is not used has no notice", () => {
  assert.deepEqual(notes(page({ zh: { count: 1, lines: [line(2)] } }, { outdated: true })), []);
  assert.deepEqual(notes(page({ en: { count: 1, lines: [line(2)] } })), [], "there is no such file");
});

test("the notice is there in Chinese too", () => {
  i18n.setLanguage("zh");
  for (const count of [1, 3]) {
    const [[, text]] = notes(page({ zh: { count, lines: [line(2), line(75)].slice(0, count) } }));
    assert.ok(text.startsWith(`中文译文：有 ${count} 行在句中被剪开。`) && text.endsWith(count === 1 ? "检查：0:02。" : "检查：0:02, 1:15, …。"), text);
  }
  i18n.setLanguage("en");
});
