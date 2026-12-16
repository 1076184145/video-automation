import { API } from "./api.js";
import { FLOW_EDIT, FLOW_FINISH, FLOW_ROUGH, hasAssetPack, stageHref } from "./flow.js";
import { icon } from "./icons.js";
import { t, uiLocale } from "./i18n.js";
import { basename, escapeHtml, fileMap, formatDate, formatShortDate, jobName, progressForJob, statusGroup, statusLabelKey } from "./utils.js";

// Dashboard job-card view layer: pure string builders for job cards, batch
// groups, and bounded card collections. State, polling, and events live in
// dashboard.js; this module only turns job data into HTML.

export const MAX_RENDERED_JOBS = 100;

const PHASE_GROUPS = { needs: "review", failed: "failed", queued: "processing", running: "processing", done: "done" };

/**
 * The status group a card is filed under. A 3-stage video (an entry carrying `__phase`, see dashboard.js) waits
 * for the creator after its rough cut too (export, edit, bring back), so it is grouped by its phase.
 */
export function cardGroup(job) {
  if (job?.__phase) return PHASE_GROUPS[job.__phase.state] || statusGroup(job.status);
  return statusGroup(job?.status);
}

const TRACK_STATES = { queued: "running", running: "running", failed: "failed", needs: "needs", done: "done" };

/** The ①②③ track of a 3-stage video: one chip per step with its state. */
export function renderStageTrack(video) {
  const stateOf = (job) => {
    if (!job) return "locked";
    const group = statusGroup(job.status);
    if (group === "failed") return "failed";
    if (group === "processing") return "running";
    return "done";
  };
  const rough = stateOf(video.rough);
  const roughDone = rough === "done";
  const edit = !roughDone ? "locked" : video.finish ? "done" : "needs";
  const finishJob = video.finish;
  const finishGroup = finishJob ? statusGroup(finishJob.status) : "";
  const finish = !finishJob ? "locked" : finishGroup === "review" ? "needs" : TRACK_STATES[stateOf(finishJob)] || "done";
  const steps = [[FLOW_ROUGH, rough], [FLOW_EDIT, edit], [FLOW_FINISH, finish]];
  return `<span class="stage-track" aria-label="${escapeHtml(steps.map(([step, state]) => `${t(`stage.name_${step}`)}: ${t(`stage.track_${state}`)}`).join(", "))}">${steps
    .map(([step, state]) => `<span class="stage-track-chip s${step} ${state}" aria-hidden="true">${state === "done" ? icon("check") : state === "failed" ? icon("alert") : step}</span>`)
    .join("")}</span>`;
}

const PHASE_ACTIONS = {
  export: "home.phase_export",
  bring_back: "home.phase_bring_back",
  review: "dashboard.action_review",
  fix: "dashboard.action_fix",
  progress: "dashboard.action_progress",
  open: "dashboard.action_view",
};

export function compareJobs(a, b) {
  return String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
}

export function groupedBatches(jobs) {
  const batches = new Map();
  jobs.forEach((job) => {
    const batchId = String(job.batch_id || "").trim();
    if (!batchId) return;
    const batchJobs = batches.get(batchId) || [];
    batchJobs.push(job);
    batches.set(batchId, batchJobs);
  });
  for (const [batchId, batchJobs] of batches) {
    if (batchJobs.length < 2) batches.delete(batchId);
  }
  return batches;
}

export function renderJobCollection(jobs, projectNames = new Map()) {
  const visibleJobs = jobs.slice(0, MAX_RENDERED_JOBS);
  const batches = groupedBatches(visibleJobs);
  const renderedBatches = new Set();
  const entries = [];
  visibleJobs.forEach((job) => {
    const batchId = String(job.batch_id || "").trim();
    const batchJobs = batches.get(batchId);
    if (!batchJobs) {
      entries.push(renderJobCard(job, projectNames));
      return;
    }
    if (renderedBatches.has(batchId)) return;
    renderedBatches.add(batchId);
    entries.push(renderBatch(batchId, batchJobs, projectNames));
  });
  const remainder = jobs.length - visibleJobs.length;
  return `<div class="dashboard-job-groups">${entries.join("")}</div>${remainder > 0 ? `<p class="muted dashboard-window-note">${t("dashboard.window_note").replace("{count}", String(remainder))}</p>` : ""}`;
}

function renderBatch(batchId, jobs, projectNames = new Map()) {
  const ordered = jobs.slice().sort((a, b) => {
    const indexA = normalizedBatchIndex(a.batch_index);
    const indexB = normalizedBatchIndex(b.batch_index);
    return indexA - indexB || compareJobs(a, b);
  });
  const progress = Math.round(ordered.reduce((total, job) => total + progressForJob(job), 0) / ordered.length);
  const counts = new Map();
  ordered.forEach((job) => {
    const group = statusGroup(job.status);
    counts.set(group, (counts.get(group) || 0) + 1);
  });
  const statusSummary = ["review", "failed", "processing", "done"]
    .filter((group) => counts.has(group))
    .map((group) => `${t(`status.${group}`)} ${counts.get(group)}`)
    .join(" · ");
  return `
    <details class="dashboard-batch" data-batch-id="${escapeHtml(batchId)}" data-motion-item data-motion-key="batch:${escapeHtml(batchId)}">
      <summary>
        <span class="dashboard-batch-heading">
          <strong>${t("dashboard.batch_title")}</strong>
          <small>${ordered.length} ${t("dashboard.batch_items")} · ${statusSummary}</small>
        </span>
        <span class="dashboard-batch-progress">
          <span class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${progress}" aria-label="${t("dashboard.progress")}"><span style="width:${progress}%"></span></span>
          <strong>${progress}%</strong>
        </span>
      </summary>
      <div class="grid">${ordered.map((job) => renderJobCard(job, projectNames)).join("")}</div>
    </details>`;
}

function normalizedBatchIndex(value) {
  const index = Number(value);
  return Number.isFinite(index) ? index : Number.MAX_SAFE_INTEGER;
}

export function renderJobCard(job, projectNames = new Map()) {
  const phase = job.__phase || null;
  const group = cardGroup(job);
  const name = jobName(job);
  const sourceName = job.__title || basename(job.source_path);
  const files = fileMap(job);
  const thumb = files.has("thumbnail.jpg") ? API.jobFileUrl(name, "thumbnail.jpg") : "";
  const progress = progressForJob(job);
  const projectName = projectNames.get(job.project_id) || t("projects.unassigned");
  const actionKey = phase
    ? PHASE_ACTIONS[phase.action] || "dashboard.action_view"
    : group === "review"
      ? "dashboard.action_review"
      : group === "failed"
        ? "dashboard.action_fix"
        : group === "done"
          ? "dashboard.action_view"
          : "dashboard.action_progress";
  const href = phase ? stageHref(phase.job, phase.step) : `#/jobs/${encodeURIComponent(name)}`;
  const badgeLabel = phase && phase.state === "needs" && phase.step !== FLOW_FINISH
    ? t(phase.step === FLOW_EDIT || hasAssetPack(job) ? "home.badge_your_edit" : "home.badge_export")
    : t(statusLabelKey(job.status));
  const canDelete = ["done", "failed"].includes(group);
  const deleteControl = canDelete
    ? `
      <button
        class="job-card-delete"
        type="button"
        data-delete-job="${escapeHtml(name)}"
        aria-label="${t("dashboard.delete_job")}"
        title="${t("dashboard.delete_job")}"
      >
        ${icon("trash")}
      </button>`
    : "";
  const created = formatShortDate(job.created_at, uiLocale());
  return `
    <article class="card job-card ${canDelete ? "has-delete" : ""} ${phase ? "is-flow" : ""}" data-motion-item data-motion-key="job:${escapeHtml(name)}">
      <a class="job-card-link" href="${href}">
        <div class="thumb">${thumb ? `<img src="${thumb}" alt="" loading="lazy" />` : icon("film")}</div>
        <div class="job-main">
          <h2 class="job-title" title="${escapeHtml(sourceName || name)}">${escapeHtml(sourceName || name)}</h2>
          <div class="meta">
            ${phase && job.__video ? renderStageTrack(job.__video) : ""}
            <span class="job-project">${escapeHtml(projectName)}</span>
            ${created ? `<time class="job-time" datetime="${escapeHtml(String(job.created_at))}" title="${t("common.created")}: ${escapeHtml(formatDate(job.created_at))}">${escapeHtml(created)}</time>` : ""}
          </div>
        </div>
        <div class="job-state">
          <span class="badge ${group}">${badgeLabel}</span>
          ${group === "processing" ? `
            <div class="job-progress-row">
              <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${progress}" aria-label="${t("dashboard.progress")}"><span style="width:${progress}%"></span></div>
              <strong>${progress}%</strong>
            </div>` : ""}
        </div>
        <span class="job-next-action">${t(actionKey)}${icon("arrow_right")}</span>
      </a>
      ${deleteControl}
    </article>
  `;
}
