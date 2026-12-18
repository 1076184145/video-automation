// Home list, "Needs review": its badge counts the rows the section lists (jobs to review or fix), not the jobs
// still processing below it. With nothing to review while jobs run, the section says so instead of showing an empty
// list; the "all complete" clear state is kept for when nothing runs either.
// Run by tests/public/test_home_needs_review_ui.py, or directly: node --test tests/public/test_home_needs_review.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; } };
globalThis.document = { documentElement: {} };

const i18n = await import("../../web/js/i18n.js");
const { renderDashboardJobsForTest } = await import("../../web/js/dashboard.js");

function job(name, status, minutesAgo, fields = {}) {
  const when = new Date(Date.UTC(2026, 11, 17, 10, 0) - minutesAgo * 60000).toISOString();
  return { job_dir: `D:/jobs/${name}`, source_path: `D:/videos/${name}.mp4`, status, created_at: when, updated_at: when, ...fields };
}

function section(html, className) {
  const match = new RegExp(`<section class="${className}">([\\s\\S]*?)</section>`).exec(html);
  assert.ok(match, `no ${className} section`);
  return match[1];
}
const badge = (html) => Number(/<span class="badge optional">(\d+)<\/span>/.exec(html)?.[1]);
const rows = (html) => (html.match(/<article class="card job-card/g) || []).length;

const PROCESSING = [job("podcast", "detecting_silence", 2), job("vlog", "pending", 1)];

test("the Needs review badge counts the rows it lists, not the jobs still processing", () => {
  const html = renderDashboardJobsForTest([
    job("interview", "needs_review", 150),
    job("upload", "failed", 30),
    // A three-step flow is one row: the rough cut is done and the vertical finish waits for review.
    job("tutorial-rough", "done", 1080, { flow_id: "flow-tutorial", flow_stage: 1 }),
    job("tutorial-finish", "needs_review", 45, { flow_id: "flow-tutorial", flow_stage: 3, parent_job: "tutorial-rough" }),
    ...PROCESSING,
    job("yearend", "done", 4300),
  ]);
  const review = section(html, "dashboard-actionable");
  assert.equal(rows(review), 3);
  assert.equal(badge(review), 3, "the badge matches the listed rows");
  const processing = section(html, "dashboard-processing");
  assert.equal(rows(processing), 2);
  assert.equal(badge(processing), 2);
});

test("with only processing jobs, Needs review says nothing waits instead of showing an empty list", () => {
  const review = section(renderDashboardJobsForTest(PROCESSING), "dashboard-actionable");
  assert.equal(badge(review), 0);
  assert.equal(rows(review), 0);
  assert.doesNotMatch(review, /dashboard-job-groups/, "no empty bordered list");
  assert.match(review, /class="dashboard-actionable-none">Nothing needs your review right now\.</);
  assert.doesNotMatch(review, /dashboard-clear-state/, "jobs still run, so not the all-complete state");
});

test("with everything done, Needs review keeps the all-complete clear state", () => {
  const review = section(renderDashboardJobsForTest([job("yearend", "done", 4300), job("launch", "done", 2400)]), "dashboard-actionable");
  assert.equal(badge(review), 0);
  assert.match(review, /dashboard-clear-state/);
  assert.doesNotMatch(review, /dashboard-actionable-none/);
});

test("the nothing-to-review note is worded in both languages", () => {
  try {
    i18n.setLanguage("zh");
    const review = section(renderDashboardJobsForTest(PROCESSING), "dashboard-actionable");
    assert.match(review, /暂时没有需要你审核的内容。/);
  } finally {
    i18n.setLanguage("en");
  }
});
