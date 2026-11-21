import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

globalThis.localStorage = {
  getItem() {
    return "en";
  },
  setItem() {},
};

Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: { language: "en", platform: "test" },
});

globalThis.window = {
  addEventListener() {},
};

const { jobPhaseStates, renderJobPhases, renderLiveProgress, renderStage } = await import("../web/js/job-status.js");

test("renderStage marks an existing output as completed", () => {
  const html = renderStage("transcribe", { status: "processing" }, new Map([["transcript.json", {}]]));

  assert.match(html, /class="stage done"/);
  assert.match(html, /stage-dot">✓/);
});

test("renderStage marks the active pipeline stage as current", () => {
  const html = renderStage(
    "transcribe",
    { status: "processing", current_stage: "transcribe" },
    new Map(),
  );

  assert.match(html, /class="stage current"/);
});

test("renderStage supports multiple active stages from the backend read model", () => {
  const job = {
    status: "detecting_silence",
    active_stages: [{ stage: "detect_silence" }, { stage: "detect_freeze" }],
  };
  assert.match(renderStage("detect_silence", job, new Map()), /class="stage current"/);
  assert.match(renderStage("detect_freeze", job, new Map()), /class="stage current"/);
});

test("renderLiveProgress exposes percentage and accessible progress state", () => {
  const html = renderLiveProgress({
    status: "processing",
    current_stage: "render_review",
    stage_progress: 42.4,
    stage_message: "Rendering preview",
  });

  assert.match(html, /42%/);
  assert.match(html, /aria-valuenow="42"/);
  assert.match(html, /Rendering preview/);
});

test("renderLiveProgress exposes recovery controls for a stale running job", () => {
  const html = renderLiveProgress({
    status: "transcribing",
    current_stage: "transcribe",
    stage_progress: 95,
    runtime: { stale: true, can_cancel: true, can_delete: true },
  });

  assert.match(html, /stale job state/);
  assert.match(html, /Stale state/);
  assert.match(html, /elapsed timer and estimated progress have been stopped/);
  assert.doesNotMatch(html, /role="progressbar"/);
  assert.match(html, /id="cancel-job"/);
  assert.match(html, /id="delete-stale-job"/);
});

test("renderLiveProgress hides completed progress for terminal job states", () => {
  for (const status of ["needs_review", "done", "failed", "canceled"]) {
    const html = renderLiveProgress({
      status,
      current_stage: "render_final",
      stage_progress: 100,
      stage_message: "render_final progress 100.0%.",
    });

    assert.equal(html, "", `${status} should not render a completed progress panel`);
  }
});

test("renderLiveProgress shows cooperative cancellation while worker still owns the task", () => {
  const html = renderLiveProgress({
    status: "transcribing",
    current_stage: "transcribe",
    stage_progress: 72,
    runtime: { active: true, queue: { status: "running", cancel_requested: true } },
  });

  assert.match(html, /Canceling/);
  assert.doesNotMatch(html, /72%/);
  assert.doesNotMatch(html, /id="cancel-job"/);
});

test("empty live progress mount does not leave a blank panel", () => {
  const css = readFileSync(new URL("../web/css/style.css", import.meta.url), "utf8");

  assert.match(css, /\.live-progress:empty\s*\{\s*display:\s*none;\s*\}/);
});

const phaseFiles = (...names) => new Map(names.map((name) => [name, { name }]));
const phases = (job, files) => Object.fromEntries(jobPhaseStates(job, files));

test("job phases show what is done and that review is next before the final render", () => {
  const files = phaseFiles("manifest.json", "transcript.json", "cuts.json", "review.mp4");

  assert.deepEqual(phases({ status: "needs_review" }, files),
    { import: "done", transcript: "done", suggestions: "done", review: "current", final: "pending" });
});

test("job phases move to the final video while it renders and back to review for approval", () => {
  const prepared = phaseFiles("manifest.json", "transcript.json", "cuts.json", "review.mp4");

  assert.deepEqual(phases({ status: "rendering_final", current_stage: "render_final" }, prepared),
    { import: "done", transcript: "done", suggestions: "done", review: "done", final: "current" });
  assert.deepEqual(phases({ status: "needs_review" }, phaseFiles("manifest.json", "transcript.json", "cuts.json", "final.mp4")),
    { import: "done", transcript: "done", suggestions: "done", review: "current", final: "done" });
});

test("job phases mark everything done for a finished job and flag the first open phase on failure", () => {
  assert.ok(Object.values(phases({ status: "done" }, phaseFiles())).every((state) => state === "done"));
  assert.deepEqual(phases({ status: "failed", current_stage: "transcribe" }, phaseFiles("manifest.json")),
    { import: "done", transcript: "failed", suggestions: "pending", review: "pending", final: "pending" });
});

test("job phases follow the current processing stage", () => {
  assert.equal(phases({ status: "transcribing" }, phaseFiles("manifest.json")).transcript, "current");
  assert.equal(phases({ status: "detecting_scenes" }, phaseFiles("manifest.json", "transcript.json")).suggestions, "current");
});

test("job phase markup is an ordered list with spoken states", () => {
  const html = renderJobPhases({ status: "needs_review" }, phaseFiles("manifest.json", "transcript.json", "cuts.json"));

  assert.match(html, /<ol class="job-phases" aria-label="Progress">/);
  assert.equal((html.match(/<li class="job-phase /g) || []).length, 5);
  assert.match(html, /class="job-phase phase-review current"/);
  assert.match(html, /<span class="sr-only">in progress<\/span>/);
  assert.match(html, /<span class="sr-only">not started<\/span>/);
});
