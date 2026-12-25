// The transcript editor names the saved transcript its text was loaded from, so that a window left open cannot undo what
// another one saved (web/js/transcript-editor.js). And the words a page shows for a cut are those with their own times,
// written as in the transcript (web/js/kept-transcript.js).
// Run by tests/public/test_transcript_editor_saves_ui.py, or directly: node --test tests/public/test_transcript_editor_saves.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; }, setTimeout: () => 0 };

const page = { box: { innerHTML: "" }, toasts: [] };
globalThis.document = {
  documentElement: {},
  getElementById: (id) => (id === "transcript-editor-message" ? page.box : id === "toast-container" ? { appendChild: (toast) => page.toasts.push(toast) } : null),
  createElement: () => ({ setAttribute() {}, querySelector: () => ({ addEventListener() {} }) }),
};

const i18n = await import("../../web/js/i18n.js");
const { en } = await import("../../web/js/i18n-en.js");
const { zh } = await import("../../web/js/i18n-zh.js");
const { API } = await import("../../web/js/api.js");
const { loadTranscript } = await import("../../web/js/job-detail-data.js");
const { projectKeptTranscript } = await import("../../web/js/kept-transcript.js");
const { createDraftSaver, loadReviewDraft, saveReviewDraft } = await import("../../web/js/review-drafts.js");
const { bindTranscriptEditor, renderTranscript, saveFailureMessage, showTranscriptSaveState } = await import("../../web/js/transcript-editor.js");

const SEGMENTS = [{ start: 0, end: 2, text: "one two", words: [{ start: 0, end: 1, word: "one" }, { start: 1, end: 2, word: "two" }] }, { start: 3, end: 4, text: "three" }];

function conflict(current) {
  return Object.assign(new Error("The saved transcript no longer matches"), {
    payload: { error: { code: "transcript_version_conflict" }, transcript_version: current },
  });
}

// The job page's root, with the Save button, the rows' data and two rows.
function editor(versions) {
  page.box.innerHTML = "";
  page.toasts.length = 0;
  const listeners = {};
  const data = { textContent: JSON.stringify(SEGMENTS) };
  const inputs = SEGMENTS.map((segment, index) => ({ dataset: { index: String(index), start: String(segment.start), end: String(segment.end) }, value: segment.text }));
  const button = {
    id: "save-transcript", dataset: {}, disabled: false, innerHTML: "Save", textContent: "",
    classList: { add() {}, remove() {} }, setAttribute() {}, removeAttribute() {},
  };
  const root = {
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    removeEventListener() {},
    querySelector: (selector) => ({ "#save-transcript": button, "[data-transcript-data]": data })[selector] || null,
    querySelectorAll: (selector) => (selector === "[data-transcript-row] .transcript-input" ? inputs : []),
  };
  const calls = { reloads: 0, reloadOptions: [], requests: [] };
  const unbind = bindTranscriptEditor(root, "talk", async (options) => { calls.reloads += 1; calls.reloadOptions.push(options); }, () => {}, () => {}, () => {}, versions);
  // Typing in a row: the editor hears an input event from inside .transcript-editor.
  const type = (index, text) => {
    inputs[index].value = text;
    listeners.input.forEach((fn) => fn({ target: { closest: (selector) => (selector === ".transcript-editor" ? {} : null) } }));
  };
  const click = (target) => Promise.all(listeners.click.map((fn) => fn({ target })));
  return { calls, inputs, type, unbind, click, save: () => click(button) };
}

// An answer the test gives when it likes, as a slow save would come.
function later() {
  let give;
  const answer = new Promise((resolve) => { give = resolve; });
  return { answer, give };
}

async function withServer(answers, run) {
  const original = API.updateTranscript;
  const requests = [];
  API.updateTranscript = async (...args) => {
    requests.push(args);
    const answer = await answers.shift();
    if (answer instanceof Error) throw answer;
    return answer;
  };
  try {
    return await run(requests);
  } finally {
    API.updateTranscript = original;
    storage.delete("video-automation.review-draft.v1:talk:transcript");
  }
}

test("a save names the transcript the rows were loaded from and goes on from the one it saved", async () => {
  await withServer([{ transcript_version: "v2" }], async (requests) => {
    const versions = { saved: "v1", held: null };
    const { calls, inputs, save, unbind } = editor(versions);
    inputs[0].value = "one too";
    await save();
    const [name, segments, expected] = requests[0];
    assert.deepEqual([name, expected], ["talk", "v1"]);
    assert.deepEqual(segments, [{ start: 0, end: 2, text: "one too" }, { start: 3, end: 4, text: "three" }]);
    assert.deepEqual(versions, { saved: "v2", held: null });
    assert.equal(calls.reloads, 1);
    assert.deepEqual(calls.reloadOptions, [undefined], "nothing was typed while saving: the rows are loaded again");
    assert.equal(loadReviewDraft("talk", "transcript"), null);
    unbind();
  });
});

for (const [language, kept] of [
  ["en", "Transcript saved. Cut suggestions and subtitles were updated; old previews were invalidated. Unsaved edits are kept as a local draft."],
  ["zh", "转写文本已保存，剪辑建议和字幕已更新，旧预览已失效。 未保存的修改已作为草稿保留在本机。"],
]) {
  test(`an edit typed while the save is on its way stays on the page, unsaved, on top of what was saved (${language})`, async () => {
    i18n.setLanguage(language);
    const slow = later();
    await withServer([slow.answer, { transcript_version: "v3" }], async (requests) => {
      const versions = { saved: "v1", held: null };
      const { calls, inputs, save, type, unbind } = editor(versions);
      type(0, "one too");
      const saving = save();
      type(1, "three four");
      slow.give({ transcript_version: "v2" });
      await saving;
      assert.deepEqual(requests[0][1].map((segment) => segment.text), ["one too", "three"], "the save carried what was there when it was clicked");
      assert.equal(inputs[1].value, "three four");
      assert.deepEqual(calls.reloadOptions, [{ keepTranscriptEdits: true }], "the reload keeps the rows");
      const draft = loadReviewDraft("talk", "transcript");
      assert.deepEqual(draft.data.map((segment) => segment.text), ["one too", "three four"]);
      assert.deepEqual(draft.transcript_versions, { saved: "v2", held: null }, "it builds on the transcript just saved");
      assert.ok(page.box.innerHTML.includes(kept), page.box.innerHTML);
      // Saving it later sends it against that transcript, and then nothing is left unsaved.
      await save();
      assert.deepEqual(requests[1][1].map((segment) => segment.text), ["one too", "three four"]);
      assert.equal(requests[1][2], "v2");
      assert.equal(loadReviewDraft("talk", "transcript"), null);
      assert.deepEqual(calls.reloadOptions[1], undefined);
      unbind();
    });
    i18n.setLanguage("en");
  });
}

test("an edit typed before the page was left during a save stays as its draft, on top of what was saved", async () => {
  const slow = later();
  await withServer([slow.answer], async (requests) => {
    const versions = { saved: "v1", held: null };
    const { save, type, unbind } = editor(versions);
    type(0, "one too");
    const saving = save();
    type(1, "three four");
    unbind();  // the page is left before the answer: it stores its rows as the draft
    slow.give({ transcript_version: "v2" });
    await saving;
    assert.equal(requests.length, 1);
    const draft = loadReviewDraft("talk", "transcript");
    assert.deepEqual(draft.data.map((segment) => segment.text), ["one too", "three four"]);
    assert.deepEqual(draft.transcript_versions, { saved: "v2", held: null });
  });
});

test("a draft another window wrote while the page was away is left as it is, with the transcript it was made in", async () => {
  const slow = later();
  await withServer([slow.answer], async () => {
    const versions = { saved: "v1", held: null };
    const { save, type, unbind } = editor(versions);
    type(0, "one too");
    const saving = save();
    type(1, "three four");
    unbind();
    saveReviewDraft("talk", "transcript", [{ start: 0, end: 2, text: "one two" }, { start: 3, end: 4, text: "elsewhere" }], undefined, { saved: "v1", held: null });
    slow.give({ transcript_version: "v2" });
    await saving;
    const draft = loadReviewDraft("talk", "transcript");
    assert.deepEqual(draft.data.map((segment) => segment.text), ["one two", "elsewhere"]);
    assert.deepEqual(draft.transcript_versions, { saved: "v1", held: null }, "its save is refused (409) rather than undoing this one");
  });
});

test("a page left during a save with nothing new typed leaves no draft", async () => {
  const slow = later();
  await withServer([slow.answer], async () => {
    const { save, type, unbind } = editor({ saved: "v1", held: null });
    type(0, "one too");
    const saving = save();
    unbind();
    slow.give({ transcript_version: "v2" });
    await saving;
    assert.equal(loadReviewDraft("talk", "transcript"), null);
  });
});

test("the request carries the version only if there is one", async () => {
  const original = globalThis.fetch;
  const bodies = [];
  globalThis.fetch = async (url, options) => {
    bodies.push([String(url), JSON.parse(options.body)]);
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  };
  try {
    await API.updateTranscript("a b", SEGMENTS, "v1");
    await API.updateTranscript("a b", SEGMENTS);
  } finally {
    globalThis.fetch = original;
  }
  assert.ok(bodies[0][0].endsWith("/jobs/a%20b/transcript"));
  assert.deepEqual(bodies.map(([, body]) => Object.keys(body)), [["segments", "expected_version"], ["segments"]]);
  assert.equal(bodies[0][1].expected_version, "v1");
});

for (const [language, message, action] of [
  ["en", "The saved transcript has changed since you began this edit. Nothing was saved, and your edit is still here.", "Load saved transcript"],
  ["zh", "您开始编辑后，已保存的转写文本发生了变化。本次没有保存，您的修改仍保留在这里。", "载入已保存的转写文本"],
]) {
  test(`an edit of an earlier transcript is kept in the window and not saved (${language})`, async () => {
    i18n.setLanguage(language);
    await withServer([conflict("v2")], async (requests) => {
      const versions = { saved: "v1", held: null };
      const { calls, inputs, save, unbind } = editor(versions);
      inputs[0].value = "one too";
      saveReviewDraft("talk", "transcript", [{ start: 0, end: 2, text: "one too" }], undefined, versions);
      await save();
      assert.equal(requests.length, 1, "it is not sent again on its own");
      assert.ok(page.box.innerHTML.includes(message) && page.box.innerHTML.includes(action), page.box.innerHTML);
      assert.ok(page.box.innerHTML.includes('id="reload-latest-transcript"'));
      assert.equal(page.toasts.length, 1);
      assert.equal(calls.reloads, 0);
      assert.equal(inputs[0].value, "one too");
      assert.equal(loadReviewDraft("talk", "transcript").data[0].text, "one too");
      assert.deepEqual(versions, { saved: "v1", held: null }, "saving again is refused again");
      unbind();
    });
    i18n.setLanguage("en");
  });
}

test("an edit that goes on after a held save follows that save, and only that one", async () => {
  // 202: the server will save it when the render ends. The draft remembers which transcript that will leave.
  const versions = { saved: "v1", held: null };
  await withServer([{ pending: true, held_version: "v2" }, conflict("v2"), { transcript_version: "v3" }], async (requests) => {
    const { inputs, save, unbind } = editor(versions);
    inputs[0].value = "one too";
    saveReviewDraft("talk", "transcript", [{ start: 0, end: 2, text: "one too" }], undefined, versions);
    await save();
    assert.deepEqual(versions, { saved: "v1", held: "v2" });
    assert.deepEqual(loadReviewDraft("talk", "transcript").transcript_versions, { saved: "v1", held: "v2" });
    // The render has ended, the page has not heard of it yet, and the user saves a further edit.
    inputs[0].value = "one too many";
    await save();
    assert.deepEqual(requests.map(([, , expected]) => expected), ["v1", "v1", "v2"]);
    assert.deepEqual(versions, { saved: "v3", held: null });
    unbind();
  });
  await withServer([conflict("v9")], async (requests) => {
    const other = { saved: "v1", held: "v2" };
    const { save, unbind } = editor(other);
    await save();
    assert.equal(requests.length, 1, "somebody else saved v9");
    assert.ok(page.box.innerHTML.includes("reload-latest-transcript"));
    unbind();
  });
});

const IN_USE = {
  en: "The video is in use. Your edit wasn’t saved. Close the player or editor using the video, then save again.",
  zh: "视频正在使用中，修改尚未保存。请关闭正在使用该视频的播放器或编辑器，然后重新保存。",
};

for (const language of ["en", "zh"]) {
  test(`a video in use is named with what to do, the edit stays, and saving again saves it once (${language})`, async () => {
    i18n.setLanguage(language);
    const locked = Object.assign(new Error("The video is in use. Your edit wasn't saved."), { status: 409, payload: { error: { code: "video_in_use", retryable: true } } });
    await withServer([locked, { transcript_version: "v2" }], async (requests) => {
      const { calls, inputs, save, type, unbind } = editor({ saved: "v1", held: null });
      type(0, "one too");
      await save();
      assert.ok(page.box.innerHTML.includes(IN_USE[language]), page.box.innerHTML);
      assert.deepEqual([inputs[0].value, calls.reloads], ["one too", 0], "the edit stands in its row");
      await save();
      assert.deepEqual(requests.map((request) => [request[1][0].text, request[2]]), [["one too", "v1"], ["one too", "v1"]]);
      assert.equal(calls.reloads, 1);
      unbind();
    });
    // The same for an edit the server held, now and after a restart.
    showTranscriptSaveState({ state: "failed", error: "The video is in use. Your edit wasn't saved.", code: "video_in_use" });
    assert.ok(page.box.innerHTML.includes(IN_USE[language]), page.box.innerHTML);
    showTranscriptSaveState({ state: "failed", error: "<disk> full" });
    assert.ok(page.box.innerHTML.includes(`${i18n.t("job.save_transcript_failed")}&lt;disk&gt; full`), page.box.innerHTML);
    assert.equal(saveFailureMessage("job.save_cuts_failed", "no", undefined), `${i18n.t("job.save_cuts_failed")}no`);
    i18n.setLanguage("en");
  });
}

test("a held save without a draft writes none", async () => {
  await withServer([{ pending: true }], async () => {
    const { save, unbind } = editor({ saved: "v1", held: null });
    await save();
    assert.equal(loadReviewDraft("talk", "transcript"), null);
    unbind();
  });
});

test("a transcript draft keeps its version, and clip drafts and drafts without one stay as they were", () => {
  const store = new Map();
  const memory = { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: (key) => store.delete(key) };
  saveReviewDraft("talk", "transcript", SEGMENTS, memory, { saved: "v1", held: null });
  assert.deepEqual(loadReviewDraft("talk", "transcript", memory).transcript_versions, { saved: "v1", held: null });
  saveReviewDraft("talk", "transcript", SEGMENTS, memory, { saved: null, held: null });
  assert.ok(!("transcript_versions" in loadReviewDraft("talk", "transcript", memory)));
  saveReviewDraft("talk", "cuts", [{ start: 0, end: 1 }], memory, "a".repeat(64));
  const cuts = loadReviewDraft("talk", "cuts", memory);
  assert.equal(cuts.base_version, "a".repeat(64));
  assert.ok(!("transcript_versions" in cuts));
});

test("a draft written by the timer has the version known by then", async () => {
  const versions = { saved: "v1", held: null };
  const saver = createDraftSaver("talk", "transcript", () => SEGMENTS, 5, () => versions);
  saver.schedule();
  versions.held = "v2";  // the save is answered before the timer fires
  await new Promise((resolve) => { setTimeout(resolve, 30); });
  assert.deepEqual(loadReviewDraft("talk", "transcript").transcript_versions, { saved: "v1", held: "v2" });
  storage.delete("video-automation.review-draft.v1:talk:transcript");
});

test("the words of a partly kept line are written as in the transcript", () => {
  const timed = (text, words) => [{ start: 0, end: words.length, text, words: words.map((word, i) => ({ start: i, end: i + 1, word })) }];
  const shown = (segments, start, end) => projectKeptTranscript(segments, [{ start, end }]).map((item) => item.text);
  assert.deepEqual(shown(timed("Well, we can't stop now.", ["Well,", "we", "can't", "stop", "now."]), 0, 3), ["Well, we can't"]);
  assert.deepEqual(shown(timed("Well, we can't stop now.", [" Well,", " we", " can't", " stop", " now."]), 2, 5), ["can't stop now."]);
  assert.deepEqual(shown(timed("the cat and the dog", ["the", "cat", "and", "the", "dog"]), 1, 5), ["cat and the dog"]);
  assert.deepEqual(shown(timed("今天天气很好，我们去 NASA 参观", ["今天", "天气", "很好，", "我们", "去", "NASA", "参观"]), 2, 7), ["很好，我们去 NASA 参观"]);
  assert.deepEqual(shown(timed("something else", ["one", "two"]), 0, 1), ["one"], "words that are not in the text stay as they are");
});

test("lines without word times are pointed out if others have them", () => {
  const untimed = { start: 5, end: 6, text: "four" };
  const note = (segments) => /data-untimed-lines>([^<]*)</.exec(renderTranscript({ segments }))?.[1] || "";
  assert.ok(note(SEGMENTS).startsWith("1 line has no word times."));
  assert.ok(note([...SEGMENTS, untimed]).startsWith("2 lines have no word times."));
  assert.equal(note([SEGMENTS[0], { start: 5, end: 6, text: " " }]), "", "an empty line has no caption");
  assert.equal(note([SEGMENTS[1], untimed]), "", "the recogniser gave none at all");
  assert.equal(note([SEGMENTS[0]]), "");
  i18n.setLanguage("zh");
  assert.ok(note(SEGMENTS).startsWith("有 1 行没有词级时间。"));
  i18n.setLanguage("en");
});

test("a transcript that could not be loaded is not called empty, and nothing is saved over it", async () => {
  const [snapshot, file] = [API.getTranscriptSnapshot, API.getJobFile];
  const files = new Map([["transcript.json", {}]]);
  const asked = [];
  API.getJobFile = async (_name, filename) => { asked.push(filename); return { segments: SEGMENTS }; };
  try {
    API.getTranscriptSnapshot = async () => { asked.push("transcript"); throw new Error("Failed to fetch"); };
    assert.equal(await loadTranscript("talk", new Map()), null, "a job without a transcript");
    assert.deepEqual(asked, []);
    const failed = await loadTranscript("talk", files);
    assert.deepEqual(asked, ["transcript"], "the file alone would not say which transcript it is");
    assert.equal(failed.transcript, null);
    assert.ok(failed.transcript_version, "a restored revision names it, and the server refuses it");
    for (const language of ["en", "zh"]) {
      i18n.setLanguage(language);
      const html = renderTranscript(failed.transcript, failed.error);
      assert.ok(html.includes("data-retry") && html.includes(i18n.t("common.retry")) && html.includes(i18n.t("error_hint.title")), html);
      assert.ok(!html.includes(i18n.t("job.no_transcript")) && !html.includes("save-transcript"), html);
      assert.ok(renderTranscript({ segments: [] }).includes(i18n.t("job.no_transcript")), "an empty one still is");
    }
    i18n.setLanguage("en");
    API.getTranscriptSnapshot = async () => { throw new DOMException("left", "AbortError"); };
    await assert.rejects(loadTranscript("talk", files, { signal: AbortSignal.abort() }), { name: "AbortError" });
    const answer = { transcript: { segments: SEGMENTS }, transcript_version: "v1" };
    API.getTranscriptSnapshot = async () => answer;
    assert.equal(await loadTranscript("talk", files), answer);
  } finally {
    Object.assign(API, { getTranscriptSnapshot: snapshot, getJobFile: file });
  }
  const { calls, click, unbind } = editor({ saved: "not loaded", held: null });
  await click({ closest: (selector) => (selector === "#section-transcript [data-retry]" ? {} : null) });
  assert.equal(calls.reloads, 1, "Retry loads the page's data again, once");
  unbind();
});

test("the new texts exist in both languages", () => {
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  for (const key of ["transcript_version_conflict", "transcript_version_reload", "transcript_version_discard_confirm", "transcript_version_reload_before_restore", "transcript_untimed_lines", "save_video_in_use"]) {
    const texts = ["en", "zh"].map((language) => { i18n.setLanguage(language); return i18n.t(`job.${key}`); });
    assert.ok(texts.every((text) => text && text !== `job.${key}`) && texts[0] !== texts[1], key);
  }
  i18n.setLanguage("en");
});
