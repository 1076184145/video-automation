// How one vertical video is framed is chosen on New Job (Full Auto) and where an edit is brought back (web/js/framing.js). What the page
// sends is read from the request itself. A server that does not know the choice is never asked for it.
// Run by tests/public/test_vertical_choices_ui.py, or directly: node --test tests/public/test_vertical_choices.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)) };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; }, setTimeout() {} };
globalThis.location = { hash: "" };

const fields = new Map();
const element = () => {
  const listeners = {};
  return {
    dataset: {}, style: {}, innerHTML: "", isConnected: false, classList: { add() {}, remove() {}, toggle() {} }, listeners,
    addEventListener(type, listener) { listeners[type] = listener; }, removeEventListener() {},
    querySelector: () => null, querySelectorAll: () => [], setAttribute() {}, removeAttribute() {}, appendChild() {}, append() {}, remove() {}, focus() {},
  };
};
globalThis.document = {
  documentElement: {}, addEventListener() {}, removeEventListener() {}, createElement: element,
  getElementById: (id) => fields.get(id) || null, querySelectorAll: () => [], querySelector: () => null,
  // The question before a video is made again is answered with yes.
  body: { appendChild(dialog) { dialog.listeners.click?.({ target: { closest: (selector) => selector === "[data-confirm-accept]" } }); }, append() {} },
};

const flow = await import("../../web/js/flow.js");
const stage = await import("../../web/js/stage-path.js");
const { supportsJobFraming } = await import("../../web/js/framing.js");
const { collectJobOptions } = await import("../../web/js/new-job.js");
const { renderNewJobForm } = await import("../../web/js/new-job-view.js");
const { setLanguage, t } = await import("../../web/js/i18n.js");

const ROUGH = { job_dir: "D:/jobs/rough", source_path: "D:/in.mp4", status: "done", files: [], flow_id: "flow-a", flow_stage: 1 };
const FINISH = { job_dir: "D:/jobs/finish", source_path: "D:/edit.mp4", status: "done", files: [], flow_id: "flow-a", flow_stage: 3, parent_job: "rough" };
const MADE = { vertical: true, burn_subtitles: true, vertical_mode: null, framing: "blur" };

/** The page of a job at a step: its markup, and what it sends when a control is used. */
function page(job, step, health = {}) {
  const ui = stage.createStageUiState();
  const context = { job, step, files: new Map([[flow.ASSET_PACK_MARKER, {}]]), ui, health };
  const root = element();
  stage.bindStagePath(root, { getContext: () => context, reload: async () => ({}), rerender() {}, openWorkspace() {} });
  const sent = [];
  globalThis.fetch = async (url, options = {}) => {
    if (options.method === "POST") sent.push({ url, ...JSON.parse(options.body) });
    return { ok: true, status: 202, json: async () => ({ job_dir: "D:/jobs/next" }) };
  };
  const only = (name, value) => ({ matches: (selector) => selector === `[data-${name}]`, closest: (selector) => (selector === `[data-${name}]` ? { ...element(), dataset: value } : null) });
  return {
    ui,
    html: () => stage.renderStageBody(context),
    change: (name, state) => root.listeners.change({ target: { ...only(name), ...state } }),
    press: async (name, value = {}) => {
      await root.listeners.click({ target: only(name, value) });
      return sent.at(-1);
    },
  };
}

const selected = (html, control) => /<option value="([^"]*)" ?selected/.exec(html.slice(html.indexOf(control)).split("</select>")[0])?.[1];

test("the framing of a brought-back edit is sent only when one was chosen", async () => {
  const bring = page({ ...ROUGH, render_choices: { vertical: false } }, 2);
  bring.ui.bring.path = "D:/edit.mp4";
  assert.equal(selected(bring.html(), "data-stage-framing"), "", "the default is preselected");
  const plain = await bring.press("stage-start-finish");
  assert.equal(plain.url, "/process");
  assert.equal("vertical_mode" in plain, false, "the server's default decides");

  for (const mode of ["crop", "blur", "pad"]) {
    bring.ui.bring.path = "D:/edit.mp4";
    bring.change("stage-framing", { value: mode });
    assert.equal(selected(bring.html(), "data-stage-framing"), mode, "it stays chosen when the card is drawn again");
    const sent = await bring.press("stage-start-finish");
    assert.deepEqual([sent.vertical_mode, sent.flow_id, sent.flow_stage, sent.parent_job], [mode, "flow-a", 3, "rough"]);
  }
  bring.ui.bring.path = "D:/edit.mp4";
  assert.equal("vertical_mode" in await bring.press("stage-start-finish"), false, "a choice is for one video");
});

test("a server that does not know the choice is not offered it", async () => {
  assert.doesNotMatch(page(ROUGH, 2).html(), /data-stage-framing/);
  const answers = [[{ features: { job_vertical_mode: true } }, true], [{ features: {} }, false], [{ version: 1 }, false], [null, false], [{ features: { job_vertical_mode: "yes" } }, false]];
  for (const [answer, expected] of answers) {
    globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => answer });
    assert.equal(await supportsJobFraming(), expected);
  }
  globalThis.fetch = async () => ({ ok: false, status: 404, statusText: "Not Found", json: async () => ({}) });
  assert.equal(await supportsJobFraming(), false);
  globalThis.fetch = async () => { throw new TypeError("offline"); };
  assert.equal(await supportsJobFraming(), false);
});

test("Full Auto sends the framing only of a vertical video", () => {
  const html = renderNewJobForm({}, {}, "", { path: "auto" });
  assert.match(html, /<div class="field" id="framing-field" hidden>/, "hidden until the video is vertical and the server knows the choice");
  assert.deepEqual([...html.split('id="vertical-mode"')[1].split("</select>")[0].matchAll(/value="([^"]*)"/g)].map((match) => match[1]), ["", "crop", "blur", "pad"]);
  const send = (hidden, value) => {
    for (const [id, state] of Object.entries({ "workflow-profile": { value: "douyin" }, "whisper-language": { value: "auto" }, "framing-field": { hidden }, "vertical-mode": { value } })) fields.set(id, state);
    return collectJobOptions({ elements: { vertical: { checked: !hidden } } });
  };
  assert.equal(send(false, "pad").vertical_mode, "pad");
  assert.equal("vertical_mode" in send(false, ""), false);
  assert.equal("vertical_mode" in send(true, "pad"), false);
  fields.clear();
});

test("the page tells how this video is framed, not what the default is now", () => {
  const settings = { settings: { crop: { vertical_mode: "blur" } } };
  for (const language of ["en", "zh"]) {
    setLanguage(language);
    const cropped = page({ ...FINISH, render_choices: { ...MADE, framing: "crop" } }, 3, settings).html();
    assert.ok(cropped.includes(t("stage.framing_mode_crop")) && cropped.includes(t("stage.framing_job_note")));
    assert.ok(!cropped.includes(t("stage.framing_mode_blur")) && !cropped.includes("VERTICAL_MODE"));
    const older = page(FINISH, 3, settings).html();
    assert.ok(older.includes(t("stage.framing_mode_blur")) && older.includes(t("stage.framing_note")), "an older server tells only its default");
    assert.ok(stage.renderSingleStepNote({ render_choices: { ...MADE, framing: "pad" } }).includes(t("stage.framing_mode_pad")));
    for (const job of [undefined, {}, { render_choices: { ...MADE, framing: null } }]) assert.ok(!stage.renderSingleStepNote(job).includes("{mode}") && !stage.renderSingleStepNote(job).includes(t("stage.framing_mode_crop")));
  }
  setLanguage("en");
});

test("making the vertical video again keeps its framing", async () => {
  const again = await page({ ...FINISH, render_choices: { ...MADE, vertical_mode: "pad", framing: "pad" } }, 3).press("stage-restart");
  assert.deepEqual([again.force, again.vertical_mode, again.parent_job], [true, "pad", "rough"]);
  for (const choices of [{ render_choices: MADE }, {}]) {
    assert.equal("vertical_mode" in await page({ ...FINISH, ...choices }, 3).press("stage-restart"), false, "none was chosen");
  }
  const rerun = await page({ ...FINISH, render_choices: { ...MADE, vertical_mode: "pad" } }, 3).press("stage-rerender");
  assert.equal("vertical_mode" in rerun, false, "the server keeps it with the job");
});
