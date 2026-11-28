import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = {
  getItem() {
    return "en";
  },
  setItem() {},
  removeItem() {},
};

Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: { language: "en", platform: "test" },
});

globalThis.window = {
  addEventListener() {},
};

const { bindTranscriptEditor, collectEditedTranscriptForTest, renderTranscript, showTranscriptSaveState } = await import(
  "../web/js/transcript-editor.js"
);
const { API } = await import("../web/js/api.js");
const { t } = await import("../web/js/i18n.js");

// Every job page renders into the same #app root; this stands in for it, with only the Save button.
function fakeJobRoot() {
  const listeners = {};
  const button = {
    id: "save-transcript", dataset: {}, disabled: false, innerHTML: "Save", textContent: "",
    classList: { add() {}, remove() {}, contains: () => false }, setAttribute() {}, removeAttribute() {},
  };
  return {
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) { listeners[type] = (listeners[type] || []).filter((item) => item !== fn); },
    querySelector: (selector) => (selector === "#save-transcript" ? button : null),
    querySelectorAll: () => [],
    clickSave: () => Promise.all((listeners.click || []).map((fn) => fn({ target: button }))),
  };
}

// A page-wide message box and toast container, as on the real page.
function fakePage() {
  const page = { box: { innerHTML: "" }, toasts: [] };
  const container = { appendChild: (toast) => page.toasts.push(toast) };
  globalThis.document = {
    getElementById: (id) => (id === "transcript-editor-message" ? page.box : id === "toast-container" ? container : null),
    createElement: () => ({ setAttribute() {}, querySelector: () => ({ addEventListener() {} }) }),
  };
  globalThis.window.setTimeout = () => 0;
  return page;
}

// Job A's save is held open, the root is rebound (an in-app navigation, or a re-render of the same job), then A's
// request settles. Returns what the shared page shows afterwards.
async function saveAcrossRebind(nextJob, settle) {
  const page = fakePage();
  const root = fakeJobRoot();
  const original = API.updateTranscript;
  let finish;
  API.updateTranscript = () => new Promise((resolve, reject) => { finish = { resolve, reject }; });
  try {
    const unbindA = bindTranscriptEditor(root, "job-a", async () => {}, () => {});
    const saving = root.clickSave();
    let unbindNext = unbindA;
    if (nextJob !== "job-a" || settle.rebind) {
      unbindA();
      unbindNext = bindTranscriptEditor(root, nextJob, async () => {}, () => {});
    }
    settle.run(finish);
    await saving;
    unbindNext();
    return { message: page.box.innerHTML, toasts: page.toasts.length };
  } finally {
    API.updateTranscript = original;
    delete globalThis.document;
    delete globalThis.window.setTimeout;
  }
}

test("a transcript save's result is not shown on another job's page after an in-app navigation", async () => {
  for (const [label, run] of [
    ["saved", (finish) => finish.resolve({})],
    ["held (202)", (finish) => finish.resolve({ pending: true })],
    ["failed", (finish) => finish.reject(new Error("forced failure"))],
  ]) {
    const shown = await saveAcrossRebind("job-b", { run });
    assert.deepEqual(shown, { message: "", toasts: 0 }, label);
  }
});

test("a transcript save's result is still shown while its job is on screen, also after a re-render", async () => {
  for (const rebind of [false, true]) {
    const saved = await saveAcrossRebind("job-a", { rebind, run: (finish) => finish.resolve({}) });
    assert.ok(saved.message.includes(t("job.save_transcript_preview")), `rebind=${rebind}`);
    assert.equal(saved.toasts, 1);
    const failed = await saveAcrossRebind("job-a", { rebind, run: (finish) => finish.reject(new Error("forced failure")) });
    assert.ok(failed.message.includes("forced failure"), `rebind=${rebind}`);
    assert.equal(failed.toasts, 1);
  }
});

test("showTranscriptSaveState reports a held, failed or applied deferred save in the message box", () => {
  const box = { innerHTML: "", get textContent() { return this.innerHTML.replace(/<[^>]+>/g, ""); } };
  globalThis.document = { getElementById: (id) => (id === "transcript-editor-message" ? box : null) };
  try {
    showTranscriptSaveState(null);
    assert.equal(box.innerHTML, "");
    showTranscriptSaveState({ state: "pending", error: null });
    assert.equal(box.textContent, t("job.save_transcript_pending"));
    showTranscriptSaveState({ state: "applied", error: null }); // replaces only the pending notice
    assert.equal(box.textContent, t("job.save_transcript_preview"));
    showTranscriptSaveState({ state: "applied", error: null }); // leaves any other message alone
    assert.equal(box.textContent, t("job.save_transcript_preview"));
    showTranscriptSaveState({ state: "failed", error: "<b>forced</b> failure" });
    assert.match(box.innerHTML, /^<div class="error">/);
    assert.match(box.innerHTML, /&lt;b&gt;forced&lt;\/b&gt; failure/);
    assert.ok(box.innerHTML.includes(t("job.save_transcript_failed")));
  } finally {
    delete globalThis.document;
  }
});

test("renderTranscript creates editable transcript rows with escaped text", () => {
  const html = renderTranscript({
    backend: "funasr",
    model: "paraformer-zh",
    device: "cuda:0",
    segments: [{ start: 1.25, end: 3.5, text: "<hello> & world" }],
  });

  assert.match(html, /class="transcript-editor"/);
  assert.match(html, /data-start="1.25"/);
  assert.match(html, /data-end="3.5"/);
  assert.match(html, /&lt;hello&gt; &amp; world/);
  assert.match(html, /FunASR/);
  assert.match(html, /paraformer-zh/);
  assert.match(html, /cuda:0/);
});

test("collectEditedTranscript returns trimmed text and numeric timings", () => {
  const root = {
    querySelectorAll() {
      return [
        { dataset: { start: "0", end: "1.5" }, value: " hello " },
        { dataset: { start: "2", end: "4" }, value: "world" },
      ];
    },
  };

  assert.deepEqual(collectEditedTranscriptForTest(root), [
    { start: 0, end: 1.5, text: "hello" },
    { start: 2, end: 4, text: "world" },
  ]);
});
