import { API, isAbortError } from "./api.js";
import { approvalErrorMessage, approveJob } from "./approval.js";
import { confirmAction } from "./confirm-dialog.js";
import {
  ASSET_PACK_DIR,
  ASSET_PACK_MARKER,
  FLOW_EDIT,
  FLOW_FINISH,
  FLOW_ROUGH,
  PREMIERE_MARKER,
  cpuRetryOverride,
  defaultStep,
  failedStage,
  finishPayload,
  flowRerunOptions,
  hasAssetPack,
  isEncoderFailure,
  jobFlow,
  roughCutPayload,
} from "./flow.js";
import { framingOptionsHtml } from "./framing.js";
import { localizedErrorMessage, t } from "./i18n.js";
import { icon } from "./icons.js";
import { renderFailedTask, renderJobError } from "./job-actions.js";
import { setButtonLoading, showToast } from "./toast.js";
import {
  basename,
  earlierPlanReason,
  escapeHtml,
  formatDate,
  formatTime,
  jobName,
  stageForStatus,
  statusGroup,
  statusLabelKey,
  webPreviewIsStale,
} from "./utils.js";

// Stage Path job page: the header with the ①②③ stepper and one card per step on top of the existing review
// workspace (which job-detail.js keeps below, collapsed for 3-stage videos). Markup builders are pure; the
// controller below binds the actions. Jobs without a flow link (Full Auto, older jobs, the Go/Rust servers)
// keep the single-step page.

const ROUGH_STAGES = ["probe", "detect_corruption", "extract_audio", "detect_silence", "detect_freeze", "detect_scenes", "plan_cuts", "render_final"];
const FINISH_STAGES = ["probe", "extract_audio", "transcribe", "style_subtitles", "plan_crop", "plan_render", "render_final", "render_web_preview"];
const STAGE_OUTPUTS = {
  probe: "manifest.json",
  detect_corruption: "corrupt.json",
  extract_audio: "audio.wav",
  transcribe: "transcript.json",
  detect_silence: "silence.json",
  detect_freeze: "freeze.json",
  detect_scenes: "scene.json",
  plan_cuts: "cuts.json",
  style_subtitles: "subtitles.ass",
  plan_crop: "crop_plan.json",
  plan_render: "render_preview.json",
  render_final: "final.mp4",
  render_web_preview: "web_preview.mp4",
};
const SUBTITLE_PRESETS = ["classic", "douyin", "bilibili"];
export const LOOK_LIMITS = Object.freeze({ size: [28, 96], margin: [150, 600] });
// Rough-cut tuning quick fills. Numbers are global defaults (Settings › Rough cut); see TUNE_FIELDS.
export const TUNE_PRESETS = Object.freeze({
  gentle: { SILENCE_THRESHOLD_DB: -40, SILENCE_MIN_LENGTH_SECONDS: 1.2, SILENCE_MIN_GAP_SECONDS: 0.5, CUT_MIN_CLIP_SECONDS: 2.5, CUT_MERGE_GAP_SECONDS: 2 },
  normal: { SILENCE_THRESHOLD_DB: -35, SILENCE_MIN_LENGTH_SECONDS: 0.8, SILENCE_MIN_GAP_SECONDS: 0.35, CUT_MIN_CLIP_SECONDS: 2, CUT_MERGE_GAP_SECONDS: 1.5 },
  tight: { SILENCE_THRESHOLD_DB: -30, SILENCE_MIN_LENGTH_SECONDS: 0.5, SILENCE_MIN_GAP_SECONDS: 0.25, CUT_MIN_CLIP_SECONDS: 1.5, CUT_MERGE_GAP_SECONDS: 1 },
});
const TUNE_FIELDS = [
  // [env key, health settings key under "detection", min, max, step, unit]
  ["SILENCE_THRESHOLD_DB", "silence_threshold_db", -60, -15, 1, "dB"],
  ["SILENCE_MIN_LENGTH_SECONDS", "silence_min_length", 0.2, 3, 0.05, "s"],
  ["SILENCE_MIN_GAP_SECONDS", "silence_min_gap", 0.1, 2, 0.05, "s"],
  ["CUT_MIN_CLIP_SECONDS", "cut_min_clip_seconds", 0.5, 10, 0.5, "s"],
  ["CUT_MERGE_GAP_SECONDS", "cut_merge_gap_seconds", 0, 5, 0.1, "s"],
];

/** Mutable per-page UI state that survives re-renders (typed paths, pending look edits, open drawers). */
export function createStageUiState() {
  return {
    includeClips: false,
    bring: { path: "", label: "", language: "", framing: "", burn: true, uploading: false, progress: 0, error: "" },
    recordings: null,
    look: null,
    busy: "",
  };
}

/**
 * The step a job page shows: 0 for a job without a flow (single-step page), 3 for a finish job, and for a rough
 * cut the step named in the hash (1 or 2) or the one the job has reached.
 */
export function resolveStageStep(job, requested = 0, { hasFinish = false } = {}) {
  const flow = jobFlow(job);
  if (!flow) return 0;
  if (flow.stage === FLOW_FINISH) return FLOW_FINISH;
  if (requested === FLOW_ROUGH || requested === FLOW_EDIT) return requested;
  return defaultStep(job, { hasFinish }) || FLOW_ROUGH;
}

/** Label of the collapsible that holds the full review workspace on a 3-stage page. */
export function stageWorkspaceLabel(step) {
  if (step === FLOW_FINISH) return { title: t("stage.workspace_finish"), note: t("stage.workspace_finish_note") };
  if (step === FLOW_EDIT) return { title: t("stage.workspace_edit"), note: t("stage.workspace_edit_note") };
  return { title: t("stage.workspace_rough"), note: t("stage.workspace_rough_note") };
}

function stateOf(job) {
  if (!job) return "locked";
  const group = statusGroup(job.status);
  if (group === "failed") return "failed";
  if (group === "processing") return ["pending", "queued", "paused"].includes(job.status) ? "queued" : "running";
  if (group === "review") return "needs";
  return "done";
}

/** Why there is no current video: the plan keeps nothing, or the video is damaged or was made from an earlier plan ("" if none of them). */
function withoutVideo(ctx) {
  if (Array.isArray(ctx.cuts?.clips) && ctx.cuts.clips.length === 0) return "cut_plan_empty";
  return earlierPlanReason(ctx.job);
}

function percentOf(job) {
  if (typeof job?.stage_progress === "number" && job.current_stage) {
    const stages = jobFlow(job)?.stage === FLOW_FINISH ? FINISH_STAGES : ROUGH_STAGES;
    const index = Math.max(0, stages.indexOf(job.current_stage));
    return Math.round(((index + Math.min(100, Math.max(0, job.stage_progress)) / 100) / stages.length) * 100);
  }
  return null;
}

export function videoTitle(job, manifest = null) {
  return manifest?.source_name || basename(job?.source_path) || jobName(job || { job_dir: "" });
}

// ---------- header + stepper ----------

/** Stepper entries for a flow: each with state, link and the short status line under its name. */
export function stepperItems({ rough, finish, step, roughName = "" }) {
  const roughState = stateOf(rough);
  const roughReady = roughState === "done" || roughState === "needs";
  const finishState = finish ? stateOf(finish) : "locked";
  const roughHref = (target) => (roughName ? `#/jobs/${encodeURIComponent(roughName)}/${target}` : "");
  const finishHref = finish ? `#/jobs/${encodeURIComponent(jobName(finish))}` : "";
  const roughLine = {
    queued: t("stage.line_queued"),
    running: t("stage.line_rough_running").replace("{percent}", String(percentOf(rough) ?? 0)),
    failed: t("stage.line_failed"),
    needs: t("stage.line_rough_done"),
    done: t("stage.line_rough_done"),
    locked: t("stage.line_unavailable"),
  }[roughState];
  const editState = !roughReady ? "locked" : finish ? "done" : "needs";
  const editLine = {
    locked: t("stage.line_after_1"),
    needs: rough && hasAssetPack(rough) ? t("stage.line_edit_waiting") : t("stage.line_edit_export"),
    done: t("stage.line_edit_done"),
  }[editState];
  const finishLine = {
    locked: t("stage.line_after_2"),
    queued: t("stage.line_queued"),
    running: t("stage.line_finish_running").replace("{percent}", String(percentOf(finish) ?? 0)),
    failed: t("stage.line_failed"),
    needs: t("stage.line_finish_check"),
    done: t("stage.line_finish_done"),
  }[finishState];
  const lineOf = (item, state, line) => {
    const reason = ["needs", "done"].includes(state) ? earlierPlanReason(item) : "";
    return { cut_plan_empty: t("stage.line_no_clips"), render_invalid: t("stage.line_damaged"), render_outdated: t("stage.line_render_again") }[reason] || line;
  };
  return [
    { step: FLOW_ROUGH, name: t("stage.name_1"), state: roughState === "needs" ? "done" : roughState, line: lineOf(rough, roughState, roughLine), href: roughHref(1), active: step === FLOW_ROUGH, percent: percentOf(rough) },
    { step: FLOW_EDIT, name: t("stage.name_2"), state: editState, line: editLine, href: roughReady ? roughHref(2) : "", active: step === FLOW_EDIT, percent: null },
    { step: FLOW_FINISH, name: t("stage.name_3"), state: finishState, line: lineOf(finish, finishState, finishLine), href: finishHref, active: step === FLOW_FINISH, percent: percentOf(finish) },
  ];
}

export function renderStageHeader(ctx) {
  const { job, step, rough, finish, manifest } = ctx;
  const titleJob = rough || job;
  const title = videoTitle(titleJob, rough === job || !rough ? manifest : null);
  const group = statusGroup(job.status);
  const items = stepperItems({ rough, finish, step, roughName: rough ? jobName(rough) : "" });
  const duration = Number(manifest?.duration_seconds || 0);
  const meta = [
    job.created_at ? `${t("common.created")}: ${escapeHtml(formatDate(job.created_at))}` : "",
    duration > 0 ? `${t("common.duration")}: ${formatTime(duration)}` : "",
  ].filter(Boolean).join(" · ");
  return `
    <section class="page-head stage-head">
      <div class="stage-head-main">
        <p class="stage-crumb"><a href="#/">${t("nav.home")}</a> / <span class="stage-chip">${t("stage.three_stage")}</span></p>
        <h1 class="page-title" title="${escapeHtml(title)}">${escapeHtml(title)}</h1>
        ${meta ? `<p class="stage-meta">${meta}</p>` : ""}
      </div>
      <div class="stage-head-actions">
        <span class="badge ${group}">${t(statusLabelKey(job.status))}</span>
        <button class="button compact-button" type="button" data-open-log="${escapeHtml(jobName(job))}">${icon("log")}${t("stage.open_log")}</button>
      </div>
    </section>
    <ol class="stage-stepper" aria-label="${t("stage.stepper_label")}">
      ${items.map((item) => {
        const content = `
          <span class="stage-num" ${item.state === "running" && item.percent !== null ? `style="--p:${item.percent}%"` : ""}>
            <span>${item.state === "done" ? icon("check") : item.state === "failed" ? icon("exclaim") : item.state === "locked" ? icon("lock") : item.step}</span>
          </span>
          <span class="stage-text"><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.line)}</small></span>`;
        return `
          <li class="stage-step s${item.step} ${item.state} ${item.active ? "active" : ""}">
            ${item.href && !item.active
              ? `<a href="${item.href}">${content}</a>`
              : `<span class="stage-step-box" ${item.active ? 'aria-current="step"' : 'aria-disabled="true"'}>${content}</span>`}
          </li>`;
      }).join("")}
    </ol>`;
}

/** A small note for jobs without a flow link: everything for them stays on this one page. */
export function renderSingleStepNote(job) {
  const framing = job?.render_choices?.framing;  // of a vertical video; older servers do not say
  return `
    <div class="stage-single-note" role="note">
      ${icon("sparkle")}
      <span><strong>${t("stage.single_title")}</strong> ${t("stage.single_note")}${framing ? ` ${t("stage.single_framing").replace("{mode}", t(`stage.framing_mode_${verticalModeKey(framing)}`))}` : ""}</span>
    </div>`;
}

// ---------- step bodies ----------

export function renderStageBody(ctx) {
  const { job, step } = ctx;
  if (step === FLOW_EDIT) return renderEditStep(ctx);
  const state = stateOf(job);
  if (state === "failed") return renderFailureCard(ctx);
  if (state === "queued" || state === "running") return renderRunningCard(ctx);
  return renderFailedTask(job) + (step === FLOW_FINISH ? renderFinishStep(ctx) : renderRoughStep(ctx));
}

function pipelineList(job, stages, files) {
  const current = job.current_stage || stageForStatus(job.status);
  const failed = statusGroup(job.status) === "failed";
  return `
    <ul class="stage-pipe">
      ${stages.map((stage) => {
        const done = files.has(STAGE_OUTPUTS[stage]) && stage !== current;
        const state = stage === current ? (failed ? "failed" : "current") : done ? "done" : "";
        return `<li class="${state}">${state === "done" ? icon("check") : state === "current" && !failed ? '<span class="spinner" aria-hidden="true"></span>' : state === "failed" ? icon("alert") : '<span class="stage-pipe-dot" aria-hidden="true"></span>'}<span>${escapeHtml(t(`stage.${stage}`))}</span></li>`;
      }).join("")}
    </ul>`;
}

function renderRunningCard(ctx) {
  const { job, step, files } = ctx;
  const finishStep = step === FLOW_FINISH;
  const queued = stateOf(job) === "queued";
  return `
    <section class="stage-card stage-running">
      <div class="stage-card-head">
        <span class="stage-card-icon s${finishStep ? 3 : 1}">${icon(finishStep ? "phone" : "film")}</span>
        <div>
          <h2>${t(queued ? "stage.running_queued" : finishStep ? "stage.running_finish" : "stage.running_rough")}</h2>
          <p class="muted">${t("stage.running_note")}</p>
        </div>
      </div>
      ${pipelineList(job, finishStep ? FINISH_STAGES : ROUGH_STAGES, files)}
      <div class="stage-actions">
        <button class="button" type="button" data-open-log="${escapeHtml(jobName(job))}">${icon("log")}${t("stage.open_log")}</button>
      </div>
    </section>`;
}

export function renderFailureCard(ctx) {
  const { job, step } = ctx;
  const stage = failedStage(job, job.error_advice?.actions?.find((action) => action?.stage)?.stage || "");
  const actions = Array.isArray(job.error_advice?.actions) ? job.error_advice.actions : [];
  const adviceOffersCpu = actions.some((action) => cpuRetryOverride(action));
  const offerCpu = isEncoderFailure(job) && !adviceOffersCpu;
  const name = escapeHtml(jobName(job));
  return `
    <section class="stage-card stage-failure" role="alert">
      <div class="stage-card-head">
        <span class="stage-card-icon danger">${icon("alert")}</span>
        <div>
          <h2>${t("stage.failed_title").replace("{stage}", escapeHtml(stage ? t(`stage.${stage}`) : t("stage.failed_unknown")))}</h2>
          <p class="muted">${t("stage.failed_note")}</p>
        </div>
      </div>
      ${renderJobError(job)}
      <div class="stage-actions">
        ${stage ? `<button class="button primary" type="button" data-stage-rerun="${escapeHtml(stage)}">${t("stage.rerun_this_stage")}</button>` : ""}
        ${offerCpu && stage ? `<button class="button" type="button" data-stage-cpu-retry="${escapeHtml(stage)}">${t("stage.cpu_retry")}</button>` : ""}
        ${jobFlow(job) ? `<button class="button" type="button" data-stage-restart>${t(step === FLOW_FINISH ? "stage.restart_finish" : "stage.restart_rough")}</button>` : ""}
        <button class="button" type="button" data-open-log="${name}">${icon("log")}${t("stage.open_log")}</button>
      </div>
      <p class="muted stage-fine">${t("stage.rerun_scope")}${offerCpu || adviceOffersCpu ? ` ${t("stage.cpu_scope")}` : ""}</p>
    </section>`;
}

/** The kept and removed time of a rough cut, from cuts.json. */
export function roughCutSummary(cuts, manifest) {
  const clips = Array.isArray(cuts?.clips) ? cuts.clips : [];
  const kept = clips.filter((clip) => clip && clip.keep !== false).reduce((sum, clip) => {
    const start = Number(clip.start);
    const end = Number(clip.end);
    return Number.isFinite(start) && Number.isFinite(end) && end > start ? sum + (end - start) : sum;
  }, 0);
  const source = Number(cuts?.duration_seconds || manifest?.duration_seconds || 0);
  const removed = Math.max(0, source - kept);
  const segments = clips.filter((clip) => clip && clip.keep !== false).length;
  return { source, kept, removed, percent: source > 0 ? Math.round((removed / source) * 100) : 0, segments };
}

function exportBusy(job) {
  return Boolean(job.runtime?.active) || ["pending", "running"].includes(String(job.runtime?.queue?.status || ""));
}

function renderRoughStep(ctx) {
  const { job, files, cuts, manifest, ui } = ctx;
  const summary = roughCutSummary(cuts, manifest);
  const packReady = hasAssetPack(job);
  const busy = exportBusy(job);
  const name = jobName(job);
  const mp4 = files.has("final.mp4") ? API.jobFileUrl(name, "final.mp4", true) : "";
  const premiere = files.has(PREMIERE_MARKER);
  const exportButton = `
    <button class="button primary stage-cta" type="button" data-stage-export="jianying" ${busy ? "disabled" : ""}>
      ${busy ? '<span class="spinner" aria-hidden="true"></span>' : icon("download")}
      <span>${busy ? t("stage.exporting") : packReady ? t("stage.export_again") : t("stage.export_pack")}</span>
    </button>`;
  return `
    <section class="stage-rough">
      <div class="stage-media-col">
        <div class="stage-media wide" data-stage-media-slot></div>
        <div class="stage-review-entry" data-stage-review-entry></div>
      </div>
      <aside class="stage-card stage-summary">
        ${withoutVideo(ctx) ? `<div class="stage-primary">${renderWithoutVideo(ctx)}</div>` : `<div class="stage-ok">${icon("check")}<span>${t("stage.rough_ready")}</span></div>`}
        ${summary.source > 0 ? `
          <div>
            <div class="stage-big">${formatTime(summary.source)}<span class="stage-arrow">→</span>${formatTime(summary.kept)}</div>
            <div class="stage-delta">${t("stage.rough_delta").replace("{removed}", formatTime(summary.removed)).replace("{percent}", String(summary.percent)).replace("{segments}", String(summary.segments))}</div>
          </div>` : ""}
        ${withoutVideo(ctx) ? "" : `<div class="stage-cta-block">
          ${packReady
            ? `<a class="button primary stage-cta" href="#/jobs/${encodeURIComponent(name)}/2">${t("stage.go_edit")}</a>`
            : exportButton}
          <label class="check stage-check"><input type="checkbox" data-stage-include-clips ${ui.includeClips ? "checked" : ""} ${busy ? "disabled" : ""} /> ${t("stage.include_clips")}</label>
          ${packReady ? exportButton.replace("button primary stage-cta", "button stage-cta-secondary") : ""}
          <p class="stage-fine">${t("stage.pack_explain")}</p>
          <div class="stage-alt-links">
            <span>${t("stage.also")}</span>
            ${premiere
              ? `<a href="${API.jobFileUrl(name, PREMIERE_MARKER, true)}" download>${t("stage.premiere_download")}</a>`
              : `<button class="linkish" type="button" data-stage-export="premiere" ${busy ? "disabled" : ""}>${t("stage.premiere_export")}</button>`}
            ${mp4 ? `<span aria-hidden="true">·</span><a href="${mp4}" download>${t("stage.download_rough_mp4")}</a>` : ""}
          </div>
        </div>`}
        <div class="stage-secondary-row">
          <button class="button compact-button" type="button" data-stage-tune>${icon("tune")}${t("stage.tune")}</button>
        </div>
        ${renderTechnicalDetails(ctx)}
      </aside>
    </section>`;
}

function renderWithoutVideo(ctx) {
  const reason = withoutVideo(ctx);
  if (reason === "cut_plan_empty") {
    return `
      <div class="stage-primary-copy"><b>${t("error.cut_plan_empty")}</b></div>
      <button class="button primary stage-cta" type="button" data-stage-open-workspace="review">${t("stage.review_cuts")}</button>`;
  }
  return `
    <div class="stage-primary-copy"><b>${t(`error.${reason}`)}</b></div>
    <button class="button primary stage-cta" type="button" data-stage-rerun="render_final" ${exportBusy(ctx.job) ? "disabled" : ""}>${t("stage.render_again")}</button>`;
}

function renderTechnicalDetails(ctx) {
  const { job, files, freeze, scene, stageTimings, health } = ctx;
  const detection = health?.settings?.detection || {};
  const timings = Array.isArray(stageTimings?.stages) ? stageTimings.stages : [];
  const timeOf = (stage) => {
    const entry = timings.find((item) => item?.stage === stage && Number.isFinite(Number(item.duration_seconds)));
    return entry ? formatTime(Number(entry.duration_seconds)) : "";
  };
  const counts = [
    Array.isArray(freeze?.freezes) ? `${t("stage.tech_freezes")}: ${freeze.freezes.length || t("stage.tech_no_freezes")}` : "",
    Array.isArray(scene?.scenes) ? `${t("stage.tech_scenes")}: ${scene.scenes.length}` : "",
  ].filter(Boolean);
  const values = TUNE_FIELDS
    .filter(([, key]) => detection[key] !== undefined && detection[key] !== null)
    .map(([env, key]) => `<dt>${escapeHtml(env)}</dt><dd>${escapeHtml(String(detection[key]))}</dd>`).join("");
  return `
    <details class="stage-tech" data-persist-open="tech">
      <summary>${t("stage.tech_details")}</summary>
      <div class="stage-tech-body">
        <ul class="stage-pipe compact">
          ${ROUGH_STAGES.filter((stage) => files.has(STAGE_OUTPUTS[stage]) || timeOf(stage)).map((stage) => `
            <li class="done">${icon("check")}<span>${escapeHtml(t(`stage.${stage}`))}</span><span class="stage-pipe-time">${timeOf(stage)}</span></li>`).join("")}
        </ul>
        ${counts.length ? `<p class="muted">${counts.join(" · ")}</p>` : ""}
        ${values ? `<dl class="stage-kv">${values}</dl>` : ""}
        <p class="muted stage-fine">${t("stage.tech_job")}: <code>${escapeHtml(jobName(job))}</code></p>
      </div>
    </details>`;
}

function packFiles(files) {
  return [...files.values()]
    .filter((file) => String(file.name || "").startsWith(`${ASSET_PACK_DIR}/`))
    .sort((a, b) => String(a.name).localeCompare(String(b.name)));
}

function folderOf(path) {
  const value = String(path || "");
  const index = Math.max(value.lastIndexOf("/"), value.lastIndexOf("\\"));
  return index > 0 ? value.slice(0, index) : value;
}

function formatSize(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(1)} GiB`;
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MiB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${value} B`;
}

function renderEditStep(ctx) {
  const { job, files, finish } = ctx;
  const state = stateOf(job);
  if (state !== "done" && state !== "needs") {
    return `
      <section class="stage-card stage-locked">
        <span class="stage-card-icon">${icon("lock")}</span>
        <h2>${t("stage.edit_locked_title")}</h2>
        <p class="muted">${t("stage.edit_locked_note")}</p>
        <a class="button primary" href="#/jobs/${encodeURIComponent(jobName(job))}/1">${t("stage.go_rough")}</a>
      </section>`;
  }
  const name = jobName(job);
  const pack = packFiles(files);
  const readme = files.get(ASSET_PACK_MARKER);
  const busy = exportBusy(job);
  const clipCount = pack.filter((file) => file.name.startsWith(`${ASSET_PACK_DIR}/clips/`)).length;
  const listed = pack.filter((file) => !file.name.startsWith(`${ASSET_PACK_DIR}/clips/`));
  const totalSize = pack.reduce((sum, file) => sum + (Number(file.size_bytes) || 0), 0);
  const packCard = readme ? `
    <div class="stage-ready-line">${icon("check")}<span>${t("stage.pack_ready").replace("{count}", String(pack.length)).replace("{size}", formatSize(totalSize))}</span></div>
    <ul class="stage-files">
      ${listed.map((file) => `
        <li><span class="stage-file-name">${escapeHtml(file.name.slice(ASSET_PACK_DIR.length + 1))}</span>
          <small>${formatSize(file.size_bytes)}</small>
          <a class="button compact-button" href="${API.jobFileUrl(name, file.name, true)}" download aria-label="${escapeHtml(t("stage.download_file").replace("{name}", file.name))}">${icon("download")}</a></li>`).join("")}
      ${clipCount ? `<li><span class="stage-file-name">clips/</span><small>${t("stage.clip_count").replace("{count}", String(clipCount))}</small></li>` : ""}
    </ul>
    <div class="stage-actions">
      <button class="button" type="button" data-copy-path="${escapeHtml(folderOf(readme.path))}">${icon("copy")}${t("stage.copy_folder")}</button>
      <button class="button" type="button" data-stage-export="jianying" ${busy ? "disabled" : ""}>${busy ? t("stage.exporting") : t("stage.export_again")}</button>
    </div>` : `
    <p>${t("stage.pack_missing")}</p>
    <div class="stage-cta-block">
      <button class="button primary stage-cta" type="button" data-stage-export="jianying" ${busy ? "disabled" : ""}>
        ${busy ? '<span class="spinner" aria-hidden="true"></span>' : icon("download")}<span>${busy ? t("stage.exporting") : t("stage.export_pack")}</span>
      </button>
      <label class="check stage-check"><input type="checkbox" data-stage-include-clips ${ctx.ui.includeClips ? "checked" : ""} /> ${t("stage.include_clips")}</label>
    </div>`;
  return `
    <section class="stage-edit">
      <article class="stage-card stage-handoff">
        <div class="stage-card-head">
          <span class="stage-card-icon s2">${icon("folder")}</span>
          <div>
            <h2>${t("stage.handoff_title")}</h2>
            <p class="muted">${t("stage.handoff_note")}</p>
          </div>
        </div>
        ${packCard}
        <ol class="stage-howto" aria-label="${t("stage.howto_label")}">
          <li><b>1</b><span>${t("stage.howto_1")}</span></li>
          <li><b>2</b><span>${t("stage.howto_2")}</span></li>
          <li><b>3</b><span>${t("stage.howto_3")}</span></li>
        </ol>
        <p class="stage-fine">${t("stage.pack_not_draft")}</p>
        <div class="stage-alt-links">
          <span>${t("stage.also")}</span>
          ${files.has(PREMIERE_MARKER)
            ? `<a href="${API.jobFileUrl(name, PREMIERE_MARKER, true)}" download>${t("stage.premiere_download")}</a>`
            : `<button class="linkish" type="button" data-stage-export="premiere" ${busy ? "disabled" : ""}>${t("stage.premiere_export")}</button>`}
          ${files.has("final.mp4") ? `<span aria-hidden="true">·</span><a href="${API.jobFileUrl(name, "final.mp4", true)}" download>${t("stage.download_rough_mp4")}</a>` : ""}
        </div>
      </article>
      ${finish && !ctx.ui.forceBring ? renderFinishLinkCard(finish) : renderBringBackCard(ctx)}
    </section>`;
}

function renderFinishLinkCard(finish) {
  const state = stateOf(finish);
  return `
    <article class="stage-card stage-bring">
      <div class="stage-card-head">
        <span class="stage-card-icon s3">${icon("phone")}</span>
        <div>
          <h2>${t("stage.finish_exists_title")}</h2>
          <p class="muted">${escapeHtml(basename(finish.source_path))} · ${t(statusLabelKey(finish.status))}</p>
        </div>
      </div>
      <a class="button primary stage-cta" href="#/jobs/${encodeURIComponent(jobName(finish))}">${t(state === "done" ? "stage.open_finish_done" : "stage.open_finish")}</a>
      <p class="stage-fine">${t("stage.finish_again_note")}</p>
      <button class="button compact-button" type="button" data-stage-bring-again>${t("stage.bring_again")}</button>
    </article>`;
}

function renderBringBackCard(ctx) {
  const { ui } = ctx;
  const bring = ui.bring;
  const recordings = Array.isArray(ui.recordings) ? ui.recordings : null;
  const languages = [["", t("stage.language_default")], ["Chinese", t("new.language_chinese")], ["English", t("new.language_english")], ["auto", t("new.language_auto")]];
  return `
    <article class="stage-card stage-bring" data-stage-bring>
      <div class="stage-card-head">
        <span class="stage-card-icon s3">${icon("upload")}</span>
        <div>
          <h2>${t("stage.bring_title")}</h2>
          <p class="muted">${t("stage.bring_note")}</p>
        </div>
      </div>
      <label class="stage-drop ${bring.uploading ? "uploading" : ""}" data-stage-drop>
        <input class="sr-only" type="file" accept="video/*,.mp4,.mov,.mkv,.m4v,.webm" data-stage-file />
        ${icon("upload")}
        <b>${bring.uploading ? t("stage.uploading").replace("{percent}", String(Math.round(bring.progress))) : t("stage.drop_title")}</b>
        <span class="muted">${t("stage.drop_note")}</span>
      </label>
      <div class="stage-bring-alt">
        <label class="stage-field">
          <span>${t("stage.pick_recording")}</span>
          <select data-stage-recording ${recordings ? "" : "disabled"}>
            <option value="">${recordings ? (recordings.length ? t("stage.pick_recording_placeholder") : t("stage.no_recordings")) : t("common.loading")}</option>
            ${(recordings || []).slice(0, 50).map((file) => `<option value="${escapeHtml(file.path)}" ${file.path === bring.path ? "selected" : ""}>${escapeHtml(file.relative_path || basename(file.path))}</option>`).join("")}
          </select>
        </label>
        <label class="stage-field">
          <span>${t("stage.paste_path")}</span>
          <input type="text" spellcheck="false" autocomplete="off" placeholder="D:\\edits\\my-video.mp4" value="${escapeHtml(bring.path)}" data-stage-path />
        </label>
      </div>
      ${bringFileCardHtml(bring)}
      ${bring.error ? `<div class="error">${escapeHtml(bring.error)}</div>` : ""}
      <ul class="stage-plan">
        <li class="yes">${icon("check")}${t("stage.plan_transcribe")}</li>
        <li class="yes">${icon("check")}${t("stage.plan_frame")}</li>
        ${bring.burn ? `<li class="yes">${icon("check")}${t("stage.plan_subtitles")}</li>` : `<li class="no">${icon("x")}${t("stage.plan_no_subtitles")}</li>`}
        <li class="no">${icon("lock")}${t("stage.plan_keep")}</li>
      </ul>
      ${ctx.job.render_choices ? `<div class="stage-finish-choices">
        <label class="stage-field">
          <span>${t("framing.label")}</span>
          <select data-stage-framing aria-describedby="stage-framing-note">${framingOptionsHtml(bring.framing)}</select>
        </label>
        <p class="stage-fine" id="stage-framing-note">${t("framing.note")}</p>
        <label class="check"><input type="checkbox" data-stage-burn aria-describedby="stage-burn-note" ${bring.burn ? "checked" : ""} /> ${t("stage.burn_label")}</label>
        <p class="stage-fine" id="stage-burn-note">${t("stage.burn_note")}</p>
      </div>` : ""}
      <div class="stage-start-row">
        <label class="stage-field inline">
          <span>${t("new.whisper_language")}</span>
          <select data-stage-language>${languages.map(([value, label]) => `<option value="${value}" ${value === bring.language ? "selected" : ""}>${label}</option>`).join("")}</select>
        </label>
        <button class="button primary stage-cta" type="button" data-stage-start-finish ${bring.path && !bring.uploading ? "" : "disabled"}>${icon("phone")}${t("stage.start_finish")}</button>
      </div>
    </article>`;
}

function currentLook(ctx) {
  const subtitles = ctx.health?.settings?.subtitles || {};
  const saved = {
    preset: SUBTITLE_PRESETS.includes(String(subtitles.preset || "").toLowerCase()) ? String(subtitles.preset).toLowerCase() : "classic",
    size: clampNumber(Number(subtitles.vertical_font_size) || 44, ...LOOK_LIMITS.size),
    margin: clampNumber(Math.max(150, Number(subtitles.margin_v) || 150), ...LOOK_LIMITS.margin),
  };
  return { saved, value: ctx.ui.look ? { ...saved, ...ctx.ui.look } : saved };
}

function clampNumber(value, min, max) {
  return Math.min(max, Math.max(min, Number.isFinite(value) ? value : min));
}

/** Settings changes ("env") of a pending look edit, only the values that differ from the saved ones. */
export function lookChanges(saved, value) {
  const env = {};
  if (value.preset !== saved.preset) env.ASS_PRESET = value.preset;
  if (Number(value.size) !== Number(saved.size)) env.ASS_VERTICAL_FONT_SIZE = String(value.size);
  if (Number(value.margin) !== Number(saved.margin)) env.ASS_MARGIN_V = String(value.margin);
  return env;
}

function renderFinishStep(ctx) {
  const { job, files, health } = ctx;
  const name = jobName(job);
  const state = stateOf(job);
  const { saved, value } = currentLook(ctx);
  const dirty = Object.keys(lookChanges(saved, value)).length > 0;
  const plain = job.render_choices?.burn_subtitles === false;  // no subtitles in the picture: the look is not in it either
  const framed = job.render_choices?.framing;  // the framing of this video; older servers know only the default
  const framing = framed || health?.settings?.crop?.vertical_mode;
  const finalUrl = files.has("final.mp4") ? API.jobFileUrl(name, "final.mp4", true) : "";
  const primary = withoutVideo(ctx) ? renderWithoutVideo(ctx) : state === "needs"
    ? `<div class="stage-primary-copy"><b>${t("stage.finish_check_title")}</b><span class="muted">${t(plain ? "stage.finish_check_plain_note" : "stage.finish_check_note")}</span></div>
       <button class="button primary stage-cta" type="button" data-stage-approve>${icon("check")}${t("stage.approve")}</button>`
    : `<div class="stage-primary-copy"><b>${t("stage.finish_ready_title")}</b><span class="muted">${t("stage.finish_ready_note")}</span></div>
       ${finalUrl ? `<a class="button primary stage-cta" href="${finalUrl}" download>${icon("download")}${t("stage.download_final")}</a>` : ""}`;
  return `
    <section class="stage-finish">
      <div class="stage-phone-col">
        <div class="stage-phone" data-stage-media-slot></div>
        <div class="stage-review-entry" data-stage-review-entry></div>
      </div>
      <div class="stage-controls">
        <article class="stage-card stage-primary">${primary}</article>
        <article class="stage-card stage-look" data-stage-look>
          <h3>${t("stage.look_title")}<span class="stage-scope-chip">${t("stage.look_scope_chip")}</span></h3>
          <div class="stage-look-row">
            <span>${t("stage.look_style")}</span>
            <div class="stage-chips" role="radiogroup" aria-label="${t("stage.look_style")}">
              ${SUBTITLE_PRESETS.map((preset) => `<button type="button" role="radio" aria-checked="${value.preset === preset}" class="${value.preset === preset ? "on" : ""}" data-look-preset="${preset}">${t(`stage.preset_${preset}`)}</button>`).join("")}
            </div>
          </div>
          <label class="stage-look-row">
            <span>${t("stage.look_size")}</span>
            <span class="stage-range"><input type="range" min="${LOOK_LIMITS.size[0]}" max="${LOOK_LIMITS.size[1]}" step="2" value="${value.size}" data-look-size /><output>${value.size}</output></span>
          </label>
          <label class="stage-look-row">
            <span>${t("stage.look_position")}</span>
            <span class="stage-range"><input type="range" min="${LOOK_LIMITS.margin[0]}" max="${LOOK_LIMITS.margin[1]}" step="10" value="${value.margin}" data-look-margin /><output>${value.margin}</output></span>
          </label>
          <p class="stage-fine">${t(plain ? "stage.look_plain_note" : "stage.look_scope_note")}</p>
          <div class="stage-actions">
            <button class="button ${dirty ? "primary" : ""}" type="button" data-look-save ${dirty ? "" : "disabled"}>${t("defaults.save")}</button>
            ${dirty ? `<button class="button" type="button" data-look-reset>${t("common.cancel")}</button>` : ""}
            ${plain ? "" : `<button class="button" type="button" data-stage-rerender ${dirty || exportBusy(job) ? "disabled" : ""}>${t("stage.rerender")}</button>`}
          </div>
          ${dirty ? `<p class="stage-fine warn">${t("stage.look_unsaved")}</p>` : ""}
        </article>
        <article class="stage-card stage-framing">
          <h3>${t("stage.framing_title")}</h3>
          <p class="muted">${t("stage.framing_value").replace("{mode}", escapeHtml(t(`stage.framing_mode_${verticalModeKey(framing)}`)))}</p>
          <p class="stage-fine">${t(framed ? "stage.framing_job_note" : "stage.framing_note")}</p>
        </article>
        <article class="stage-card stage-extras">
          <div class="stage-actions">
            <button class="button" type="button" data-stage-open-workspace="review">${t("stage.fix_transcript")}</button>
            <button class="button" type="button" data-stage-open-workspace="enhance">${t("stage.extras")}</button>
          </div>
        </article>
      </div>
    </section>`;
}

/** The framing mode the renderer will use; mirrors `normalized_vertical_mode` in crop.py (blur / pad aliases, else crop). */
export function verticalModeKey(value) {
  const mode = String(value || "").trim().toLowerCase().replace(/-/g, "_");
  if (["blur", "fit_blur", "contain_blur", "background_blur"].includes(mode)) return "blur";
  if (["pad", "fit", "fit_full", "full_frame", "letterbox"].includes(mode)) return "pad";
  return "crop";
}

// ---------- media (kept across re-renders so playback does not restart) ----------

function bringFileCardHtml(bring) {
  if (!bring.path) return "";
  return `<div class="stage-filecard">${icon("film")}<span><b>${escapeHtml(bring.label || basename(bring.path))}</b><small>${escapeHtml(bring.path)}</small></span></div>`;
}

export function stageMediaFile(step, files) {
  if (step === FLOW_FINISH || step === FLOW_ROUGH) {
    // A re-render rewrites final.mp4 but not web_preview.mp4: play the lighter preview only while it is as new as
    // final.mp4, so the player shows what the download holds. The URL carries the file's size and time, so a
    // re-rendered file is fetched again rather than served from the browser cache.
    if (files.has("web_preview.mp4") && !webPreviewIsStale(files)) return "web_preview.mp4";
    if (files.has("final.mp4")) return "final.mp4";
    if (files.has("web_preview.mp4")) return "web_preview.mp4";
  }
  return "";
}

// ---------- Tune drawer (rough cut) ----------

function tuneDrawerHtml(detection) {
  const current = Object.fromEntries(TUNE_FIELDS.map(([env, key, min]) => [env, detection?.[key] ?? TUNE_PRESETS.normal[env] ?? min]));
  return `
    <div class="stage-drawer-layer" data-stage-drawer>
      <div class="stage-drawer-scrim" data-drawer-close></div>
      <aside class="stage-drawer" role="dialog" aria-modal="true" aria-labelledby="stage-drawer-title">
        <header>
          <div>
            <p class="stage-eyebrow">${t("stage.name_1")}</p>
            <h2 id="stage-drawer-title">${t("stage.tune")}</h2>
          </div>
          <button class="button compact-button" type="button" data-drawer-close aria-label="${t("common.close")}" title="${t("common.close")}">${icon("x")}</button>
        </header>
        <div class="stage-drawer-body">
          <section>
            <h3>${t("stage.tune_this_video")}</h3>
            <p class="stage-fine">${t("stage.tune_this_video_note")}</p>
            <label class="check"><input type="checkbox" data-tune-freeze checked /> ${t("new.detect_freeze")}</label>
            <label class="check"><input type="checkbox" data-tune-scenes checked /> ${t("new.detect_scenes")}</label>
            <label class="check"><input type="checkbox" data-tune-scan checked /> ${t("new.source_integrity_scan")}</label>
            <p class="stage-fine">${t("new.detect_freeze_note")}</p>
            <button class="button" type="button" data-tune-rerun>${t("stage.rerun_rough")}</button>
            <p class="stage-fine">${t("stage.rerun_rough_note")}</p>
          </section>
          <section class="stage-defaults">
            <h3>${t("stage.tune_defaults")}<span class="stage-scope-chip">${t("stage.look_scope_chip")}</span></h3>
            <p class="stage-fine">${t("stage.tune_defaults_note")}</p>
            <div class="stage-chips" role="group" aria-label="${t("stage.tune_quick")}">
              ${Object.keys(TUNE_PRESETS).map((preset) => `<button type="button" data-tune-preset="${preset}">${t(`stage.tune_${preset}`)}</button>`).join("")}
            </div>
            ${TUNE_FIELDS.map(([env, , min, max, step, unit]) => `
              <label class="stage-tune-field">
                <span class="stage-tune-top"><b>${escapeHtml(t(`stage.tune_field.${env}`))}</b><output data-tune-output="${env}">${current[env]} ${unit}</output></span>
                <input type="range" min="${min}" max="${max}" step="${step}" value="${current[env]}" data-tune-field="${env}" data-unit="${unit}" />
                <small class="muted">${escapeHtml(t(`stage.tune_help.${env}`))}</small>
              </label>`).join("")}
          </section>
        </div>
        <footer>
          <span class="stage-fine" data-tune-status></span>
          <button class="button" type="button" data-drawer-close>${t("common.close")}</button>
          <button class="button primary" type="button" data-tune-save disabled>${t("defaults.save")}</button>
        </footer>
      </aside>
    </div>`;
}

// ---------- controller ----------

/**
 * Bind the stage actions on the page root. `getContext()` returns the latest render context; `reload(force)`
 * reloads the job; `openWorkspace(tab)` opens the review workspace on a tab.
 */
export function bindStagePath(root, { getContext, reload, rerender: repaintStage, openWorkspace, signal }) {
  let drawer = null;
  let pollTimer = null;
  let uploadController = null;

  const ctx = () => getContext() || {};
  // refresh: reload the job from the server (after an action); repaint: redraw the stage card from UI state.
  const refresh = () => reload(true);
  const repaint = () => (repaintStage ? repaintStage() : reload(true));

  function pollWhileBusy(rounds = 30) {
    clearTimeout(pollTimer);
    if (rounds <= 0 || signal?.aborted) return;
    pollTimer = setTimeout(async () => {
      const result = await reload(true);
      if (exportBusy(result?.job || ctx().job || {})) pollWhileBusy(rounds - 1);
    }, 2000);
  }

  async function runExport(button, target) {
    const { job, files, ui } = ctx();
    if (!job) return;
    const targets = new Set([target]);
    // A forced export with some targets rewrites the manifest with only those: keep what exists already.
    if (files?.has(ASSET_PACK_MARKER)) targets.add("jianying");
    if (files?.has(PREMIERE_MARKER)) targets.add("premiere");
    setButtonLoading(button, true, t("stage.exporting"));
    try {
      await API.generateProjectExport(jobName(job), { targets: [...targets], include_clips: Boolean(ui.includeClips), force: true });
      showToast(t("stage.export_started"), "success");
      await refresh();
      pollWhileBusy();
    } catch (error) {
      showToast(`${t("stage.export_failed")} ${localizedErrorMessage(error)}`, "error");
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  }

  async function rerunStage(button, stage, overrides = {}) {
    const { job } = ctx();
    if (!job || !stage) return;
    setButtonLoading(button, true, t("common.loading"));
    try {
      await API.rerunStage(jobName(job), stage, { ...flowRerunOptions(job), ...overrides });
      showToast(t(overrides.render_video_encoder ? "error_advice.cpu_retry_started" : "job.rerun_started"), "success");
      await refresh();
    } catch (error) {
      showToast(`${t("job.rerun_failed")}${error.message || ""}`, "error");
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  }

  async function restartStep(button, options = {}) {
    const { job, step } = ctx();
    const flow = jobFlow(job);
    if (!flow) return;
    const confirmed = await confirmAction(t(step === FLOW_FINISH ? "stage.restart_finish_confirm" : "stage.restart_rough_confirm"), {
      title: t(step === FLOW_FINISH ? "stage.restart_finish" : "stage.restart_rough"),
      confirmLabel: t(step === FLOW_FINISH ? "stage.restart_finish" : "stage.restart_rough"),
      cancelLabel: t("common.cancel"),
      tone: "primary",
    });
    if (!confirmed) return;
    if (button?.isConnected) setButtonLoading(button, true, t("common.loading"));
    try {
      const payload = flow.stage === FLOW_FINISH
        ? finishPayload(String(job.source_path || ""), {
          flowId: flow.id, parentJob: flow.parent, language: ctx().ui?.bring?.language || "", framing: job.render_choices?.vertical_mode || "",
          burnSubtitles: job.render_choices?.burn_subtitles !== false,
        })
        : roughCutPayload(String(job.source_path || ""), { flowId: flow.id, ...options });
      const next = await API.submitJob({ ...payload, force: true });
      closeDrawer();
      location.hash = `#/jobs/${encodeURIComponent(jobName(next))}${flow.stage === FLOW_FINISH ? "" : "/1"}`;
    } catch (error) {
      showToast(error.message || t("common.error"), "error");
    } finally {
      if (button?.isConnected) setButtonLoading(button, false);
    }
  }

  async function startFinish(button) {
    const { job, ui } = ctx();
    const flow = jobFlow(job);
    const path = String(ui.bring.path || "").trim();
    if (!flow || !path) return;
    setButtonLoading(button, true, t("common.loading"));
    ui.bring.error = "";
    try {
      // After "Bring back another edit" this is a new version, even if it overwrote the finished edit's MP4.
      const next = await API.submitJob(finishPayload(path, {
        flowId: flow.id, parentJob: jobName(job), language: ui.bring.language, framing: ui.bring.framing,
        burnSubtitles: ui.bring.burn, newVersion: Boolean(ui.forceBring),
      }));
      ui.bring = createStageUiState().bring;
      location.hash = `#/jobs/${encodeURIComponent(jobName(next))}`;
    } catch (error) {
      ui.bring.error = error.message || t("common.error");
      repaint();
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  }

  async function takeFile(file) {
    const { ui } = ctx();
    if (!file) return;
    const localPath = typeof file.path === "string" && (/^[A-Za-z]:[\\/]/.test(file.path) || file.path.startsWith("\\\\") || file.path.startsWith("/")) ? file.path : "";
    ui.bring.error = "";
    if (localPath) {
      ui.bring.path = localPath;
      ui.bring.label = file.name;
      repaint();
      return;
    }
    uploadController?.abort();
    uploadController = new AbortController();
    const abort = () => uploadController?.abort();
    signal?.addEventListener("abort", abort, { once: true });
    ui.bring.uploading = true;
    ui.bring.progress = 0;
    repaint();
    let lastPaint = 0;
    try {
      const payload = await API.uploadRecording(file, (percent) => {
        ui.bring.progress = percent;
        const now = Date.now();
        if (now - lastPaint > 250) {
          lastPaint = now;
          const label = root.querySelector("[data-stage-drop] b");
          if (label) label.textContent = t("stage.uploading").replace("{percent}", String(Math.round(percent)));
        }
      }, { signal: uploadController.signal });
      ui.bring.path = payload.path || "";
      ui.bring.label = file.name;
      ui.recordings = null;
    } catch (error) {
      if (!isAbortError(error, uploadController?.signal)) ui.bring.error = `${t("new.upload_failed")}${error.message || ""}`;
    } finally {
      signal?.removeEventListener("abort", abort);
      ui.bring.uploading = false;
      if (!signal?.aborted) repaint();
    }
  }

  async function approve(button) {
    const { job } = ctx();
    setButtonLoading(button, true, t("common.loading"));
    try {
      if (!(await approveJob(jobName(job)))) return;
      showToast(t("stage.approved"), "success");
      await refresh();
    } catch (error) {
      showToast(`${t("job.approve_failed")}${approvalErrorMessage(error)}`, "error");
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  }

  async function saveDefaults(env, button, { title, onSaved } = {}) {
    const entries = Object.entries(env);
    if (!entries.length) return false;
    const confirmed = await confirmAction(`${t("defaults.save_confirm")}\n${entries.map(([key, value]) => `${key} = ${value}`).join("\n")}`, {
      title: title || t("defaults.save_title"),
      confirmLabel: t("defaults.save"),
      cancelLabel: t("common.cancel"),
      tone: "primary",
    });
    if (!confirmed) return false;
    setButtonLoading(button, true, t("common.loading"));
    try {
      await API.updateSettings({ env });
      showToast(t("defaults.saved"), "success");
      onSaved?.();
      return true;
    } catch (error) {
      showToast(`${t("defaults.save_failed")} ${error.message || ""}`, "error");
      return false;
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  }

  // ----- Tune drawer -----

  function openDrawer() {
    closeDrawer();
    const { health } = ctx();
    const host = document.createElement("div");
    host.innerHTML = tuneDrawerHtml(health?.settings?.detection || {});
    drawer = host.firstElementChild;
    document.body.appendChild(drawer);
    const initial = readTune();
    const status = drawer.querySelector("[data-tune-status]");
    const saveButton = drawer.querySelector("[data-tune-save]");
    const refresh = () => {
      const changed = tuneChanges(initial, readTune());
      saveButton.disabled = !Object.keys(changed).length;
      status.textContent = Object.keys(changed).length ? t("stage.tune_unsaved") : "";
    };
    drawer.addEventListener("input", (event) => {
      const field = event.target.closest?.("[data-tune-field]");
      if (!field) return;
      drawer.querySelector(`[data-tune-output="${field.dataset.tuneField}"]`).textContent = `${field.value} ${field.dataset.unit || ""}`;
      refresh();
    });
    drawer.addEventListener("click", async (event) => {
      if (event.target.closest?.("[data-drawer-close]")) {
        closeDrawer();
        return;
      }
      const preset = event.target.closest?.("[data-tune-preset]");
      if (preset) {
        for (const [env, value] of Object.entries(TUNE_PRESETS[preset.dataset.tunePreset] || {})) {
          const input = drawer.querySelector(`[data-tune-field="${env}"]`);
          if (!input) continue;
          input.value = String(value);
          drawer.querySelector(`[data-tune-output="${env}"]`).textContent = `${input.value} ${input.dataset.unit || ""}`;
        }
        refresh();
        return;
      }
      const save = event.target.closest?.("[data-tune-save]");
      if (save) {
        const changed = tuneChanges(initial, readTune());
        const saved = await saveDefaults(changed, save, { title: t("stage.tune_defaults") });
        if (saved) {
          Object.assign(initial, readTune());
          refresh();
          status.textContent = t("stage.tune_saved_hint");
          reload(true);
        }
        return;
      }
      const rerun = event.target.closest?.("[data-tune-rerun]");
      if (rerun) {
        const changed = tuneChanges(initial, readTune());
        if (Object.keys(changed).length) {
          status.textContent = t("stage.tune_save_first");
          return;
        }
        await restartStep(rerun, {
          freeze: Boolean(drawer.querySelector("[data-tune-freeze]")?.checked),
          scenes: Boolean(drawer.querySelector("[data-tune-scenes]")?.checked),
          scan: Boolean(drawer.querySelector("[data-tune-scan]")?.checked),
        });
      }
    });
    drawer.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeDrawer();
    });
    drawer.querySelector("[data-drawer-close]")?.focus?.({ preventScroll: true });
  }

  function readTune() {
    return Object.fromEntries(Array.from(drawer?.querySelectorAll("[data-tune-field]") || []).map((input) => [input.dataset.tuneField, input.value]));
  }

  function closeDrawer() {
    drawer?.remove();
    drawer = null;
  }

  // ----- events -----

  const handleClick = async (event) => {
    const target = event.target;
    const exportButton = target.closest?.("[data-stage-export]");
    if (exportButton) return runExport(exportButton, exportButton.dataset.stageExport);
    const rerun = target.closest?.("[data-stage-rerun]");
    if (rerun) return rerunStage(rerun, rerun.dataset.stageRerun);
    const cpu = target.closest?.("[data-stage-cpu-retry]");
    if (cpu) return rerunStage(cpu, cpu.dataset.stageCpuRetry, { render_video_encoder: "libx264" });
    const restart = target.closest?.("[data-stage-restart]");
    if (restart) return restartStep(restart);
    if (target.closest?.("[data-stage-tune]")) return openDrawer();
    const start = target.closest?.("[data-stage-start-finish]");
    if (start) return startFinish(start);
    const approveButton = target.closest?.("[data-stage-approve]");
    if (approveButton) return approve(approveButton);
    const workspace = target.closest?.("[data-stage-open-workspace]");
    if (workspace) return openWorkspace?.(workspace.dataset.stageOpenWorkspace);
    if (target.closest?.("[data-stage-bring-again]")) {
      const { ui } = ctx();
      ui.forceBring = true;
      return repaint();
    }
    const preset = target.closest?.("[data-look-preset]");
    if (preset) {
      const { ui } = ctx();
      ui.look = { ...(ui.look || {}), preset: preset.dataset.lookPreset };
      return repaint();
    }
    if (target.closest?.("[data-look-reset]")) {
      ctx().ui.look = null;
      return repaint();
    }
    const saveLook = target.closest?.("[data-look-save]");
    if (saveLook) {
      const current = getContext();
      const { saved, value } = currentLook(current);
      const env = lookChanges(saved, value);
      await saveDefaults(env, saveLook, {
        title: t("stage.look_title"),
        onSaved: () => {
          current.ui.look = null;
          current.ui.lookSaved = true;
        },
      });
      // Saved defaults are read back from /health on the next reload.
      return refresh();
    }
    const rerenderButton = target.closest?.("[data-stage-rerender]");
    if (rerenderButton) return rerunStage(rerenderButton, "render_final");
    return undefined;
  };

  const handleInput = (event) => {
    const target = event.target;
    const { ui } = ctx();
    if (!ui) return;
    if (target.matches?.("[data-look-size], [data-look-margin]")) {
      const key = target.matches("[data-look-size]") ? "size" : "margin";
      ui.look = { ...(ui.look || {}), [key]: Number(target.value) };
      const output = target.parentElement?.querySelector("output");
      if (output) output.textContent = target.value;
    }
    if (target.matches?.("[data-stage-path]")) {
      ui.bring.path = target.value.trim().replace(/^["']|["']$/g, "");
      ui.bring.label = "";
      const startButton = root.querySelector("[data-stage-start-finish]");
      if (startButton) startButton.disabled = !ui.bring.path || ui.bring.uploading;
      syncBringPath(ui.bring);
    }
    if (target.matches?.("[data-stage-include-clips]")) ui.includeClips = target.checked;
  };

  const handleChange = (event) => {
    const target = event.target;
    const { ui } = ctx();
    if (!ui) return;
    if (target.matches?.("[data-look-size], [data-look-margin]")) repaint();
    if (target.matches?.("[data-stage-recording]") && target.value) {
      ui.bring.path = target.value;
      ui.bring.label = target.selectedOptions?.[0]?.textContent || "";
      repaint();
    }
    if (target.matches?.("[data-stage-language]")) ui.bring.language = target.value;
    if (target.matches?.("[data-stage-framing]")) ui.bring.framing = target.value;
    if (target.matches?.("[data-stage-burn]")) {
      ui.bring.burn = target.checked;
      repaint();
    }
    if (target.matches?.("[data-stage-file]") && target.files?.[0]) takeFile(target.files[0]);
    // No repaint for [data-stage-path]: its change fires when the field loses focus, which is in the middle of the
    // click on "Make the vertical video"; replacing or moving that button then would lose the click.
  };

  // The pasted path shows its file card and selects a matching recording while it is typed, in place, so the start
  // button keeps its node and position.
  function syncBringPath(bring) {
    const card = root.querySelector("[data-stage-bring]");
    if (!card) return;
    card.querySelector(".stage-filecard")?.remove();
    card.querySelector(".stage-bring-alt")?.insertAdjacentHTML("afterend", bringFileCardHtml(bring));
    const select = card.querySelector("[data-stage-recording]");
    if (select) select.value = Array.from(select.options).some((option) => option.value && option.value === bring.path) ? bring.path : "";
  }

  const handleDrag = (event) => {
    const drop = event.target.closest?.("[data-stage-drop]");
    if (!drop) return;
    event.preventDefault();
    drop.classList.toggle("over", event.type === "dragover" || event.type === "dragenter");
    if (event.type === "drop") {
      drop.classList.remove("over");
      const file = Array.from(event.dataTransfer?.files || [])[0];
      if (file) takeFile(file);
    }
  };

  root.addEventListener("click", handleClick);
  root.addEventListener("input", handleInput);
  root.addEventListener("change", handleChange);
  for (const type of ["dragenter", "dragover", "dragleave", "drop"]) root.addEventListener(type, handleDrag);

  return () => {
    clearTimeout(pollTimer);
    uploadController?.abort();
    closeDrawer();
    root.removeEventListener("click", handleClick);
    root.removeEventListener("input", handleInput);
    root.removeEventListener("change", handleChange);
    for (const type of ["dragenter", "dragover", "dragleave", "drop"]) root.removeEventListener(type, handleDrag);
  };
}

/** Numeric tuning changes, as settings env values, between the values the drawer opened with and now. */
export function tuneChanges(initial, current) {
  const env = {};
  for (const [key, value] of Object.entries(current)) {
    if (Number(value) !== Number(initial[key])) env[key] = String(value);
  }
  return env;
}

/** Load the recordings folder once for the bring-back picker. */
export async function loadStageRecordings(ui, { signal } = {}) {
  if (Array.isArray(ui.recordings) || ui.recordingsLoading) return false;
  ui.recordingsLoading = true;
  try {
    const recordings = await API.getRecordings({ signal });
    ui.recordings = Array.isArray(recordings)
      ? recordings.slice().sort((a, b) => Number(b.modified_at || 0) - Number(a.modified_at || 0))
      : [];
    return true;
  } catch (error) {
    if (!isAbortError(error, signal)) ui.recordings = [];
    return !isAbortError(error, signal);
  } finally {
    ui.recordingsLoading = false;
  }
}
