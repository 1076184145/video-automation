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
globalThis.window = {
  addEventListener() {}, dispatchEvent() { return true; }, location: { hash: "" }, setTimeout: () => 0, clearTimeout() {},
  matchMedia: () => ({ matches: true, addEventListener() {} }), isSecureContext: true,
};
globalThis.requestAnimationFrame = (run) => run();

// Just enough of a page for a button, the confirm dialog, a toast and a message box.
let opened = [];
const boxes = {};
const element = (more = {}) => ({
  listeners: {}, dataset: {}, style: {}, classList: { add() {}, remove() {}, contains: () => false }, innerHTML: "", textContent: "",
  setAttribute() {}, remove() { this.isConnected = false; }, addEventListener(type, run) { this.listeners[type] = run; }, removeEventListener() {},
  appendChild(child) { child.isConnected = true; opened.push(child); }, querySelector: () => null, querySelectorAll: () => [], getAnimations: () => [], ...more,
});
globalThis.document = {
  documentElement: { dataset: {}, style: { setProperty() {} } }, body: element(), activeElement: null, createElement: () => element(),
  addEventListener() {}, removeEventListener() {}, querySelector: () => null, querySelectorAll: () => [], getElementById: (id) => boxes[id] || null,
};

const { setLanguage, t } = await import("../../web/js/i18n.js");
const { en } = await import("../../web/js/i18n-en.js");
const { zh } = await import("../../web/js/i18n-zh.js");
const { API } = await import("../../web/js/api.js");
const { renderClips } = await import("../../web/js/clip-editor.js");
const { renderEnhancements } = await import("../../web/js/enhancement-panel.js");
const { bindDownloadActions, bindJobActions } = await import("../../web/js/job-actions.js");
const { QUICK_PROFILE_CHOICES } = await import("../../web/js/new-job-view.js");
const { renderProjects, renderProjectsView } = await import("../../web/js/projects.js");
const { renderPublishCenter } = await import("../../web/js/publish-center.js");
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

/** Click a button of a page whose clicks go to `handler`, answer its question with yes, and wait until it is done. */
async function clickAndConfirm(handler, target) {
  opened = [];
  const done = handler({ target });
  for (let i = 0; i < 50 && !opened.length; i += 1) await new Promise((resolve) => setTimeout(resolve, 1));
  opened[0].listeners.click({ target: { closest: (selector) => selector === "[data-confirm-accept]" } });
  await done;
}

const DETAIL = "<img src=x> in use";
const ESCAPED = "&lt;img src=x&gt; in use";

for (const [language, hints, platforms, jobFailed, itemFailed, copied, manual, manifest] of [
  ["en", {
    "add-clip": "Add a 5-second row that starts where the last row ends",
    "batch-keep-clips": "Turn Keep on for the selected rows only",
    "batch-drop-clips": "Turn Keep off for the selected rows only. They stay in the list.",
    "batch-delete-clips": "Remove the selected rows after you confirm. The source video is not changed.",
    "save-cuts": "Save cuts. The preview usually updates automatically.",
  }, ["Douyin", "Bilibili", "YouTube Shorts"], "Could not delete job:", "Could not delete:", "Copied", "Manual upload", "Download publish manifest (JSON)"],
  ["zh", {
    "add-clip": "在末尾添加一行 5 秒的片段，从最后一行的结束时间开始",
    "batch-keep-clips": "只把选中的行设为保留",
    "batch-drop-clips": "只把选中的行取消保留，这些行仍在列表中",
    "batch-delete-clips": "确认后移除选中的行，源视频不受影响",
    "save-cuts": "保存剪辑点，通常会自动更新预览",
  }, ["抖音", "B站", "YouTube Shorts"], "删除任务失败：", "删除失败：", "已复制", "手动上传", "下载发布清单（JSON）"],
]) {
  test(`the clip buttons say what they do (${language})`, () => {
    setLanguage(language);
    const html = renderClips({ clips: [{ start: 0, end: 2, keep: true }] }, null);
    for (const [id, hint] of Object.entries(hints)) assert.ok(html.includes(`id="${id}" type="button" title="${hint}">`), id);
  });

  test(`a creator kit shows the name of its platform and keeps its ID (${language})`, () => {
    setLanguage(language);
    const card = (platform) => renderProjectsView({ kits: [{ id: "k", name: "Kit", platform, aspect: "9:16" }] }).split('id="kit-list"')[1].match(/<p>(.*?)<\/p>/)[1];
    const ids = ["douyin", "bilibili", "youtube_shorts"];
    const options = [...renderProjectsView().split('id="kit-platform"')[1].split("</select>")[0].matchAll(/<option value="(.*?)">(.*?)</g)];
    assert.deepEqual(options.map((match) => match.slice(1)), ids.map((id, index) => [id, platforms[index]]));
    assert.deepEqual(ids.map(card), platforms.map((name) => `${name} · 9:16`));
    assert.deepEqual([card("<b>kick</b>"), card(""), card(undefined)], ["&lt;b&gt;kick&lt;/b&gt; · 9:16", "— · 9:16", "— · 9:16"]);
  });

  test(`a refused deletion says so in one language and keeps the reason (${language})`, async () => {
    setLanguage(language);
    const original = { ...API };
    const refuse = async () => { throw new Error(DETAIL); };
    Object.assign(API, { deleteJob: refuse, deleteProject: refuse, deleteCreatorKit: refuse, getProjects: async () => ({ items: [] }), getCreatorKits: async () => ({ items: [] }) });
    try {
      boxes["job-action-message"] = element();
      let clicked = null;
      bindJobActions({ addEventListener(type, handler) { clicked = handler; } }, "talk", async () => {});
      await clickAndConfirm(clicked, element({ id: "delete-job" }));
      assert.equal(boxes["job-action-message"].innerHTML, `<div class="error">${jobFailed} ${ESCAPED}</div>`);

      const app = boxes.app = element();
      const leave = await renderProjects();
      for (const kind of ["deleteProject", "deleteKit"]) {
        const button = element({ dataset: { [kind]: "one" } });
        button.closest = (selector) => (selector === (kind === "deleteKit" ? "[data-delete-kit]" : "[data-delete-project]") ? button : null);
        await clickAndConfirm(app.listeners.click, button);
        assert.ok(opened.at(-1).innerHTML.includes(`<span>${itemFailed} ${ESCAPED}</span>`), kind);
      }
      leave();
    } finally {
      Object.assign(API, original);
      for (const id of Object.keys(boxes)) delete boxes[id];
    }
  });

  test(`copying a path says it is copied (${language})`, async () => {
    setLanguage(language);
    const written = [];
    navigator.clipboard = { writeText: async (value) => { written.push(value); } };
    const button = element({ dataset: { copyPath: "D:/jobs/talk/final.mp4" }, textContent: "Copy" });
    button.closest = () => button;
    let clicked = null;
    bindDownloadActions({ addEventListener(type, handler) { clicked = handler; } });
    const later = globalThis.setTimeout;
    globalThis.setTimeout = () => 0;
    try { await clicked({ target: button }); } finally { globalThis.setTimeout = later; }
    assert.deepEqual([button.textContent, written], [copied, ["D:/jobs/talk/final.mp4"]]);
  });

  test(`a publish package says how it is uploaded (${language})`, () => {
    setLanguage(language);
    const badge = (handoff) => renderEnhancements("talk", new Map(), { publishPackage: { platforms: [{ name: "douyin", handoff }] } })
      .split('class="publish-platform-head"')[1].match(/<span class="badge optional">(.*?)<\/span>/)[1];
    assert.deepEqual([badge({ mode: "manual_upload" }), badge({}), badge(undefined)], [manual, manual, manual]);
    assert.equal(badge({ mode: "<b>direct</b>" }), "&lt;b&gt;direct&lt;/b&gt;");
  });

  test(`the link to publish_package.json says what it downloads (${language})`, () => {
    setLanguage(language);
    const html = renderPublishCenter({ attempts: [{ id: "a", job_name: "my talk", provider: "bilibili", status: "failed", action: "open_manual_package" }] });
    assert.ok(html.includes(`<a class="button compact-button" href="/jobs/my%20talk/files/publish_package.json?download=1">${manifest}</a>`));
  });
}
