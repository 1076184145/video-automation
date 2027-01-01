import assert from "node:assert/strict";
import test from "node:test";

const store = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, String(value)) };
globalThis.window = { addEventListener() {}, dispatchEvent() {}, location: { hash: "" }, matchMedia: () => ({ matches: false, addEventListener() {} }) };
globalThis.document = { addEventListener() {}, documentElement: { dataset: {}, style: { setProperty() {} } }, querySelector: () => null, querySelectorAll: () => [] };

const { renderEditableGroup, recommendedSettingsUpdates, firstInvalidChangedSettingsControl } = await import("../../web/js/settings.js");
const { renderHealthPayloadForTest } = await import("../../web/js/health.js");
const { t, setLanguage } = await import("../../web/js/i18n.js");

const group = { title: "settings.edit_paths", fields: [
  { env: "FFMPEG_PATH", path: ["paths", "ffmpeg"] },
  { env: "INPUT_RECORDINGS_DIR", path: ["directories", "input_recordings"] },
  { env: "WHISPER_LANGUAGE", path: ["whisper", "language"] },
] };
const settings = { paths: { ffmpeg: "custom-local-ffmpeg" }, directories: { input_recordings: "recordings" } };
const field = (html, env) => html.split(`data-env="${env}"`)[1].split(">")[0];

test("settings displays custom tool path as read-only but normal settings remain editable", () => {
  const locked = renderEditableGroup(group, settings, []);
  assert.match(field(locked, "FFMPEG_PATH"), /readonly/);
  assert.match(field(locked, "FFMPEG_PATH"), /custom-local-ffmpeg/);
  assert.match(field(locked, "INPUT_RECORDINGS_DIR"), /readonly/);
  assert.doesNotMatch(field(locked, "WHISPER_LANGUAGE"), /readonly/);
  assert.ok(locked.includes(t("settings.web_tool_path_read_only")));
  assert.ok(!Object.hasOwn(recommendedSettingsUpdates([group], settings, []), "FFMPEG_PATH"));
  const optIn = renderEditableGroup(group, settings, [], 0, { web_tool_paths_allowed: true });
  assert.doesNotMatch(field(optIn, "FFMPEG_PATH"), /readonly/);
  assert.match(field(optIn, "INPUT_RECORDINGS_DIR"), /readonly/);
  assert.ok(optIn.includes(t("settings.web_tool_path_read_only")));
});

test("locked path cannot cause invalid normal settings submission", () => {
  const locked = { value: "", dataset: { toolPathLocked: "1", original: "custom" }, checkValidity: () => false };
  const editable = { value: "oops", dataset: { original: "original" }, checkValidity: () => false };
  assert.equal(firstInvalidChangedSettingsControl([locked, editable]), editable);
});

test("health has bilingual manual-config hint rather than misleading path edit link", () => {
  const payload = { checks: [{ name: "ffmpeg_path", path: "custom-local-ffmpeg", exists: true, version: "test" }] };
  const locked = renderHealthPayloadForTest(payload);
  assert.ok(locked.includes(t("settings.web_tool_path_read_only")));
  assert.ok(!locked.includes('class="health-path-edit-link"'));
  const optIn = renderHealthPayloadForTest({ ...payload, security: { web_tool_paths_allowed: true } });
  assert.ok(optIn.includes('class="health-path-edit-link"'));
  setLanguage("zh");
  assert.ok(renderHealthPayloadForTest(payload).includes("修改 .env"));
  setLanguage("en");
});
