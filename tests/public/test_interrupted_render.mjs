// A damaged video is not offered as the job's video on any page. The job page says what happened and what to do, in the
// interface language, and the advice for a render that did not give a whole video does the same.
// Run by tests/public/test_interrupted_render_ui.py, or directly: node --test tests/public/test_interrupted_render.mjs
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
const { renderDownloadsSection } = await import("../../web/js/download-section.js");
const { renderFailedTask, renderJobError } = await import("../../web/js/job-actions.js");
const { earlierFilesNote } = await import("../../web/js/job-detail-view.js");
const { readPreviewTimeline } = await import("../../web/js/preview-time-map.js");
const { renderStageBody, renderStageHeader } = await import("../../web/js/stage-path.js");
const { earlierPlanFiles, earlierPlanReason, fileMap } = await import("../../web/js/utils.js");

const entry = (name, reason = "") => ({ name, size_bytes: 10, modified_at: 1, ...(reason ? { from_earlier_plan: true, earlier_reason: reason } : {}) });
const damaged = (status = "done") => ({
  job_dir: "D:/jobs/talk", source_path: "D:/videos/talk.mp4", status, created_at: "2026-12-20T10:00:00", updated_at: "2026-12-20T10:00:00",
  files: [entry("final.mp4", "render_invalid"), entry("publish_package.json", "render_outdated"), entry("review.mp4"), entry("cuts.json")],
});

test("the reason there is no current video is that it is damaged", () => {
  assert.equal(earlierPlanReason(damaged()), "render_invalid");
  const reviewOnly = { files: [entry("final.mp4"), entry("review.mp4", "render_invalid")] };
  assert.equal(earlierPlanReason(reviewOnly), "", "final.mp4 is the video of the job");
  const empty = { files: [entry("final.mp4", "render_invalid"), entry("final_timeline_map.json", "cut_plan_empty")] };
  assert.equal(earlierPlanReason(empty), "cut_plan_empty", "rendering again would not help");
});

for (const [language, message, line, action, group, note] of [
  ["en", "The video file is damaged or incomplete. Render it again.", "Video damaged: render again", "Render again", "Damaged and earlier files", "is damaged or incomplete"],
  ["zh", "视频文件已损坏或不完整，请重新生成视频。", "视频已损坏，需要重新生成", "重新生成视频", "已损坏和较早的文件", "已损坏或不完整"],
]) {
  test(`a damaged video has to be rendered again (${language})`, () => {
    i18n.setLanguage(language);
    for (const [step, status] of [[1, "done"], [1, "needs_review"], [3, "done"], [3, "needs_review"]]) {
      const item = damaged(status);
      const ctx = { job: item, step, rough: step === 1 ? item : null, finish: step === 3 ? item : null, files: fileMap(item), ui: {}, health: {},
        manifest: { duration_seconds: 20 }, cuts: { clips: [{ start: 10, end: 14, keep: true }] } };
      const page = renderStageHeader(ctx) + renderStageBody(ctx);
      assert.ok(page.includes(message) && page.includes(line), `step ${step} ${status}`);
      assert.ok(new RegExp(`data-stage-rerun="render_final"[^>]*>${action}<`).test(page));
      assert.ok(!/data-stage-approve|data-stage-export| download>/.test(page));
    }
    const item = damaged();
    const [current, earlier] = renderDownloadsSection("talk", fileMap(item), earlierPlanFiles(item), earlierFilesNote(item)).split("download-earlier");
    assert.ok(!current.includes("final.mp4") && current.includes("review.mp4"));
    assert.ok(earlier.includes(group) && earlier.includes(note) && earlier.includes("final.mp4"));
    const error = Object.assign(new Error("server text"), { payload: { error: { code: "render_invalid", message: "server text" } }, status: 409 });
    assert.equal(i18n.localizedErrorMessage(error), message);
    assert.equal(i18n.t("quality.check.render_invalid"), message);
  });

  test(`the advice after a failed render is in the language of the page (${language})`, () => {
    i18n.setLanguage(language);
    for (const code of ["render_invalid", "video_in_use"]) {
      const job = { ...damaged("failed"), current_stage: "render_final", error: "raw", error_advice: {
        code, title: "server title", summary: "server summary", next_steps: ["server step"], raw_error: "raw",
        actions: [{ type: "rerun_stage", label: "server label", stage: "render_final" }],
      } };
      const html = renderJobError(job);
      assert.ok(!/server (title|summary|step|label)/.test(html), html);
      for (const part of ["title", "summary", "action"]) {
        const text = i18n.t(`error_advice.${code}.${part}`);
        assert.ok(html.includes(text) && /[\u4e00-\u9fff]/.test(text) === (language === "zh"), `${code}.${part}`);
      }
      assert.ok((html.match(/<li>/g) || []).length >= 2);
    }
    const other = renderJobError({ ...damaged("failed"), error_advice: { code: "not_known_here", title: "server title", summary: "server summary", next_steps: ["server step"] } });
    assert.ok(/server title/.test(other) && /server summary/.test(other) && /<li>server step/.test(other), "advice without texts here is shown as it comes");
  });

  test(`every kind of advice is in the language of the page, each button with its own label (${language})`, () => {
    i18n.setLanguage(language);
    for (const [code, types] of [["generic", ["open_health"]], ["empty_transcript", ["rerun_stage", "skip_transcribe"]],
      ["gpu_memory", ["settings_patch_and_rerun", "open_settings"]], ["missing_ffmpeg", ["open_health"]], ["disk_space", ["open_cleanup"]]]) {
      const html = renderJobError({ ...damaged("failed"), error: "raw", error_advice: { code, title: "server title", summary: "server summary",
        next_steps: ["server step"], raw_error: "raw", actions: types.map((type) => ({ type, label: "server label", stage: "transcribe", target: "#/health" })) } });
      assert.ok(!/server (title|summary|step|label)/.test(html), `${code}: ${html}`);
      const labels = types.map((type) => i18n.t(`error_advice.${code}.action.${type}`));
      assert.equal(new Set(labels).size, labels.length, code);
      for (const label of labels) assert.ok(html.includes(`>${label}</button>`), `${code}: ${label}`);
      assert.equal(/[\u4e00-\u9fff]/.test(html), language === "zh", code);
    }
  });
}

for (const [language, heading] of [["en", "The last task for this video failed."], ["zh", "这个视频的上一个任务失败了。"]]) {
  test(`a delivery that was refused says why on the page of its video (${language})`, () => {
    i18n.setLanguage(language);
    const reason = "douyin_part_01.mp4 could not be cut from final.mp4. Generate the segments again.";
    const queue = (status, command = "generate_segments", error = status === "failed" ? reason : "") => ({ id: "q", status, command, error });
    const job = (status, item, extra = {}) => ({ ...damaged(status), files: [entry("final.mp4"), entry("cuts.json")], runtime: { queue: item }, ...extra });

    const shown = renderFailedTask(job("needs_review", queue("failed")));
    assert.ok(shown.includes(heading) && shown.includes(reason), shown);
    for (const [step, status] of [[1, "done"], [3, "needs_review"]]) {
      const item = job(status, queue("failed", "generate_project_export"));
      const ctx = { job: item, step, rough: step === 1 ? item : null, finish: step === 3 ? item : null, files: fileMap(item), ui: {}, health: {},
        manifest: { duration_seconds: 20 }, cuts: { clips: [{ start: 10, end: 14, keep: true }] } };
      assert.ok(renderStageBody(ctx).includes(heading), `flow step ${step}`);
    }
    // Nothing to say while it runs or after it finished, and a run that failed says it with the job's own error.
    for (const quiet of [job("needs_review", queue("running")), job("done", queue("completed")), job("needs_review", null),
      job("failed", queue("failed", ""), { error: reason })]) {
      assert.equal(renderFailedTask(quiet), "");
    }
  });
}

test("the clips of a video are read from the record that names it", () => {
  const record = (size, start) => ({ version: 1, media: { name: "final.mp4", size_bytes: size, modified_at_ns: String(size) },
    spans: [{ source_start: start, source_end: start + 4, output_start: 0, output_end: 4 }] });
  const file = (size) => ({ name: "final.mp4", size_bytes: size, modified_at_ns: String(size) });
  const both = { ...record(20, 10), previous: record(10, 0) };
  assert.equal(readPreviewTimeline(both, file(20))[0].sourceStart, 10);
  assert.equal(readPreviewTimeline(both, file(10))[0].sourceStart, 0, "the last video is still in place");
  assert.deepEqual(readPreviewTimeline(both, file(30)), []);
  assert.deepEqual(readPreviewTimeline(record(20, 10), file(10)), []);
  assert.deepEqual(readPreviewTimeline(null, file(10)), []);
});
