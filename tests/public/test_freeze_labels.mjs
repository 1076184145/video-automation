// A page says what freeze detection found, and what its option does. "0 frozen frames" read as if the picture had been
// compared and the cuts depended on it.
// Run by tests/public/test_freeze_labels.py, or directly: node --test tests/public/test_freeze_labels.mjs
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
const { renderPathChoice } = await import("../../web/js/new-job-view.js");
const { renderStageBody } = await import("../../web/js/stage-path.js");
const { fileMap } = await import("../../web/js/utils.js");

const details = (freeze) => {
  const job = {
    job_dir: "D:/jobs/talk", source_path: "D:/videos/talk.mp4", status: "done", created_at: "2026-12-21T10:00:00", updated_at: "2026-12-21T10:00:00",
    files: ["final.mp4", "cuts.json"].map((name) => ({ name, size_bytes: 10, modified_at: 1 })),
  };
  const html = renderStageBody({
    job, step: 1, rough: job, finish: null, files: fileMap(job), ui: {}, health: {}, manifest: { duration_seconds: 8 },
    cuts: { clips: [{ start: 0, end: 4, keep: true }] }, scene: { scenes: [1, 2] }, freeze,
  });
  return /<details class="stage-tech".*?<\/details>/s.exec(html)[0].match(/<p class="muted">([^<]*)<\/p>/)?.[1];
};

for (const [language, none, some, off, note] of [
  ["en", "Still pictures: none found, so the suggested cuts follow the sound alone · Scene changes: 2", "Still pictures: 3 · Scene changes: 2", "Scene changes: 2",
    "If it finds none, pauses are cut by sound alone."],
  ["zh", "静止画面: 未检测到，剪辑建议只依据声音 · 场景切换: 2", "静止画面: 3 · 场景切换: 2", "场景切换: 2", "没有检测到时，只按声音剪掉停顿。"],
]) {
  test(`freeze detection is described by what it found (${language})`, () => {
    i18n.setLanguage(language);
    assert.equal(details({ freezes: [] }), none);
    assert.equal(details({ freezes: [{}, {}, {}] }), some);
    assert.equal(details(null), off, "it did not run");
    assert.ok(renderPathChoice().includes(note), "the option says what it does");
    i18n.setLanguage("en");
  });
}
