// Why a one-step job failed, or why its last task failed, is shown above the job page's tabs, so it is in sight whichever
// tab is open; it was only at the bottom of the Advanced tab. A 3-stage job shows it in its Stage Path card, and the
// page keeps it with the details in Advanced, as before.
// Run by tests/public/test_job_failure_placement_ui.py, or directly: node --test tests/public/test_job_failure_placement.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true }, matchMedia: () => ({ matches: true }) };

// A page with a box for every id the view writes to, except the video preview (it needs a real element).
let elements = {};
const element = () => ({
  innerHTML: "", textContent: "", dataset: {}, style: {}, hidden: false,
  classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
  querySelector() { return null; }, querySelectorAll() { return []; }, getAttribute() { return null; }, setAttribute() {},
  animate() { return { finished: Promise.resolve(), cancel() {} }; }, addEventListener() {},
});
globalThis.document = {
  documentElement: {},
  getElementById(id) { return id === "section-preview" ? null : (elements[id] ??= element()); },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
globalThis.matchMedia = () => ({ matches: true });

const i18n = await import("../../web/js/i18n.js");
const { renderJobDetailShell, updateJobDetailView } = await import("../../web/js/job-detail-view.js");

const job = (extra = {}) => ({
  job_dir: "D:/jobs/talk", source_path: "D:/videos/talk.mp4", status: "done", created_at: "2026-12-20T10:00:00",
  updated_at: "2026-12-20T10:00:00", files: [], ...extra,
});
const failedJob = job({ status: "failed", current_stage: "render_final", error: "No space left on device", error_advice: {
  code: "disk_space", title: "server title", summary: "server summary", next_steps: ["server step"], raw_error: "No space left on device",
  actions: [{ type: "open_cleanup", label: "server label", target: "#/" }],
} });
const failedTask = job({ status: "needs_review", runtime: { queue: { id: "q", status: "failed", command: "generate_publish_package",
  error: "final.mp4 or review.mp4 is required before generating a publish package" } } });

function show(item, staged) {
  elements = {};
  updateJobDetailView(item, new Map(), { manifest: {}, cuts: { clips: [] }, transcript: {} }, { staged });
  return { failure: elements["section-failure"].innerHTML, meta: elements["section-meta"].innerHTML };
}

test("the box for a failure is above the tabs, not in a tab", () => {
  const page = renderJobDetailShell({ staged: false });
  const failure = page.indexOf('id="section-failure"');
  assert.ok(failure > 0, page);
  assert.ok(failure < page.indexOf("job-workspace-tab-review") || failure < page.indexOf('role="tablist"'), "before the tabs");
  assert.ok(failure < page.indexOf('id="job-workspace-review"') && failure < page.indexOf('id="job-workspace-advanced"'));
  assert.ok(page.indexOf('id="section-meta"') > page.indexOf('id="job-workspace-advanced"'), "the details stay in Advanced");
});

for (const language of ["en", "zh"]) {
  test(`a failed one-step job says why above the tabs (${language})`, () => {
    i18n.setLanguage(language);
    const { failure, meta } = show(failedJob, false);
    assert.ok(failure.includes("error-advice-card") && failure.includes(i18n.t("error_advice.disk_space.title")), failure);
    assert.ok(!meta.includes("error-advice-card"), "shown once");
    assert.ok(meta.includes("class=\"meta\""));
  });

  test(`a one-step job whose last task failed says so above the tabs (${language})`, () => {
    i18n.setLanguage(language);
    const { failure, meta } = show(failedTask, false);
    assert.ok(failure.includes(i18n.t("job.task_failed")) && failure.includes("is required before generating a publish package"), failure);
    assert.ok(!meta.includes("failed-task"));
  });
}

test("a 3-stage job keeps it with the details in Advanced (its Stage Path card shows it on top)", () => {
  i18n.setLanguage("en");
  for (const item of [failedJob, failedTask]) {
    const { failure, meta } = show(item, true);
    assert.equal(failure, "");
    assert.ok(meta.includes("error-advice-card") || meta.includes("failed-task"), meta);
  }
});

test("a job with nothing failed shows nothing there", () => {
  i18n.setLanguage("en");
  const { failure } = show(job({ runtime: { queue: { id: "q", status: "completed", command: "generate_publish_package", error: "" } } }), false);
  assert.equal(failure, "");
});
