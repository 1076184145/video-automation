// While a job's cut plan keeps nothing, or its video shows other clips, the server marks the old output. No page may offer those files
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
const { earlierFilesNote, selectPreviewName, updateJobDetailView } = await import("../../web/js/job-detail-view.js");
const { hasAssetPack } = await import("../../web/js/flow.js");
const { renderStageBody, renderStageHeader, stageMediaFile } = await import("../../web/js/stage-path.js");
const { earlierPlanFiles, earlierPlanReason, fileMap } = await import("../../web/js/utils.js");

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

test("an export says how many lines its subtitle file leaves out", () => {
  const panel = (lines) => renderEnhancements("talk", fileMap(job(false)), {
    projectExport: { exports: { premiere: { files: [], ...lines }, jianying: { files: [], clips: [], ...lines } } },
  });
  const note = (count) => /data-lines-left-out>([^<]*)</.exec(panel(count ? { subtitles_left_out: Array(count).fill({ start: 1, end: 2 }) } : {}))?.[1] || "";
  assert.equal(note(0), "");
  assert.ok(note(1).startsWith("1 line is not in the exported subtitle file"));
  assert.ok(note(12).startsWith("12 lines are not in the exported subtitle file"));
  // The captions in the video keep such a line whole, so the subtitle file and the video can differ.
  assert.ok(note(1).endsWith("README_IMPORT.txt lists its time. Burned-in captions may still show the full line, including words you cut. Check the video before sharing."));
  assert.ok(note(12).endsWith("README_IMPORT.txt lists their times. Burned-in captions may still show the full lines, including words you cut. Check the video before sharing."));
  assert.equal(panel({ subtitles_left_out: [{ start: 1, end: 2 }] }).split("Burned-in").length, 2, "said once for both packages");
  i18n.setLanguage("zh");
  for (const count of [1, 2]) {
    assert.ok(note(count).startsWith(`导出的字幕文件略去了 ${count} 行`));
    assert.ok(note(count).endsWith("时间列在 README_IMPORT.txt 中。视频内嵌字幕仍可能显示完整原句，包括已剪掉的内容。分享前请检查成片。"));
  }
  i18n.setLanguage("en");
});

for (const [language, title, note, warning] of [
  ["en", "Earlier versions", "made from an earlier transcript", "No longer matches the transcript: English."],
  ["zh", "较早的版本", "由之前的转写、翻译或视频生成", "与当前转写内容不一致：英文。"],
]) {
  test(`a translation of an earlier transcript cannot be rendered (${language})`, () => {
    i18n.setLanguage(language);
    const names = ["transcript_translated_en.json", "subtitles_translated_en_clipped.ass", "final_translated_en.mp4"];
    const marked = (reason) => ({
      ...job(false),
      files: ["final.mp4", "transcript_translated_zh.json"].map((name) => entry(name, false))
        .concat(names.map((name) => ({ ...entry(name, Boolean(reason)), ...(reason ? { earlier_reason: reason } : {}) }))),
    });
    const render = (item) => renderEnhancements("talk", fileMap(item), { job: item, segments: null, publishPackage: null, projectExport: null });
    assert.match(render(marked("")), /data-renderable-targets="zh,en"/);
    assert.ok(!render(marked("")).includes(warning));
    const outdated = marked("translation_outdated");
    assert.match(render(outdated), /data-renderable-targets="zh"/);
    assert.ok(render(outdated).includes(warning));
    const [current, earlier] = renderDownloadsSection("talk", fileMap(outdated), earlierPlanFiles(outdated), earlierFilesNote(outdated)).split("download-earlier");
    assert.ok(earlier.includes(title) && earlier.includes(note));
    for (const name of names) assert.ok(earlier.includes(name) && !current.includes(name), name);
    assert.ok(current.includes("final.mp4"));
    assert.equal(earlierPlanReason(outdated), "", "the video itself is current");
    for (const code of ["translation_outdated", "translation_invalid"]) {
      assert.notEqual(i18n.localizedErrorMessage({ payload: { error: { code } }, message: "raw" }), "raw");
    }
  });
}

test("the job page says that a translation does not fit the transcript any more", (context) => {
  i18n.setLanguage("en");
  const sections = new Map();
  const section = () => ({ innerHTML: "", querySelector: () => null, querySelectorAll: () => [] });
  const { getElementById, querySelector } = document;
  context.after(() => Object.assign(document, { getElementById, querySelector }));
  document.querySelector = () => null;
  document.getElementById = (id) => {
    if (!id.startsWith("section-")) return null;
    if (!sections.has(id)) sections.set(id, section());
    return sections.get(id);
  };
  const translated = { ...entry("transcript_translated_ja.json", true), earlier_reason: "translation_outdated" };
  const item = { ...job(false), files: [entry("final.mp4", false), translated] };
  updateJobDetailView(item, fileMap(item), {});  // the page gets the job and what it loaded for it, as in job-detail.js
  const panel = sections.get("section-enhancements").innerHTML;
  assert.match(panel, /id="render-translated-subtitles"/);
  assert.ok(panel.includes("No longer matches the transcript: Japanese."), "a button that is off says why");
});

test("a project folder of an earlier transcript or video is not offered as current", () => {
  i18n.setLanguage("en");
  const folder = ["project_exports/jianying_package/README_IMPORT.txt", "project_exports/jianying_package/final.mp4", "project_export_manifest.json"];
  const item = {
    ...job(false),
    files: [entry("final.mp4", false), ...folder.map((name) => ({ ...entry(name, true), earlier_reason: "export_outdated" }))],
  };
  assert.deepEqual([...fileMap(item).keys()], ["final.mp4"]);
  assert.equal(hasAssetPack(item), false, "the first stage asks for the asset pack again");
  const [current, earlier] = renderDownloadsSection("talk", fileMap(item), earlierPlanFiles(item), earlierFilesNote(item)).split("download-earlier");
  assert.ok(earlier.includes("Earlier versions") && earlier.includes("Create them again"));
  for (const name of folder) assert.ok(earlier.includes(name) && !current.includes(name), name);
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

// ----- the plan keeps clips, but the video shows those of an earlier plan -----

const outdated = (names = OLD) => {
  const item = job(false);
  item.files = item.files.map((file) => (names.includes(file.name) ? { ...file, from_earlier_plan: true, earlier_reason: "render_outdated" } : file));
  return item;
};

test("the reason there is no current video", () => {
  assert.equal(earlierPlanReason(job(false)), "");
  assert.equal(earlierPlanReason(job(true)), "cut_plan_empty");
  assert.equal(earlierPlanReason(outdated()), "render_outdated");
  assert.equal(earlierPlanReason(outdated(["publish_package.json", "segments_manifest.json"])), "", "only the package of the last video is old");
  assert.equal(earlierPlanReason(null), "");
  const review = { files: [{ name: "review.mp4", from_earlier_plan: true, earlier_reason: "render_outdated" }] };
  assert.equal(earlierPlanReason(review), "render_outdated");
  assert.equal(earlierPlanReason({ files: [...review.files, { name: "final.mp4" }] }), "", "final.mp4 is the video of the job");
});

for (const [language, message, line, action, note, ready] of [
  ["en", "The video does not match the current clips. Render it again.", "Cuts changed: render again", "Render again",
    "do not belong to the current clips and video", /video is ready|Rough cut ready|Ready to publish|Check the vertical video/],
  ["zh", "视频与当前剪辑片段不一致，请重新生成视频。", "剪辑已更改，需要重新生成", "重新生成视频",
    "不属于当前的剪辑片段和视频", /竖屏视频已完成|粗剪完成(?!后)|可以发布|检查竖屏视频/],
]) {
  test(`a video of an earlier plan has to be rendered again (${language})`, () => {
    i18n.setLanguage(language);
    for (const [step, status] of [[1, "done"], [1, "needs_review"], [3, "done"], [3, "needs_review"]]) {
      const item = { ...outdated(), status };
      const ctx = { job: item, step, rough: step === 1 ? item : null, finish: step === 3 ? item : null, files: fileMap(item), ui: {}, health: {},
        manifest: { duration_seconds: 20 }, cuts: { clips: [{ start: 10, end: 14, keep: true }] } };
      const page = renderStageHeader(ctx) + renderStageBody(ctx);
      assert.ok(page.includes(message) && page.includes(line) && !ready.test(page), `step ${step} ${status}`);
      assert.ok(new RegExp(`data-stage-rerun="render_final"[^>]*>${action}<`).test(page));
      assert.ok(!/data-stage-approve|data-stage-export| download>/.test(page));
    }
    const html = renderDownloadsSection("talk", fileMap(outdated()), earlierPlanFiles(outdated()), "download.earlier_video_note");
    assert.ok(html.split("download-earlier")[1].includes(note));
    const error = Object.assign(new Error("server text"), { payload: { error: { code: "render_outdated", message: "server text" } }, status: 409 });
    assert.equal(i18n.localizedErrorMessage(error), message);
  });
}
