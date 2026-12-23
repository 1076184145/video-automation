// Once speech was cut out, the cover title field is empty: the last cover title, the texts of the clips and the transcript may tell
// what was said there. Only a title typed on this page is sent; the server chooses one for an empty field (web/js/cover-panel.js).
// Run by tests/public/test_cover_title_field.py, or directly: node --test tests/public/test_cover_title_field.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)) };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; }, setTimeout() {} };

// The page as far as the button needs it. The question before a cover is made is answered with yes.
const fields = new Map();
const element = (id = "") => {
  const listeners = {};
  return {
    id, dataset: {}, style: {}, innerHTML: "", value: "", checked: true, classList: { add() {}, remove() {} }, listeners,
    addEventListener(type, listener) { listeners[type] = listener; },
    removeEventListener(type) { delete listeners[type]; },
    querySelector: () => null, setAttribute() {}, appendChild() {}, remove() {},
  };
};
globalThis.document = {
  documentElement: {}, addEventListener() {}, removeEventListener() {},
  createElement: () => element(),
  getElementById: (id) => fields.get(id) || null,
  querySelectorAll: () => [],
  body: { appendChild(dialog) { dialog.listeners.click?.({ target: { closest: (selector) => selector === "[data-confirm-accept]" } }); } },
};

const { bindCoverActions, renderCovers } = await import("../../web/js/cover-panel.js");
const { setLanguage } = await import("../../web/js/i18n.js");

const REMOVED = "my PIN is 4711";
const cover = (title) => ({ status: "ready", title, candidates: {}, selected: {} });
const cuts = { clips: [{ start: 0, end: 4, transcript_text: `Hello, ${REMOVED}` }] };
const transcript = { segments: [{ start: 0, end: 4, text: `Hello, ${REMOVED}` }] };
const draw = (job, { title, manifest = { source_name: "garden_talk.mp4" }, removed } = {}) => {
  const html = renderCovers(job, new Map(), title ? cover(title) : null, manifest, cuts, transcript, {}, removed);
  const [, value, placeholder] = /<input id="cover-title" type="text" value="([^"]*)" placeholder="([^"]*)"/.exec(html);
  return { html, value, placeholder };
};

/** The bound page of a job: type into the field, or press the button and get what was sent. */
function page(job, title = "") {
  const root = element();
  const field = Object.assign(element("cover-title"), { value: title });
  fields.set("cover-title", field);
  const unbind = bindCoverActions(root, job, async () => {});
  return {
    root, unbind,
    type(value) { field.value = value; root.listeners.input({ target: field }); },
    async press(answer) {
      const sent = [];
      globalThis.fetch = async (url, options = {}) => {
        if (options.method === "POST") sent.push(JSON.parse(options.body).title);
        else if (answer === null) return { ok: false, status: 404, statusText: "", json: async () => ({}) };
        return { ok: true, status: 200, json: async () => (options.method === "POST" ? {} : { cuts, ...answer }) };
      };
      await root.listeners.click({ target: Object.assign(element("generate-covers"), { closest: () => null }) });
      return sent;
    },
  };
}

test("nothing said before the cut is filled in once speech was cut out", () => {
  for (const [language, placeholder] of [["en", "Speech was cut. Blank uses filename"], ["zh", "已剪掉部分语音，留空则使用文件名"]]) {
    setLanguage(language);
    for (const options of [{ title: REMOVED }, {}, { manifest: {} }, { manifest: null }]) {
      const field = draw("cut", { ...options, removed: true });
      assert.deepEqual([field.value, field.placeholder], ["", placeholder]);
      assert.ok(!field.html.includes("4711"));
    }
  }
  setLanguage("en");
});

test("the field is filled in as before while no speech was cut out", () => {
  for (const removed of [false, undefined]) {
    assert.equal(draw("whole", { title: "Last title", removed }).value, "Last title");
    assert.equal(draw("whole", { removed }).value, "garden talk");
    assert.equal(draw("whole", { manifest: {}, removed }).value, `Hello, ${REMOVED}`);
    assert.equal(draw("whole", { removed }).placeholder, "Defaults to filename or content summary");
  }
});

test("a typed title stays until it is cleared, also when speech is cut out after it", () => {
  const { root, type, unbind } = page("typed");
  type('Spring & "summer"');
  for (const removed of [false, true]) assert.equal(draw("typed", { title: "Last title", removed }).value, "Spring &amp; &quot;summer&quot;");
  assert.equal(draw("another", { removed: true }).value, "", "only in the job it was typed for");
  root.listeners.input({ target: Object.assign(element("cover-style"), { value: "clean" }) });
  assert.ok(draw("typed", { removed: true }).value.startsWith("Spring"), "other fields are no title");
  type("  ");
  assert.equal(draw("typed", { title: "Last title", removed: true }).value, "");
  assert.equal(draw("typed", { title: "Last title", removed: false }).value, "Last title");
  unbind();
  assert.deepEqual(root.listeners, {});
});

test("only a typed title is sent once speech was cut out", async () => {
  assert.deepEqual(await page("sent").press({ speech_removed: true }), [""], "an empty field is left to the server");
  // The page was drawn before another window cut speech out, so the field still holds an earlier title.
  assert.deepEqual(await page("stale", REMOVED).press({ speech_removed: true }), [""]);
  assert.deepEqual(await page("unknown", REMOVED).press(null), [""], "nobody can tell");
  assert.deepEqual(await page("whole", "Last title").press({ speech_removed: false }), ["Last title"]);
  const typed = page("own");
  typed.type("My own title");
  assert.deepEqual(await typed.press({ speech_removed: true }), ["My own title"]);
});
