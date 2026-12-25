// What labels say matches what the controls do, in both languages, and the values behind the labels stay the same.
// Run by tests/public/test_interface_wording_ui.py, or directly: node --test tests/public/test_interface_wording.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; }, location: { hash: "" }, matchMedia: () => ({ matches: false, addEventListener() {} }) };
globalThis.document = { addEventListener() {}, documentElement: { dataset: {}, style: { setProperty() {} } }, querySelector: () => null, querySelectorAll: () => [] };

const { setLanguage, t } = await import("../../web/js/i18n.js");
const { en } = await import("../../web/js/i18n-en.js");
const { zh } = await import("../../web/js/i18n-zh.js");
const { QUICK_PROFILE_CHOICES } = await import("../../web/js/new-job-view.js");
const { renderEditableGroup, renderSettingsSnapshot } = await import("../../web/js/settings.js");
const { settingDisplayValue, settingOptionLabel } = await import("../../web/js/settings-schema.js");

test("both languages use the same placeholders", () => {
  const placeholders = (text) => [...new Set(text.match(/\{\w+\}/g) || [])].sort();
  for (const key of Object.keys(en)) assert.deepEqual(placeholders(zh[key]), placeholders(en[key]), key);
});

for (const [language, bilibili, none, quantization, separation] of [
  ["en", "Bilibili (source framing + captions)", "None", "No quantization", "No separation"],
  ["zh", "B站（原画幅 + 字幕）", "无", "不量化", "不分离"],
]) {
  test(`the Bilibili profile says what it starts with (${language})`, () => {
    setLanguage(language);
    const [[id, key]] = QUICK_PROFILE_CHOICES.filter(([value]) => value === "bilibili");
    assert.deepEqual([id, t(key)], ["bilibili", bilibili]);
  });

  test(`"none" is named after its setting (${language})`, () => {
    setLanguage(language);
    const group = { title: "settings.edit_whisper", fields: [
      { env: "LOCAL_COVER_QUANTIZATION", path: ["covers", "local_quantization"], type: "select", options: ["nf4", "int8", "none"] },
    ] };
    const selector = renderEditableGroup(group, { covers: { local_quantization: "none" } }, []);
    assert.match(selector, new RegExp(`<option value="none"[^>]*selected[^>]*>\\s*${quantization}\\s*</option>`));
    const summary = renderSettingsSnapshot({ covers: { local_quantization: "none" }, optional_modules: { audio_separation_engine: "none" } }, []);
    assert.ok(summary.includes(quantization) && summary.includes(separation));
    assert.equal(settingDisplayValue("covers", "local_quantization", "none"), quantization);
    assert.equal(settingDisplayValue("optional_modules", "audio_separation_engine", "none"), separation);
    // Any other setting gets the neutral word.
    assert.deepEqual([settingOptionLabel("SOME_SETTING", "none"), settingDisplayValue("some", "setting", "none")], [none, none]);
  });
}
