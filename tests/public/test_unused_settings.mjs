// The settings page says which settings the external whisper command does not use, and gives no advice on them.
import assert from "node:assert/strict";
import test from "node:test";

const store = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, String(value)) };
globalThis.window = { addEventListener() {}, location: { hash: "" }, matchMedia: () => ({ matches: false, addEventListener() {} }) };
globalThis.document = { addEventListener() {}, documentElement: { dataset: {}, style: { setProperty() {} } }, querySelector: () => null, querySelectorAll: () => [] };

const { recommendedSettingsUpdates, renderEditableGroup, renderSettingsSnapshot } = await import("../../web/js/settings.js");
const { t } = await import("../../web/js/i18n.js");

const group = {
  title: "settings.edit_whisper",
  fields: [
    { env: "WHISPER_MODEL", path: ["whisper", "model"] },
    { env: "WHISPER_WORD_TIMESTAMPS", path: ["whisper", "word_timestamps"], type: "checkbox" },
    { env: "FASTER_WHISPER_BATCH_SIZE", path: ["whisper", "faster_whisper_batch_size"], type: "number" },
  ],
};
const whisper = { backend: "cli", model: "medium", word_timestamps: false, faster_whisper_batch_size: 4 };
const unused = ["WHISPER_WORD_TIMESTAMPS", "FASTER_WHISPER_BATCH_SIZE"];
const count = (html) => html.split(t("settings.unused_by_cli")).length - 1;

test("a setting the command does not use says so instead of giving advice", () => {
  const html = renderEditableGroup(group, { whisper, unused }, []);
  assert.equal(count(html), 2);
  const [, field] = html.split('data-env="WHISPER_WORD_TIMESTAMPS"');
  assert.ok(field.split("</label>")[0].includes(t("settings.unused_by_cli")));
  assert.ok(!html.split('data-env="WHISPER_WORD_TIMESTAMPS"')[1].split(">")[0].includes("data-recommended"));
  assert.equal(html.split("<input").length - 1, 3, "every setting can still be changed");
  assert.equal(count(renderSettingsSnapshot({ whisper, unused }, [])), 2);
});

test("the recommended values leave out what is not used", () => {
  assert.deepEqual(Object.keys(recommendedSettingsUpdates([group], { whisper, unused: [] }, [])).includes("WHISPER_WORD_TIMESTAMPS"), true);
  assert.deepEqual(Object.keys(recommendedSettingsUpdates([group], { whisper, unused }, [])).filter((name) => unused.includes(name)), []);
});

test("with Faster-Whisper, or an older server, the page is as before", () => {
  const before = renderEditableGroup(group, { whisper: { ...whisper, backend: "faster-whisper" }, unused: [] }, []);
  assert.equal(count(before), 0);
  assert.equal(renderEditableGroup(group, { whisper: { ...whisper, backend: "faster-whisper" } }, []), before);
  assert.equal(count(renderEditableGroup(group, { whisper }, [])), 0);
});

test("the transcript names the command as its engine", async () => {
  const { renderTranscript } = await import("../../web/js/transcript-editor.js");
  const html = renderTranscript({ segments: [{ start: 0, end: 2, text: "hello" }], backend: "cli", model: "medium" });
  assert.ok(html.includes("Whisper CLI") && html.includes("medium"));
});
