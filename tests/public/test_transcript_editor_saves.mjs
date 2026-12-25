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
const { loadTranscript, transcriptSources } = await import("../../web/js/job-detail-data.js");
const { projectKeptTranscript } = await import("../../web/js/kept-transcript.js");
const { clearTranscriptDraft, createDraftSaver, discardEarlierEdit, linesNotIn, loadReviewDraft, loadTranscriptDrafts, saveReviewDraft, windowTranscriptDraft } = await import("../../web/js/review-drafts.js");
const { bindRevisionHistory } = await import("../../web/js/revision-history.js");
const { bindTranscriptEditor, renderTranscript, saveFailureMessage, showTranscriptSaveState } = await import("../../web/js/transcript-editor.js");

const SEGMENTS = [{ start: 0, end: 2, text: "one two", words: [{ start: 0, end: 1, word: "one" }, { start: 1, end: 2, word: "two" }] }, { start: 3, end: 4, text: "three" }];

function conflict(current) {
  return Object.assign(new Error("The saved transcript no longer matches"), {
    payload: { error: { code: "transcript_version_conflict" }, transcript_version: current },
  });
}

// The job page's root, with the Save button, the rows' data and two rows.
function editor(versions, others = {}, draft = undefined) {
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
    querySelector: (selector) => ({ "#save-transcript": button, "[data-transcript-data]": data, ...others })[selector] || null,
    querySelectorAll: (selector) => (selector === "[data-transcript-row] .transcript-input" ? inputs : []),
  };
  const calls = { reloads: 0, reloadOptions: [], requests: [] };
  const unbind = bindTranscriptEditor(root, "talk", async (options) => { calls.reloads += 1; calls.reloadOptions.push(options); }, () => {}, () => {}, () => {}, versions, draft);
  // Typing in a row: the editor hears an input event from inside .transcript-editor.
  const type = (index, text) => {
    inputs[index].value = text;
    listeners.input.forEach((fn) => fn({ target: { closest: (selector) => (selector === ".transcript-editor" ? {} : null) } }));
  };
  const click = (target) => Promise.all(listeners.click.map((fn) => fn({ target })));
  return { calls, data, inputs, type, unbind, click, save: () => click(button) };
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

test("an edit is sent with the version it was made in, and not at all without one", async () => {
  const original = globalThis.fetch;
  const bodies = [];
  globalThis.fetch = async (url, options) => {
    bodies.push([String(url), JSON.parse(options.body)]);
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  };
  try {
    await API.updateTranscript("a b", SEGMENTS, "v1");
    for (const unknown of [undefined, null, ""]) {
      await assert.rejects(API.updateTranscript("a b", SEGMENTS, unknown), (error) => error.payload.error.code === "transcript_version_required");
    }
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(bodies.length, 1, "the server would take the others without comparing");
  assert.ok(bodies[0][0].endsWith("/jobs/a%20b/transcript"));
  assert.deepEqual(Object.keys(bodies[0][1]), ["segments", "expected_version"]);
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
    saveReviewDraft("talk", "transcript", [{ start: 0, end: 2, text: "one too" }, { start: 3, end: 4, text: "three" }], undefined, versions);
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
    assert.equal(failed.transcript_version, null, "no version is made up");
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
  const { calls, click, unbind } = editor({ saved: null, held: null });
  await click({ closest: (selector) => (selector === "#section-transcript [data-retry]" ? {} : null) });
  assert.equal(calls.reloads, 1, "Retry loads the page's data again, once");
  unbind();
});

const DRAFT_KEY = "video-automation.review-draft.v1:talk:transcript";
const line = (start, end, text) => ({ start, end, text });
const OLD_EDIT = [line(0, 2, "one two"), line(3, 4, "three, corrected long ago")];
const NEWER = [line(0, 2, "one two, corrected in another window"), line(3, 4, "three")];

// The server as it is: it compares the version if a client names one, and takes the edit of a client that names none.
async function withJobServer(state, run) {
  const original = globalThis.fetch;
  const posted = [];
  globalThis.fetch = async (url, options = {}) => {
    const reply = (status, body) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    if (String(url).endsWith("/revisions/r1")) return reply(200, { kind: "transcript", payload: { segments: [line(0, 2, "restored")] } });
    if (!options.method || options.method === "GET") return state.snapshot ? state.snapshot(reply) : reply(200, { transcript: state.transcript, transcript_version: state.version });
    const body = JSON.parse(options.body);
    posted.push(body);
    if (body.expected_version !== undefined && body.expected_version !== state.version) return reply(409, conflict(state.version).payload);
    Object.assign(state, { transcript: { segments: body.segments }, version: `${state.version}+` });
    return reply(200, { transcript_version: state.version });
  };
  try {
    return await run(posted);
  } finally {
    globalThis.fetch = original;
    storage.delete(DRAFT_KEY);
  }
}

// Opens the page's transcript section as job-detail.js does.
async function openSection() {
  const snapshot = await loadTranscript("talk", new Map([["transcript.json", {}]]));
  const source = transcriptSources("talk", snapshot);
  return { ...source, html: renderTranscript(source.transcript, source.error, source.earlier) };
}

const rowsOf = (html) => JSON.parse(html.match(/data-transcript-data>(.*?)<\/script>/s)?.[1] ?? "null");
const oldEditOf = (html) => html.match(/data-earlier-edit-text>(.*?)<\/textarea>/s)?.[1];

// Answers the next question the page asks.
async function answering(accept, run) {
  const { createElement } = document;
  document.createElement = () => {
    const modal = { addEventListener: (_type, listener) => { modal.click = listener; }, querySelector: () => null, remove() {}, setAttribute() {}, isConnected: false };
    return modal;
  };
  Object.assign(document, {
    addEventListener() {}, removeEventListener() {},
    body: { appendChild: (modal) => modal.click({ target: { closest: (selector) => (selector === (accept ? "[data-confirm-accept]" : "[data-confirm-cancel]") ? {} : null) } }) },
  });
  try {
    return await run();
  } finally {
    document.createElement = createElement;
  }
}

for (const [how, snapshot] of [
  ["does not come", (reply) => reply(404, { error: "Failed to fetch" })],
  ["does not say its version", (reply) => reply(200, { transcript: { segments: NEWER } })],
]) {
  test(`an edit that names no transcript stays readable, and nothing is sent, when the saved transcript ${how}`, async () => {
    for (const language of ["en", "zh"]) {
      i18n.setLanguage(language);
      const state = { transcript: { segments: NEWER }, version: "v2", snapshot };
      await withJobServer(state, async (posted) => {
        saveReviewDraft("talk", "transcript", OLD_EDIT);  // as the app stored it before drafts named their transcript
        const stored = storage.get(DRAFT_KEY);
        const { html, versions } = await openSection();
        assert.ok(html.includes("data-retry") && html.includes(i18n.t("job.earlier_edit_help")), html);
        assert.equal(oldEditOf(html), "0:00  one two\n0:03  three, corrected long ago");
        assert.ok(!html.includes("save-transcript") && rowsOf(html) === null, "there is nothing to save");
        assert.deepEqual(versions, { saved: null, held: null });
        const { save, unbind } = editor(versions);  // even if there were a button
        await save();
        assert.ok(page.box.innerHTML.includes(i18n.t("job.transcript_version_unknown")), page.box.innerHTML);
        unbind();
        assert.deepEqual([posted, state.version, storage.get(DRAFT_KEY)], [[], "v2", stored]);
        // Retry
        delete state.snapshot;
        const again = await openSection();
        assert.deepEqual([rowsOf(again.html), again.versions.saved], [NEWER, "v2"]);
        assert.equal(oldEditOf(again.html), "0:00  one two\n0:03  three, corrected long ago");
      });
    }
    i18n.setLanguage("en");
  });
}

test("an edit that names no transcript never reaches the editor, a save or a version, and stays until it is discarded", async () => {
  const state = { transcript: { segments: NEWER }, version: "v2" };
  await withJobServer(state, async (posted) => {
    saveReviewDraft("talk", "transcript", OLD_EDIT);
    const opened = await openSection();
    assert.deepEqual([rowsOf(opened.html), opened.versions, opened.draft], [NEWER, { saved: "v2", held: null }, null]);
    // The user takes over one line and saves. While it is typed, the draft is stored in the same place.
    let shown = true;
    const { inputs, type, save, click, unbind } = editor(opened.versions, {
      "[data-earlier-edit-text]": { value: oldEditOf(opened.html) }, "[data-earlier-edit]": { remove: () => { shown = false; } },
    });
    NEWER.forEach((row, index) => { inputs[index].value = row.text; });
    type(1, "three, corrected again");
    saveReviewDraft("talk", "transcript", inputs.map((input) => line(Number(input.dataset.start), Number(input.dataset.end), input.value)), undefined, opened.versions);
    const reopened = await openSection();
    assert.deepEqual(rowsOf(reopened.html).map((row) => row.text), [NEWER[0].text, "three, corrected again"], "after a refresh");
    assert.deepEqual([reopened.versions.saved, reopened.earlier.data], ["v2", OLD_EDIT]);
    await save();
    assert.deepEqual(posted.map((body) => [body.expected_version, body.segments.map((row) => row.text)]), [["v2", [NEWER[0].text, "three, corrected again"]]]);
    const kept = loadTranscriptDrafts("talk");
    assert.deepEqual([kept.draft, kept.earlier.data, "transcript_versions" in kept.earlier], [null, OLD_EDIT, false]);
    // Copy and Discard
    const copied = [];
    Object.assign(navigator, { clipboard: { writeText: async (text) => { copied.push(text); } } });
    window.isSecureContext = true;
    const on = (name) => ({ closest: (selector) => (selector === name ? {} : null) });
    await click(on("[data-copy-earlier-edit]"));
    assert.deepEqual(copied, ["0:00  one two\n0:03  three, corrected long ago"]);
    await answering(false, () => click(on("[data-discard-earlier-edit]")));
    assert.deepEqual([shown, loadTranscriptDrafts("talk").earlier.data], [true, OLD_EDIT], "canceled");
    await answering(true, () => click(on("[data-discard-earlier-edit]")));
    assert.deepEqual([shown, storage.has(DRAFT_KEY)], [false, false]);
    unbind();
  });
});

test("an unsaved edit keeps the version it was made in, also when another window has saved since or the transcript does not load", async () => {
  const versions = { saved: "v1", held: "v1-held" };
  for (const snapshot of [undefined, (reply) => reply(404, { error: "Failed to fetch" })]) {
    const state = { transcript: { segments: NEWER }, version: "v2", snapshot };
    await withJobServer(state, async (posted) => {
      saveReviewDraft("talk", "transcript", OLD_EDIT, undefined, versions);
      const opened = await openSection();
      assert.deepEqual([rowsOf(opened.html), opened.versions, opened.earlier], [OLD_EDIT, versions, null]);
      const { save, unbind } = editor({ ...opened.versions, held: null });
      await save();
      assert.deepEqual([posted.map((body) => body.expected_version), state.version], [["v1"], "v2"], "the server refuses it");
      assert.ok(page.box.innerHTML.includes("reload-latest-transcript"));
      assert.deepEqual(loadTranscriptDrafts("talk").draft.transcript_versions, versions);
      unbind();
    });
  }
});

test("the text beside the editor is what the editor does not have", () => {
  const saved = [line(0, 1.234, "a"), line(2, 3, "b"), line(4, 5, "c")];
  assert.deepEqual(linesNotIn(saved, [line(0, 1.2342, " a "), line(2, 3, "B"), line(4, 5, "c")]), [line(2, 3, "B")]);
  assert.deepEqual(linesNotIn(saved, [line(4, 5, "c"), line(0, 1.234, "a")]), [], "wherever it stands");
  const same = renderTranscript({ segments: saved }, null, { data: saved });
  assert.ok(same.includes(i18n.t("job.earlier_edit_nothing_new")) && same.includes("data-discard-earlier-edit") && !same.includes("data-copy-earlier-edit"));
  const escaped = renderTranscript({ segments: saved }, null, { data: [line(0, 1, "</textarea><b>x")] });
  assert.ok(escaped.includes("&lt;/textarea&gt;&lt;b&gt;x") && !escaped.includes("<b>"));
  assert.ok(renderTranscript(null, null, { data: saved }).includes(i18n.t("job.earlier_edit_all_lines")), "the job lost its transcript");
  assert.ok(!renderTranscript({ segments: saved }).includes("earlier-edit"));
});

test("dropping one of two stored edits leaves the other", () => {
  storage.delete(DRAFT_KEY);
  saveReviewDraft("talk", "transcript", OLD_EDIT);
  const first = storage.get(DRAFT_KEY);
  for (const text of ["x", "xy"]) saveReviewDraft("talk", "transcript", [line(0, 1, text)], undefined, { saved: "v1", held: null });
  assert.deepEqual(loadTranscriptDrafts("talk").earlier, JSON.parse(first), "written again and again, it is kept once");
  assert.ok(!("earlier" in loadTranscriptDrafts("talk").earlier));
  clearTranscriptDraft("talk");
  assert.equal(storage.get(DRAFT_KEY), first);
  saveReviewDraft("talk", "transcript", [line(0, 1, "x")], undefined, { saved: "v1", held: "v2" });
  discardEarlierEdit("talk");
  const { draft, earlier } = loadTranscriptDrafts("talk");
  assert.deepEqual([draft.data, draft.transcript_versions, earlier], [[line(0, 1, "x")], { saved: "v1", held: "v2" }, null]);
  clearTranscriptDraft("talk");
  assert.equal(storage.has(DRAFT_KEY), false);
  // A save the server held for the version before this one, and has applied now.
  saveReviewDraft("talk", "transcript", OLD_EDIT);
  const applied = transcriptSources("talk", { transcript: { segments: OLD_EDIT }, transcript_version: "v3" }, { state: "applied" });
  assert.deepEqual([applied.earlier, applied.versions.saved, storage.has(DRAFT_KEY)], [null, "v3", false]);
});

test("a revision is restored only over the transcript the page knows, or where there is none", async () => {
  const restore = async (version) => {
    let click;
    const root = { addEventListener: (_type, listener) => { click = listener; }, removeEventListener() {} };
    const button = { dataset: { restoreRevision: "r1" }, classList: { add() {}, remove() {} }, setAttribute() {}, removeAttribute() {} };
    page.toasts.length = 0;
    bindRevisionHistory(root, "talk", async () => {}, () => null, () => {}, () => version);
    await answering(true, () => click({ target: { closest: () => button } }));
  };
  const state = { transcript: { segments: NEWER }, version: "v2" };
  await withJobServer(state, async (posted) => {
    saveReviewDraft("talk", "transcript", OLD_EDIT);
    await restore(null);
    assert.deepEqual([posted, state.version], [[], "v2"], "the page could not load the transcript the server has");
    await restore("v1");
    assert.deepEqual([posted.pop().expected_version, state.version], ["v1", "v2"], "another window saved one: refused");
    await restore("v2");
    assert.deepEqual([posted.pop().expected_version, state.transcript.segments[0].text], ["v2", "restored"]);
    Object.assign(state, { transcript: null, version: "none" });
    await restore(null);
    assert.deepEqual([posted.pop().expected_version, state.transcript.segments[0].text], ["none", "restored"], "the job had lost its transcript");
    assert.deepEqual(loadTranscriptDrafts("talk").earlier.data, OLD_EDIT);
  });
});

// ----- two windows of one browser: both editors are open, and their unsaved edits share one place -----

const [SAVED, HELD] = [{ transcript_version: "v2" }, { pending: true, held_version: "v2" }];
const [LOAD_SAVED, OTHER_REVISION] = [{ id: "reload-latest-transcript", closest: () => null }, { dataset: { restoreRevision: "r1" }, classList: { add() {}, remove() {} }, setAttribute() {}, removeAttribute() {} }];
const unsaved = () => {
  const { draft } = loadTranscriptDrafts("talk");
  return draft && [draft.data[0].text, draft.transcript_versions.saved, draft.transcript_versions.held];
};
const typed = (window, text, t) => { window.type(0, text); t.mock.timers.tick(250); };

async function restoreRevision(settle) {
  const { getRevision } = API;
  API.getRevision = async () => ({ kind: "transcript", payload: { segments: SEGMENTS } });
  let click;
  bindRevisionHistory({ addEventListener: (_type, listener) => { click = listener; }, removeEventListener() {} }, "talk", async () => {}, () => null, () => {}, () => "v1", settle);
  try { await answering(true, () => click({ target: { closest: () => OTHER_REVISION } })); } finally { API.getRevision = getRevision; }
}

// What A does, B having typed "B" at some time; and the answers of the server. Each time B's edit has to be what is stored then.
const ORDERS = {
  "B typed last": [[SAVED], async (a, b, t) => { typed(a, "A", t); typed(b, "B", t); await a.save(); }],
  "A typed last": [[SAVED], async (a, b, t) => { typed(b, "B", t); typed(a, "A", t); await a.save(); }],
  "A saves before its draft is stored": [[SAVED], async (a, b, t) => { typed(b, "B", t); a.type(0, "A"); await a.save(); t.mock.timers.tick(250); }],
  "B types while the save is on its way": [["slow"], async (a, b, t, give) => { typed(a, "A", t); const saving = a.save(); typed(b, "B", t); give(SAVED); await saving; }],
  "A types on during the save, and then B": [["slow"], async (a, b, t, give) => { typed(a, "A", t); const saving = a.save(); typed(a, "A2", t); typed(b, "B", t); give(SAVED); await saving; }],
  "B's draft is stored before A's timer ends": [["slow"], async (a, b, t, give) => {
    b.type(0, "B"); t.mock.timers.tick(100); a.type(0, "A"); const saving = a.save(); t.mock.timers.tick(250); give(SAVED); await saving;
  }],
  "A left the page during the save": [["slow"], async (a, b, t, give) => { typed(b, "B", t); typed(a, "A", t); const saving = a.save(); a.unbind(); give(SAVED); await saving; }],
  "the save is held": [[HELD], async (a, b, t) => { typed(a, "A", t); typed(b, "B", t); await a.save(); }],
  "A loads the saved transcript after a conflict": [[conflict("v2")], async (a, b, t) => { typed(a, "A", t); await a.save(); typed(b, "B", t); await answering(true, () => a.click(LOAD_SAVED)); }],
  "A restores a revision": [[SAVED], async (a, b, t) => { typed(b, "B", t); typed(a, "A", t); await restoreRevision(() => a.draft.settle()); }],
};

for (const [order, [answers, act]] of Object.entries(ORDERS)) {
  test(`what one window does with its edit leaves the unsaved edit of the other: ${order}`, async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const slow = later();
    await withServer([...answers.map((answer) => (answer === "slow" ? slow.answer : answer)), conflict("v2")], async (requests) => {
      saveReviewDraft("talk", "transcript", OLD_EDIT);
      const windows = ["A", "B"].map(() => { const draft = windowTranscriptDraft("talk"); return Object.assign(editor({ saved: "v1", held: null }, {}, draft), { draft }); });
      const [a, b] = windows;
      await act(a, b, t, slow.give);
      t.mock.timers.tick(1000);
      assert.deepEqual(unsaved(), ["B", "v1", null], "with the transcript it was made in");
      assert.deepEqual(loadTranscriptDrafts("talk").earlier.data, OLD_EDIT);
      // B's window is opened anew, and its save is refused.
      b.unbind();
      const opened = transcriptSources("talk", { transcript: { segments: NEWER }, transcript_version: "v2" });
      assert.deepEqual([opened.transcript.segments[0].text, opened.versions], ["B", { saved: "v1", held: null }]);
      const again = editor(opened.versions);
      again.inputs[0].value = "B";
      await again.save();
      assert.deepEqual([requests.at(-1)[1][0].text, requests.at(-1)[2]], ["B", "v1"]);
      assert.ok(page.box.innerHTML.includes("reload-latest-transcript"));
      assert.deepEqual(unsaved(), ["B", "v1", null]);
      windows.forEach((window) => window.unbind());
    });
  });
}

test("an edit that was refused may have replaced the one that is saved now, which is not put back then", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  await withServer([SAVED, conflict("v2")], async () => {
    const [a, b] = [editor({ saved: "v1", held: null }), editor({ saved: "v1", held: null })];
    typed(b, "B", t);
    typed(a, "A", t);
    await b.save();
    assert.deepEqual(unsaved(), ["A", "v1", null], "B is saved, and A's edit is not B's to remove");
    await a.save();
    assert.deepEqual(unsaved(), ["A", "v1", null]);
    await answering(true, () => a.click(LOAD_SAVED));
    assert.equal(unsaved(), null);
    [a, b].forEach((window) => window.unbind());
  });
});

test("the same edit made in both windows is saved with the first one", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const order of ["ab", "ba"]) {
    await withServer([SAVED], async () => {
      const windows = { a: editor({ saved: "v1", held: null }), b: editor({ saved: "v1", held: null }) };
      for (const name of order) typed(windows[name], "the same", t);
      await windows.a.save();
      assert.equal(unsaved(), null, "nothing is unsaved");
      Object.values(windows).forEach((window) => window.unbind());
    });
  }
});

test("a save says that later edits are kept as a draft only if they are", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const other of [false, true]) {
    const slow = later();
    await withServer([slow.answer], async () => {
      const [a, b] = [editor({ saved: "v1", held: null }), editor({ saved: "v1", held: null })];
      const saving = a.save();
      typed(a, "A2", t);
      if (other) typed(b, "B", t);
      slow.give(SAVED);
      await saving;
      assert.deepEqual(unsaved(), other ? ["B", "v1", null] : ["A2", "v2", null]);
      assert.equal(page.box.innerHTML.includes(i18n.t("job.transcript_unsaved_draft")), !other, page.box.innerHTML);
      assert.deepEqual([a.inputs[0].value, a.calls.reloadOptions], ["A2", [{ keepTranscriptEdits: true }]], "they stay in their rows");
      [a, b].forEach((window) => window.unbind());
    });
  }
});

test("a save that is held after the page went on to another job keeps the text of its own", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const slow = later();
  await withServer([slow.answer], async () => {
    const { data, inputs, save, type, unbind } = editor({ saved: "v1", held: null });
    typed({ type }, "one too", t);
    const saving = save();
    unbind();
    data.textContent = JSON.stringify([line(0, 9, "of another job")]);  // the pages of all jobs are shown in the same place
    inputs.splice(0, 2, { dataset: { index: "0", start: "0", end: "9" }, value: "of another job" });
    slow.give(HELD);
    await saving;
    assert.deepEqual(loadTranscriptDrafts("talk").draft.data.map((row) => row.text), ["one too", "three"]);
    assert.deepEqual(unsaved(), ["one too", "v1", "v2"]);
  });
});

test("an open page goes on with its own edit or the saved transcript, and only its own is settled when a held save was applied", () => {
  const [first, second] = [windowTranscriptDraft("talk"), windowTranscriptDraft("talk")];
  const snapshot = { transcript: { segments: [line(0, 1, "A")] }, transcript_version: "v2" };
  const shown = (own, state = null) => { const source = transcriptSources("talk", snapshot, state, own); return [source.transcript.segments[0].text, source.versions.saved]; };
  storage.delete(DRAFT_KEY);
  second.typed();
  second.store([line(0, 1, "B")], { saved: "v1", held: null });
  assert.deepEqual([shown(first), shown(second)], [["A", "v2"], ["B", "v1"]]);
  first.typed();
  first.store([line(0, 1, "A")], { saved: "v1", held: "v2" });
  assert.deepEqual([shown(second, { state: "applied" }), unsaved()], [["A", "v2"], ["A", "v1", "v2"]], "it is for the first to say that its edit is saved");
  assert.deepEqual([shown(first, { state: "applied" }), unsaved()], [["A", "v2"], ["B", "v1", null]]);
  const reopened = windowTranscriptDraft("talk");
  reopened.open();
  assert.deepEqual(shown(reopened), ["B", "v1"], "a window that is opened recovers what is there");
  reopened.settle();
  assert.equal(storage.has(DRAFT_KEY), false);
});

test("an edit that is put back does not bring back an earlier one that was discarded", () => {
  const [first, second] = [windowTranscriptDraft("talk"), windowTranscriptDraft("talk")];
  saveReviewDraft("talk", "transcript", OLD_EDIT);
  second.typed();
  second.store([line(0, 1, "B")], { saved: "v1", held: null });
  first.typed();
  first.store([line(0, 1, "A")], { saved: "v1", held: null });
  discardEarlierEdit("talk");
  assert.deepEqual(unsaved(), ["A", "v1", null]);
  first.settle();
  assert.deepEqual([unsaved(), loadTranscriptDrafts("talk").earlier], [["B", "v1", null], null]);
  storage.delete(DRAFT_KEY);
});

test("a draft that goes with another window's in the same moment is stored again, and one that was settled is not", async (t) => {
  const { addEventListener } = window;
  const heard = [];
  window.addEventListener = (type, listener, options) => { if (type === "storage") heard.push([listener, options.signal]); };
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: Date.parse("2026-12-24T10:00:00Z") });
  try {
    await withServer([SAVED], async () => {
      const { save, type, unbind } = editor({ saved: "v1", held: null });
      const [[hear, signal]] = heard;
      typed({ type }, "one too", t);
      storage.delete(DRAFT_KEY);
      hear();
      assert.deepEqual(unsaved(), ["one too", "v1", null]);
      storage.set("another", "key");
      hear();
      t.mock.timers.tick(1500);
      storage.delete(DRAFT_KEY);
      hear();
      assert.equal(unsaved(), null, "later than that somebody settled it, in a window that was opened with it");
      typed({ type }, "one too many", t);
      await save();
      hear();
      assert.equal(unsaved(), null);
      unbind();
      assert.ok(signal.aborted);
    });
  } finally {
    window.addEventListener = addEventListener;
    storage.delete("another");
  }
});

test("the new texts exist in both languages", () => {
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  for (const key of ["transcript_version_conflict", "transcript_version_reload", "transcript_version_discard_confirm", "transcript_version_reload_before_restore", "transcript_untimed_lines", "save_video_in_use",
    "transcript_version_unknown", "earlier_edit", "earlier_edit_help", "earlier_edit_lines", "earlier_edit_all_lines", "earlier_edit_nothing_new", "earlier_edit_discard", "earlier_edit_discard_confirm"]) {
    const texts = ["en", "zh"].map((language) => { i18n.setLanguage(language); return i18n.t(`job.${key}`); });
    assert.ok(texts.every((text) => text && text !== `job.${key}`) && texts[0] !== texts[1], key);
  }
  i18n.setLanguage("en");
});
