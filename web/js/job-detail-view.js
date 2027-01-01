import { API } from "./api.js";
import { renderCovers } from "./cover-panel.js";
import { renderClips } from "./clip-editor.js";
import { renderDownloadsSection } from "./download-section.js";
import { renderJobDetailTabs } from "./detail-tabs.js";
import { sameMediaResource } from "./session-auth.js";
import { syncCutAuditionAudio } from "./cut-audition.js";
import { renderCutEvidence } from "./cut-evidence.js";
import { renderTimelineLegend, setPreviewOrientation } from "./detail-layout.js";
import { llmConfigurationStatus, renderEnhancements } from "./enhancement-panel.js";
import { errorHintHtml } from "./error-hints.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { animateContentRefresh } from "./motion.js";
import {
  renderFailedTask,
  renderJobActions,
  renderJobError,
  renderReviewActions,
  renderReviewBar,
  renderSourceWarning,
} from "./job-actions.js";
import { renderJobPhases, renderLiveProgress, renderStage, updateLiveStatus } from "./job-status.js";
import { renderTranscript, syncKeptTranscript } from "./transcript-editor.js";
import { renderRevisionHistory } from "./revision-history.js";
import {
  STAGES,
  basename,
  earlierPlanFiles,
  escapeHtml,
  formatDate,
  formatTime,
  statusGroup,
  statusLabelKey,
  webPreviewIsStale,
} from "./utils.js";

// Why Downloads lists files apart: the clips say most, then the video, then the text they were made from.
export function earlierFilesNote(job) {
  const reasons = new Set([...earlierPlanFiles(job).values()].map((file) => file.earlier_reason || "cut_plan_empty"));
  if (reasons.has("cut_plan_empty")) return "download.earlier_note";
  if (reasons.has("render_invalid")) return "download.earlier_invalid_note";
  return reasons.has("render_outdated") ? "download.earlier_video_note" : "download.earlier_text_note";
}

// The job page. Every job keeps the same mount points; a 3-stage job (`staged`) shows the Stage Path card
// (#section-stage, stage-path.js) on top and keeps this review workspace below it in a collapsible.
export function renderJobDetailShell({ staged = false } = {}) {
  const progress = '<section class="panel live-progress" id="section-progress"></section>';
  const workspace = renderWorkspace(staged ? "" : progress);
  return `
    <div id="section-stage" class="stage-path"></div>
    <div id="section-head"></div>
    ${staged ? `
      ${progress}
      <details class="stage-review" id="stage-workspace" data-stage-workspace>
        <summary class="stage-review-summary">
          <span class="stage-review-icon" aria-hidden="true">${icon("film")}</span>
          <span class="stage-review-text"><b data-stage-workspace-title></b><small data-stage-workspace-note></small></span>
          <span class="stage-review-chevron" aria-hidden="true">${icon("chevron_down")}</span>
        </summary>
        <div class="stage-review-body">${workspace}</div>
      </details>` : workspace}
  `;
}

function renderWorkspace(progress) {
  return `
    <div id="section-review"></div>
    <div class="review-action-sticky" id="section-review-bar"></div>
    <div id="section-source-warning"></div>
    <div id="section-failure"></div>
    ${progress}
    ${renderJobDetailTabs()}
    <div class="job-workspace">
      <div
        class="job-workspace-panel"
        id="job-workspace-review"
        role="tabpanel"
        aria-labelledby="job-workspace-tab-review"
        data-job-workspace-panel="review"
      >
        <section class="panel">
          <h2>${t("job.preview")}</h2>
          <div id="section-preview"></div>
          <div class="preview-location" data-preview-location hidden>
            <div class="preview-clock">
              <span>${t("preview_map.output")} <strong data-preview-output-position>—</strong></span>
              <span>${t("preview_map.source")} <strong data-preview-source-position>—</strong></span>
              <span data-preview-occurrence></span>
            </div>
            <p class="muted" data-preview-map-status hidden></p>
            <form class="preview-location-form" data-preview-source-form hidden>
              <label>${t("preview_map.source_seconds")} <input type="number" min="0" step="0.001" required inputmode="decimal" data-preview-source-input></label>
              <button type="submit" class="button compact-button">${t("preview_map.find")}</button>
            </form>
            <div class="preview-occurrences" data-preview-source-results aria-live="polite"></div>
          </div>
        </section>
        <section class="panel timeline-wrap">
          <div class="section-head compact">
            <h2>${t("job.timeline")}</h2>
            <div class="timeline-controls">
              <span id="timeline-window" class="timeline-window"></span>
              <button class="button compact-button" id="timeline-reset" type="button">${t("timeline.reset")}</button>
            </div>
          </div>
          ${renderTimelineLegend()}
          <canvas class="timeline" role="img" aria-label="${t("timeline.aria")}"></canvas>
        </section>
        <section class="panel cut-evidence-panel" aria-labelledby="cut-evidence-title">
          <h2 id="cut-evidence-title">${t("cut_evidence.title")}</h2>
          <div class="cut-audition-controls">
            <button type="button" class="button compact-button" data-cut-audition-stop disabled>${t("cut_audition.stop")}</button>
            <span class="muted" role="status" data-cut-audition-status></span>
          </div>
          <audio preload="none" data-cut-audition-audio></audio>
          <div id="section-cut-evidence"></div>
        </section>
        <section class="detail-grid resizable" id="detail-split">
          <div class="panel">
            <h2>${t("job.transcript")}</h2>
            <div id="section-transcript"></div>
          </div>
          <button class="detail-resizer" id="detail-resizer" type="button" aria-label="${t("layout.resize_panels")}" title="${t("layout.resize_panels")}"></button>
          <div class="panel" id="clip-workspace">
            <h2>${t("job.clips")}</h2>
            <div id="section-clips"></div>
          </div>
        </section>
      </div>
      <div
        class="job-workspace-panel"
        id="job-workspace-enhance"
        role="tabpanel"
        aria-labelledby="job-workspace-tab-enhance"
        data-job-workspace-panel="enhance"
        hidden
      >
        <section class="panel cover-panel">
          <div id="section-covers"><div class="loading">${t("common.loading")}</div></div>
        </section>
        <section class="panel enhancements-panel">
          <h2>${t("enhance.title")}</h2>
          <div id="section-enhancements"><div class="loading">${t("common.loading")}</div></div>
        </section>
      </div>
      <div
        class="job-workspace-panel"
        id="job-workspace-export"
        role="tabpanel"
        aria-labelledby="job-workspace-tab-export"
        data-job-workspace-panel="export"
        hidden
      >
        <section class="panel">
          <h2>${t("job.downloads")}</h2>
          <div class="downloads" id="section-downloads"></div>
        </section>
      </div>
      <div
        class="job-workspace-panel"
        id="job-workspace-advanced"
        role="tabpanel"
        aria-labelledby="job-workspace-tab-advanced"
        data-job-workspace-panel="advanced"
        hidden
      >
        <div id="section-actions"></div>
        <section class="panel performance-panel">
          <h2>${t("job.performance")}</h2>
          <div id="section-stage-timings"></div>
        </section>
        <section class="panel revision-panel">
          <h2>${t("revisions.title")}</h2>
          <div id="section-revisions"></div>
        </section>
        <section class="panel pipeline-panel">
          <details class="debug-details">
            <summary>${t("job.pipeline_debug")}</summary>
            <div class="pipeline" id="section-pipeline"></div>
          </details>
        </section>
        <section class="panel" id="section-meta"></section>
      </div>
    </div>
  `;
}

export function selectPreviewName(files) {
  if (files.has("web_preview.mp4")) {
    if (!webPreviewIsStale(files)) return "web_preview.mp4";
    // Rerendered since the preview was made: play the newer source the preview would be made from.
    return files.has("final.mp4") ? "final.mp4" : "review.mp4";
  }
  if (files.has("review.mp4")) return "review.mp4";
  if (files.has("final.mp4")) return "final.mp4";
  return "";
}

export function normalizeJobDetailPayload(payload = {}) {
  return {
    ...payload,
    manifest: objectOrEmpty(payload.manifest),
    cuts: objectOrEmpty(payload.cuts),
    transcript: objectOrEmpty(payload.transcript),
    stageTimings: objectOrEmpty(payload.stageTimings),
    revisions: Array.isArray(payload.revisions) ? payload.revisions : [],
  };
}

function objectOrEmpty(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

export function updateJobDetailView(
  job,
  files,
  payload,
  {
    isEditingClips = false,
    isEditingTranscript = false,
    bindPreview,
    previewSpans = [],
    cutRows = null,
    staged = false,
  } = {},
) {
  payload = normalizeJobDetailPayload(payload);
  const { manifest = {}, cuts = {}, transcript = {} } = payload;
  const safeHtml = (id, html) => {
    const el = document.getElementById(id);
    if (el && el.innerHTML !== html) {
      el.innerHTML = html;
      animateContentRefresh(el);
    }
  };
  const safeRenderHtml = (id, render) => {
    try {
      safeHtml(id, render());
    } catch (error) {
      console.error(`Render failed for ${id}`, error);
      safeHtml(id, `<div class="error">${errorHintHtml(error.message || String(error))}</div>`);
    }
  };

  // A 3-stage job's title, status and steps are in the Stage Path header (#section-stage).
  safeHtml("section-head", staged ? "" : `
    <section class="page-head">
      <div>
        <p class="page-subtitle"><a href="#/">${t("nav.home")}</a> / ${t("job.detail")}</p>
        <h1 class="page-title">${escapeHtml(manifest.source_name || basename(job.source_path))}</h1>
      </div>
      <span class="badge ${statusGroup(job.status)}">${t(statusLabelKey(job.status))}</span>
    </section>
    ${renderJobPhases(job, files)}
  `);

  safeHtml("section-review", job.status === "needs_review" ? renderReviewActions(payload.quality) : "");
  safeHtml("section-review-bar", job.status === "needs_review" ? renderReviewBar() : "");
  safeHtml("section-source-warning", renderSourceWarning(payload.corrupt));
  safeHtml("section-actions", renderJobActions());
  safeHtml("section-progress", renderLiveProgress(job));
  safeRenderHtml("section-stage-timings", () => renderStageTimings(payload.stageTimings));
  safeRenderHtml("section-revisions", () => renderRevisionHistory(payload.revisions));
  safeHtml("section-pipeline", STAGES.map((stage) => renderStage(stage, job, files)).join(""));

  const preview = selectPreviewName(files);
  const previewFile = preview ? files.get(preview) : null;
  const previewVersion = previewFile ? `${previewFile.size_bytes || 0}-${previewFile.modified_at_ns || previewFile.modified_at || 0}` : "";
  const previewUrl = preview ? API.jobFileUrl(basename(job.job_dir), preview, false, previewVersion) : "";

  const previewContainer = document.getElementById("section-preview");
  if (previewContainer) {
    try {
      if (!preview) {
        if (previewContainer.innerHTML !== `<div class="empty">${t("job.no_preview")}</div>`) {
          previewContainer.innerHTML = `<div class="empty">${t("job.no_preview")}</div>`;
        }
      } else {
        let video = previewContainer.querySelector("video");
        if (!video) {
          previewContainer.innerHTML = `
            <div class="custom-video-player" data-video-player>
              <video class="video-preview" src="${previewUrl}" controls preload="metadata"></video>
            </div>
            <p class="preview-source">${t("job.playing_file")}: ${escapeHtml(preview)}</p>
          `;
          video = previewContainer.querySelector("video");
          setPreviewOrientation(video);
          bindPreview?.(video);
        } else if (!sameMediaResource(video.getAttribute("src"), previewUrl)) {
          video.setAttribute("src", previewUrl);
          video.load();
          setPreviewOrientation(video);
          bindPreview?.(video);
        } else {
          setPreviewOrientation(video);
          bindPreview?.(video);
        }
        const sourceLabel = previewContainer.querySelector(".preview-source");
        if (sourceLabel) sourceLabel.textContent = `${t("job.playing_file")}: ${preview}`;
      }
    } catch (error) {
      console.error("Render failed for section-preview", error);
      previewContainer.innerHTML = `<div class="error">${errorHintHtml(error.message || String(error))}</div>`;
    }
  }

  const auditionAudio = document.querySelector("[data-cut-audition-audio]");
  const flac = files.get("audio_hq.flac");
  const wav = files.get("audio.wav");
  const auditionFile = flac?.size_bytes > 0 && auditionAudio?.canPlayType("audio/flac")
    ? flac
    : wav?.size_bytes > 0 ? wav : null;
  const auditionUrl = auditionFile
    ? API.jobFileUrl(basename(job.job_dir), auditionFile.name, false,
        `${auditionFile.size_bytes}-${auditionFile.modified_at || 0}`)
    : "";
  if (auditionAudio) {
    const auditionStatus = document.querySelector("[data-cut-audition-status]");
    const changed = !sameMediaResource(auditionAudio.getAttribute("src") || "", auditionUrl);
    syncCutAuditionAudio(auditionAudio, auditionUrl, {
      expectedDuration: Number(manifest.duration_seconds || cuts.duration_seconds),
      checkDuration: auditionFile?.name === "audio.wav",
    });
    if (auditionStatus && !auditionUrl) {
      auditionStatus.textContent = t("cut_audition.unavailable");
    } else if (auditionStatus && changed) {
      auditionStatus.textContent = "";
    }
  }
  safeRenderHtml("section-cut-evidence", () => renderCutEvidence(payload, {
    auditionAvailable: Boolean(auditionUrl),
    previewSpans: cutRows ? previewSpans : [],
    stalePreview: previewSpans.length > 0 && cutRows === null,
  }));

  if (!isEditingTranscript) {
    safeRenderHtml("section-transcript", () => renderTranscript(transcript, payload.transcriptError, payload.earlierEdit));
  }

  if (!isEditingClips) {
    safeRenderHtml("section-clips", () => renderClips(cuts, payload.feedback, llmConfigurationStatus(payload.health?.settings || {})));
  }
  syncKeptTranscript(document);

  safeRenderHtml("section-covers", () => renderCovers(basename(job.job_dir), files, payload.cover, manifest, cuts, transcript, payload.health, payload.speechRemoved));
  safeRenderHtml("section-enhancements", () => renderEnhancements(basename(job.job_dir), files, { ...payload, job }));
  safeRenderHtml("section-downloads", () => renderDownloadsSection(
    basename(job.job_dir), files, earlierPlanFiles(job),
    earlierFilesNote(job),
  ));

  // Why the job or its last task failed. A one-step job shows it above the tabs, whichever tab is open; a 3-stage
  // job shows it in its Stage Path card (stage-path.js), so here it stays with the details in Advanced.
  const failure = job.error ? renderJobError(job) : renderFailedTask(job);
  safeHtml("section-failure", staged ? "" : failure);
  safeHtml("section-meta", `
    <div class="meta">${t("common.created")}: ${escapeHtml(formatDate(job.created_at))} · ${t("common.duration")}: ${formatTime(manifest.duration_seconds || cuts.duration_seconds || 0)}</div>
    ${staged ? failure : ""}
  `);

  updateLiveStatus(job);
}

export function renderStageTimings(stageTimings) {
  const rows = Array.isArray(stageTimings?.stages)
    ? stageTimings.stages
        .filter((item) => item?.status === "complete" && Number.isFinite(Number(item.duration_seconds)))
        .sort((a, b) => Number(b.duration_seconds) - Number(a.duration_seconds))
        .slice(0, 6)
    : [];
  if (!rows.length) {
    return `<div class="empty">${t("job.performance_empty")}</div>`;
  }
  const total = Number(stageTimings.total_duration_seconds);
  const totalHtml = Number.isFinite(total) && total > 0
    ? `<span>${t("job.performance_total")}: <strong>${formatTime(total)}</strong></span>`
    : "";
  const timingBreakdown = (item) => {
    const wait = Number(item.resource_wait_seconds);
    const execution = Number(item.execution_seconds);
    if (!Number.isFinite(wait) && !Number.isFinite(execution)) return "";
    const parts = [];
    if (Number.isFinite(wait)) parts.push(`${t("job.performance_wait")} ${formatTime(wait)}`);
    if (Number.isFinite(execution)) parts.push(`${t("job.performance_execution")} ${formatTime(execution)}`);
    return `<small class="stage-timing-breakdown">${parts.join(" · ")}</small>`;
  };
  return `
    <div class="stage-timings">
      <div class="stage-timings-head">
        <p class="muted">${t("job.performance_note")}</p>
        ${totalHtml}
      </div>
      <div class="stage-timing-list">
        ${rows.map((item) => `
          <div class="stage-timing-row" data-motion-item data-motion-key="stage-timing:${escapeHtml(item.stage)}">
            <span>${escapeHtml(t(`stage.${item.stage}`))}</span>
            <span class="stage-timing-values">
              <strong>${formatTime(item.duration_seconds)}</strong>
              ${timingBreakdown(item)}
            </span>
          </div>
        `).join("")}
      </div>
    </div>
  `;
}
