// Approving a job (web/js/approval.js): confirmed short speech needs no question, short clips without confirmed speech
// are asked about once, in the interface language, and every other finding is reported as the reason.
// Run by tests/public/test_approval_ui.py, or directly: node --test tests/public/test_approval.mjs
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
  addEventListener() {}, dispatchEvent() { return true; }, setTimeout, clearTimeout,
  matchMedia: () => ({ matches: true, addEventListener() {} }), location: { origin: "http://127.0.0.1" },
};
globalThis.requestAnimationFrame = (run) => run();

// Just enough of a page for the confirm dialog: its markup, and its two buttons.
let dialog = null;
globalThis.document = {
  documentElement: {}, activeElement: null, getElementById: () => null,
  addEventListener() {}, removeEventListener() {},
  body: { appendChild(element) { dialog = element; element.isConnected = true; }, classList: { add() {}, remove() {} } },
  createElement() {
    const listeners = {};
    return {
      listeners, dataset: {}, style: {}, classList: { add() {}, remove() {}, contains: () => false }, innerHTML: "",
      setAttribute() {}, remove() { this.isConnected = false; }, addEventListener(type, run) { listeners[type] = run; },
      querySelector: () => null, querySelectorAll: () => [], getAnimations: () => [],
    };
  },
};

const requests = [];
let replies = [];
globalThis.fetch = async (url, options = {}) => {
  requests.push({ url: String(url), method: options.method, body: options.body ? JSON.parse(options.body) : null });
  const { status, payload } = replies.shift();
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
};

const i18n = await import("../../web/js/i18n.js");
const { approvalErrorMessage, approveJob } = await import("../../web/js/approval.js");
const { renderQualityGate } = await import("../../web/js/job-actions.js");

const CLIPS = [{ clip_index: 1, start: 8.612, end: 9.432 }, { clip_index: 4, start: 71.2, end: 71.9 }];
const unconfirmed = { code: "short_clips_unconfirmed", message: "server text", clips: CLIPS, confirm_token: "a1b2" };
const refused = (...blocking) => ({
  status: 409,
  payload: { error: { code: "quality_gate_failed", message: "Quality checks must be resolved before approval", details: { blocking } } },
});
const approved = { status: 200, payload: { status: "done" } };

async function answer(button) {
  for (let i = 0; i < 50 && !dialog; i += 1) await new Promise((resolve) => setTimeout(resolve, 1));
  assert.ok(dialog, "no question was asked");
  const { innerHTML, listeners } = dialog;
  dialog = null;
  listeners.click({ target: { closest: (selector) => selector === button } });
  return innerHTML;
}

test.beforeEach(() => { requests.length = 0; replies = []; dialog = null; i18n.setLanguage("en"); });

test("a job without open findings is approved without a question", async () => {
  replies = [approved];
  assert.equal(await approveJob("my job"), true);
  assert.deepEqual(requests.map(({ url, method, body }) => [url, method, body]), [["/jobs/my%20job/approve", "POST", {}]]);
  assert.equal(dialog, null);
});

for (const [language, texts] of [
  ["en", ["Approve with very short clips?", "0:08.6–0:09.4, 1:11.2–1:11.9", "Nothing is edited or rendered again."]],
  ["zh", ["包含很短的片段，仍要通过吗？", "0:08.6–0:09.4、1:11.2–1:11.9", "不会重新渲染"]],
]) {
  test(`short clips without confirmed speech are asked about and then approved as they are (${language})`, async () => {
    i18n.setLanguage(language);
    replies = [refused(unconfirmed), approved];
    const result = approveJob("job");
    const question = await answer("[data-confirm-accept]");
    for (const text of texts) assert.ok(question.includes(text), `${text} is missing in ${question}`);
    assert.equal(await result, true);
    assert.deepEqual(requests.map((request) => request.body), [{}, { confirm_short_clips: "a1b2" }]);
    assert.ok(requests.every((request) => request.url === "/jobs/job/approve"), "only the approval may be sent");
  });
}

test("declining leaves the job waiting", async () => {
  replies = [refused(unconfirmed)];
  const result = approveJob("job");
  await answer("[data-confirm-cancel]");
  assert.equal(await result, false);
  assert.equal(requests.length, 1);
});

test("other findings are not offered for confirmation; the reason is shown in the interface language", async () => {
  const outdated = { code: "render_outdated", message: "server text" };
  for (const checks of [[outdated], [unconfirmed, outdated], [{ ...unconfirmed, confirm_token: "" }]]) {
    replies = [refused(...checks)];
    const error = await approveJob("job").then(() => null, (failure) => failure);
    assert.ok(error, "the approval must fail");
    assert.equal(dialog, null);
  }
  replies = [refused(outdated)];
  const error = await approveJob("job").catch((failure) => failure);
  assert.equal(approvalErrorMessage(error), "Quality checks must be resolved before approval. The video does not match the current clips. Render it again.");
  i18n.setLanguage("zh");
  assert.equal(approvalErrorMessage(error), "请先处理所有质量检查阻塞项，再通过审核。 视频与当前剪辑片段不一致，请重新生成视频。");
});

test("the review panel names the clips in both languages", () => {
  const advisory = { status: "advisory", blocking: [], advisory: [{ code: "short_speech_clips", message: "server text", clips: CLIPS.slice(0, 1) }] };
  for (const [language, texts] of [
    ["en", ["Some clips are very short because each holds a short spoken word between two pauses.", "Clips: 0:08.6–0:09.4"]],
    ["zh", ["部分片段很短，因为每段只保留了停顿之间的一个短词。", "片段: 0:08.6–0:09.4"]],
  ]) {
    i18n.setLanguage(language);
    const html = renderQualityGate(advisory);
    for (const text of texts) assert.ok(html.includes(text), `${text} is missing in ${html}`);
    assert.ok(html.includes("quality-gate advisory") && !html.includes("server text"));
  }
  i18n.setLanguage("en");
  assert.ok(renderQualityGate({ blocking: [unconfirmed], advisory: [] }).includes("approving asks you to confirm them"));
});
