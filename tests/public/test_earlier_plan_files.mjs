// While a job's cut plan keeps nothing, the server marks the output of the earlier plan. No page may offer those files
// as the current result (web/js/utils.js, fileMap); Downloads lists them apart, and a refused command says why.
// Run by tests/public/test_earlier_plan_files_ui.py, or directly: node --test tests/public/test_earlier_plan_files.mjs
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
const { renderDownloadsSection } = await import("../../web/js/download-section.js");
const { renderEnhancements } = await import("../../web/js/enhancement-panel.js");
const { selectPreviewName } = await import("../../web/js/job-detail-view.js");
const { renderStageBody, renderStageHeader, stageMediaFile } = await import("../../web/js/stage-path.js");
const { earlierPlanFiles, fileMap } = await import("../../web/js/utils.js");

const OLD = [
  "final.mp4", "web_preview.mp4", "segments/douyin_part_01.mp4", "segments_manifest.json", "publish_package.json",
  "publish_packages/douyin/title.txt", "project_exports/jianying_package/README_IMPORT.txt", "project_export_manifest.json",
  "subtitles_translated_en_clipped.ass",
];
const SOURCE_BASED = ["transcript.srt", "cover_vertical.jpg", "highlight.mp4", "metadata.json", "cuts.json"];
const entry = (name, marked) => ({ name, size_bytes: 10, modified_at: 1, ...(marked ? { from_earlier_plan: true } : {}) });
const job = (marked) => ({
  job_dir: "D:/jobs/talk", source_path: "D:/videos/talk.mp4", status: "done", created_at: "2026-12-19T10:00:00", updated_at: "2026-12-19T10:00:00",
  files: [...OLD.map((name) => entry(name, marked)), ...SOURCE_BASED.map((name) => entry(name, false))],
});

test("marked files are not current on any page", () => {
  const current = fileMap(job(true));
  assert.deepEqual([...current.keys()].sort(), [...SOURCE_BASED].sort());
  assert.deepEqual([...earlierPlanFiles(job(true)).keys()].sort(), [...OLD].sort());
  assert.equal(selectPreviewName(current), "");
  assert.equal(stageMediaFile(3, current), "");
  assert.ok(!renderDashboardJobsForTest([job(true)]).includes("final.mp4"));

  const panel = renderEnhancements("talk", current, { segments: null, publishPackage: null, projectExport: null });
  for (const name of OLD) assert.ok(!panel.includes(name), `${name} is offered as current`);
  assert.ok(panel.includes("final_translated") === false && /id="render-translated-subtitles"[^>]*disabled/.test(panel));
});

test("without marks every file is current", () => {
  assert.equal(fileMap(job(false)).size, OLD.length + SOURCE_BASED.length);
  assert.equal(earlierPlanFiles(job(false)).size, 0);
  assert.equal(selectPreviewName(fileMap(job(false))), "web_preview.mp4");
  assert.ok(!renderDownloadsSection("talk", fileMap(job(false)), earlierPlanFiles(job(false))).includes("download-earlier"));
});

for (const [language, title, note] of [
  ["en", "From an earlier cut plan", "The cut plan keeps no clips now."],
  ["zh", "来自之前的剪辑单", "当前剪辑单没有保留任何片段。"],
]) {
  test(`Downloads keeps the old files in a group of their own (${language})`, () => {
    i18n.setLanguage(language);
    const html = renderDownloadsSection("talk", fileMap(job(true)), earlierPlanFiles(job(true)));
    const [current, earlier] = html.split("download-earlier");
    assert.ok(earlier.includes(title) && earlier.includes(note));
    for (const name of OLD) assert.ok(earlier.includes(name) && !current.includes(name), name);
    for (const name of SOURCE_BASED) assert.ok(current.includes(name) && !earlier.includes(name), name);
    assert.ok(!/primary[^>]*final\.mp4/.test(html), "an old video must not be the main download");
  });
}

for (const [language, empty, line, ready] of [
  ["en", "The cut plan keeps no clips. Review the cuts first.", "No clips kept", /video is ready|Rough cut ready|Ready to publish|Check the vertical video/],
  ["zh", "剪辑单没有保留任何片段，请先检查剪辑。", "没有保留片段", /竖屏视频已完成|粗剪完成(?!后)|可以发布|检查竖屏视频/],
]) {
  test(`the stage page calls nothing ready while the plan keeps nothing (${language})`, () => {
    i18n.setLanguage(language);
    for (const [step, status] of [[1, "done"], [1, "needs_review"], [3, "done"], [3, "needs_review"]]) {
      const page = (marked) => {
        const item = { ...job(marked), status };
        const ctx = { job: item, step, rough: step === 1 ? item : null, finish: step === 3 ? item : null, files: fileMap(item), ui: {}, health: {},
          manifest: { duration_seconds: 8 }, cuts: { clips: marked ? [] : [{ start: 0, end: 4, keep: true }] } };
        return renderStageHeader(ctx) + renderStageBody(ctx);
      };
      assert.ok(ready.test(page(false)) && !page(false).includes(empty), `step ${step} ${status}, a plan with clips`);
      assert.ok(!ready.test(page(true)) && page(true).includes(empty), `step ${step} ${status}, an empty plan`);
      assert.ok(page(true).includes(line) && !page(false).includes(line));
      assert.ok(/data-stage-open-workspace="review"/.test(page(true)) && !/data-stage-approve|data-stage-export| download>/.test(page(true)));
    }
  });
}

test("a refused command is explained in the interface language", () => {
  const error = Object.assign(new Error("server text"), { payload: { error: { code: "cut_plan_empty", message: "server text" } }, status: 409 });
  i18n.setLanguage("en");
  assert.equal(i18n.localizedErrorMessage(error), "The cut plan keeps no clips. Review the cuts first.");
  i18n.setLanguage("zh");
  assert.equal(i18n.localizedErrorMessage(error), "剪辑单没有保留任何片段，请先检查剪辑。");
});
