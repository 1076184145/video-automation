import { framingOptionsHtml } from "./framing.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { loadingState } from "./ui-states.js";
import { basename, escapeHtml } from "./utils.js";

// New-job wizard view layer: pure HTML builders. State, uploads, profiles
// logic, and event binding live in new-job.js; this module only turns view
// data into markup (the dashboard.js / job-card.js split pattern).

// Pipeline feature checkboxes offered by the wizard, as
// [form field name, i18n key, checked by default]. The controller imports this
// list to read/apply the same options, so it is the single source of truth.
export const NEW_JOB_OPTIONS = [
  ["source_integrity_scan", "new.source_integrity_scan", true],
  ["detect_silence", "new.detect_silence", true],
  ["detect_freeze", "new.detect_freeze", true],
  ["detect_scenes", "new.detect_scenes", true],
  ["plan_crop", "new.plan_crop", true],
  ["render_review", "new.render_review", false],
  ["render_final", "new.render_final", false],
  ["vertical", "new.vertical", false],
  ["burn_subtitles", "new.burn_subtitles", false],
  ["skip_transcribe", "new.skip_transcribe", false]
];

// Built-in profiles shown as one-click choices above the full profile select,
// as [select value, i18n key]. "" is the select's default Custom option; the
// select stays the single source of truth for what is submitted.
export const QUICK_PROFILE_CHOICES = [
  ["douyin", "new.profile_douyin"],
  ["bilibili", "new.profile_bilibili"],
  ["youtube_shorts", "new.profile_youtube_shorts"],
  ["fast", "new.profile_fast"],
  ["", "new.profile_custom"]
];

/** The two ways to make a video: the 3-stage path (rough cut, your edit, vertical finish) or Full Auto. */
export function renderPathChoice(path = "stage") {
  const stage = path !== "auto";
  return `
    <div class="path-choice" id="new-job-path" role="radiogroup" aria-labelledby="new-job-path-label">
      <p class="path-choice-label" id="new-job-path-label">${t("new.path_label")}</p>
      <label class="path-card ${stage ? "on" : ""}">
        <input class="sr-only" type="radio" name="job-path" value="stage" ${stage ? "checked" : ""} />
        <span class="path-card-top"><b>${t("new.path_stage")}</b><span class="badge optional">${t("home.recommended")}</span></span>
        <span class="home-flow-mini" aria-hidden="true"><span class="s1">① ${t("stage.name_1")}</span><span class="arrow">→</span><span class="s2">② ${t("stage.name_2")}</span><span class="arrow">→</span><span class="s3">③ ${t("stage.name_3")}</span></span>
        <small>${t("new.path_stage_note")}</small>
      </label>
      <label class="path-card ${stage ? "" : "on"}">
        <input class="sr-only" type="radio" name="job-path" value="auto" ${stage ? "" : "checked"} />
        <span class="path-card-top"><b>${t("new.path_auto")}</b></span>
        <small>${t("new.path_auto_note")}</small>
      </label>
    </div>
    <div class="rough-options" data-stage-only>
      <p class="muted">${t("new.rough_options_note")}</p>
      <div class="options">
        <label class="check"><input type="checkbox" name="rough_freeze" checked /> ${t("new.detect_freeze")}</label>
        <label class="check"><input type="checkbox" name="rough_scenes" checked /> ${t("new.detect_scenes")}</label>
        <label class="check"><input type="checkbox" name="rough_scan" checked /> ${t("new.source_integrity_scan")}</label>
      </div>
      <p class="muted">${t("new.detect_freeze_note")}</p>
    </div>`;
}

export function renderNewJobForm(disclosures = {}, library = {}, profileOptionsHtml = "", { path = "stage" } = {}) {
  const sourceToolsOpen = disclosures.sourceTools ? " open" : "";
  const processingOptionsOpen = disclosures.processingOptions ? " open" : "";
  const projects = Array.isArray(library.projects) ? library.projects : [];
  const kits = Array.isArray(library.kits) ? library.kits : [];
  return `
    <section class="page-head">
      <div>
        <h1 class="page-title">${t("new.title")}</h1>
        <p class="page-subtitle">${t("new.subtitle")}</p>
      </div>
    </section>
    <form class="panel form" id="new-job-form" data-path="${path === "auto" ? "auto" : "stage"}">
      ${renderWizardRail()}
      <div class="new-job-wizard">
        <section class="wizard-step-card" id="new-step-source">
          <div class="wizard-step-head">
            <span class="wizard-step-index">1</span>
            <div>
              <h2>${t("new.wizard_source_title")}</h2>
              <p>${t("new.wizard_source_note")}</p>
            </div>
          </div>
          <div class="upload-dropzone" id="upload-dropzone" tabindex="0" role="button" aria-label="${t("new.drop_aria")}">
            <div class="upload-icon" aria-hidden="true">${icon("upload")}</div>
            <div>
              <strong>${t("new.drop_title")}</strong>
              <p>${t("new.drop_note")}</p>
            </div>
            <input id="upload-file" type="file" accept="video/*,audio/*,.mp4,.mkv,.mov,.flv,.avi,.m4v,.webm,.mp3,.m4a,.wav" multiple hidden />
          </div>
          <div class="field">
            <label for="source-path">${t("new.source_path")}</label>
            <div class="inline-input source-path-input">
              <input id="source-path" type="text" placeholder="${t("new.placeholder")}" autocomplete="off" />
              <button class="button" id="add-source-to-batch" type="button">${t("new.add_to_batch")}</button>
            </div>
          </div>
          <div class="batch-box" id="batch-box"></div>
          <div class="screen-capture" id="screen-capture" aria-labelledby="screen-capture-title">
            <div class="screen-capture-head">
              <strong id="screen-capture-title">${t("new.screen_title")}</strong>
              <small>${t("new.screen_note")}</small>
            </div>
            <div class="clip-toolbar" role="group" aria-label="${t("new.screen_controls_label")}">
              <label class="check"><input type="checkbox" id="screen-mic" /> ${t("new.screen_mic_label")}</label>
              <button class="button primary" id="screen-start" type="button" aria-controls="screen-status">${t("new.screen_start")}</button>
              <button class="button" id="screen-stop" type="button" aria-controls="screen-status" disabled>${t("new.screen_stop")}</button>
              <button class="button" id="screen-use" type="button" aria-controls="screen-status" disabled>${t("new.screen_use")}</button>
              <button class="button compact-button danger" id="screen-discard" type="button" aria-controls="screen-status" disabled>${t("new.screen_discard")}</button>
            </div>
            <p class="notice screen-capture-status" id="screen-status" role="status" aria-live="polite">${t("new.screen_idle")}</p>
            <div class="clip-toolbar" id="screen-recovery" role="group" aria-label="${t("new.screen_recovery_label")}" hidden>
              <button class="button primary" id="screen-retry" type="button" aria-controls="screen-status">${t("new.screen_retry")}</button>
              <button class="button" id="screen-download" type="button">${t("new.screen_download")}</button>
            </div>
          </div>
          <details class="new-job-disclosure source-tools" id="new-job-source-tools"${sourceToolsOpen}>
            <summary>
              <span>
                <strong>${t("new.more_sources_title")}</strong>
                <small>${t("new.more_sources_note")}</small>
              </span>
              <span class="disclosure-chevron" aria-hidden="true">${icon("chevron_down")}</span>
            </summary>
            <div class="new-job-disclosure-body">
              <div class="recording-picker" id="recording-picker">
                ${loadingState(t("common.loading"))}
              </div>
            </div>
          </details>
        </section>
        <section class="wizard-step-card" id="new-step-goal">
          <div class="wizard-step-head">
            <span class="wizard-step-index">2</span>
            <div>
              <h2>${t("new.wizard_goal_title")}</h2>
              <p>${t("new.wizard_goal_note")}</p>
            </div>
          </div>
          ${renderPathChoice(path)}
          <div class="auto-only" data-auto-only>
          <fieldset class="profile-choices">
            <legend>${t("new.profile_quick_label")}</legend>
            <div class="profile-choice-row">${QUICK_PROFILE_CHOICES.map(([value, key]) => `
              <label class="profile-choice"><input class="sr-only" type="radio" name="profile-choice" value="${value}"${value === "" ? " checked" : ""} /><span>${t(key)}</span></label>`).join("")}
            </div>
          </fieldset>
          </div>
          <div class="form-row library-context-fields">
            <div class="field">
              <label for="project-id">${t("new.project")}</label>
              <select id="project-id">
                <option value="">${t("new.project_none")}</option>
                ${projects.map((project) => `<option value="${escapeHtml(project.id)}" data-default-kit="${escapeHtml(project.default_kit_id || "")}">${escapeHtml(project.name)}</option>`).join("")}
              </select>
            </div>
            <div class="field">
              <label for="creator-kit-id">${t("new.creator_kit")}</label>
              <select id="creator-kit-id">
                <option value="">${t("new.creator_kit_auto")}</option>
                ${kits.map((kit) => `<option value="${escapeHtml(kit.id)}">${escapeHtml(kit.name)} · ${escapeHtml(kit.aspect || "—")}</option>`).join("")}
              </select>
            </div>
          </div>
          <div class="auto-only" data-auto-only>
          <div class="form-row">
            <div class="field">
              <label for="workflow-profile">${t("new.profile")}</label>
              <select id="workflow-profile">
                ${profileOptionsHtml}
              </select>
            </div>
            <div class="field">
              <label for="whisper-language">${t("new.whisper_language")}</label>
              <select id="whisper-language">
                <option value="Chinese">${t("new.language_chinese")}</option>
                <option value="English">${t("new.language_english")}</option>
                <option value="auto">${t("new.language_auto")}</option>
              </select>
            </div>
          </div>
          <div class="field" id="framing-field" hidden>
            <label for="vertical-mode">${t("framing.label")}</label>
            <select id="vertical-mode" aria-describedby="vertical-mode-note">${framingOptionsHtml()}</select>
            <small class="muted" id="vertical-mode-note">${t("framing.note")}</small>
          </div>
          <details class="new-job-disclosure processing-options" id="new-job-processing-options"${processingOptionsOpen}>
            <summary>
              <span>
                <strong>${t("new.advanced_options_title")}</strong>
                <small>${t("new.advanced_options_note")}</small>
              </span>
              <span class="disclosure-chevron" aria-hidden="true">${icon("chevron_down")}</span>
            </summary>
            <div class="new-job-disclosure-body">
              <div class="profile-actions">
                <button class="button compact-button" id="save-current-profile" type="button">${t("new.profile_save")}</button>
                <button class="button compact-button danger" id="delete-current-profile" type="button">${t("new.profile_delete")}</button>
              </div>
              <div class="field">
                <label>${t("new.wizard_options_title")}</label>
                <div class="options">${NEW_JOB_OPTIONS.map(([name, key, checked]) => `
                  <label class="check"><input type="checkbox" name="${name}" ${checked ? "checked" : ""} /> ${t(key)}</label>
                `).join("")}</div>
              </div>
              <div class="notice feature-hint">
                <strong>${t("cover.title")}</strong>
                <p>${t("new.cover_hint")}</p>
              </div>
            </div>
          </details>
          </div>
        </section>
        <section class="wizard-step-card wizard-step-run" id="new-step-run">
          <div class="wizard-step-head">
            <span class="wizard-step-index">3</span>
            <div>
              <h2>${t("new.wizard_run_title")}</h2>
              <p>${t("new.wizard_run_note")}</p>
            </div>
          </div>
          <div class="wizard-summary-grid" id="new-job-summary"></div>
        </section>
      </div>
      <div class="new-job-run-bar">
        <div id="form-error"></div>
        <button class="button primary" type="submit">${t("new.start")}</button>
      </div>
    </form>
  `;
}

export function renderWizardRail() {
  const steps = [
    ["new-step-source", "1", "new.wizard_source_title"],
    ["new-step-goal", "2", "new.wizard_goal_title"],
    ["new-step-run", "3", "new.wizard_run_title"]
  ];
  return `
    <nav class="wizard-rail" aria-label="${t("new.wizard_nav")}">
      ${steps.map(([id, number, key], index) => `
        <button class="wizard-rail-item ${index === 0 ? "active" : ""}" type="button" data-wizard-target="${id}">
          <span>${number}</span>
          <strong>${t(key)}</strong>
        </button>
      `).join("")}
    </nav>
  `;
}

export function summaryCard(label, value) {
  return `
    <div class="wizard-summary-card">
      <span>${label}</span>
      <strong>${escapeHtml(value)}</strong>
    </div>
  `;
}

export function uploadProgressHtml(filename, percent) {
  const rounded = Math.round(percent);
  return `
    <div class="upload-progress-head">
      <span>${t("new.uploading")} ${escapeHtml(filename)}</span>
      <strong>${rounded}%</strong>
    </div>
    <div class="progress upload-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${rounded}" aria-label="${t("new.upload_progress")}">
      <span style="width:${rounded}%"></span>
    </div>
  `;
}

export function updateUploadProgress(container, filename, percent) {
  if (!container) return;
  const rounded = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
  // Reuse the notice: replacing it on each progress event restarts ui-enter.
  if (!container.querySelector("[data-upload-progress-notice]")) {
    container.innerHTML = `<div class="notice" data-upload-progress-notice data-motion-seen="1">${uploadProgressHtml(filename, rounded)}</div>`;
  }
  const label = container.querySelector(".upload-progress-head span");
  const value = container.querySelector(".upload-progress-head strong");
  const bar = container.querySelector('[role="progressbar"]');
  const fill = container.querySelector(".upload-progress > span");
  const text = `${t("new.uploading")} ${filename}`;
  if (label.textContent !== text) label.textContent = text;
  if (value.textContent !== `${rounded}%`) value.textContent = `${rounded}%`;
  bar.setAttribute("aria-valuenow", String(rounded));
  fill.style.width = `${rounded}%`;
}

/** Batch box contents; returns "" when the batch is empty. */
export function batchListHtml(paths, limit) {
  if (!paths.length) return "";
  return `
    <div class="batch-head">
      <strong>${t("new.batch_selected")} (${paths.length})</strong>
      <small>${t("new.batch_limit_hint").replace("{count}", String(limit))}</small>
      <button class="button compact-button" id="clear-batch" type="button">${t("new.batch_clear")}</button>
    </div>
    <div class="batch-list">
      ${paths.map((path) => `
        <div class="batch-item" data-motion-item data-motion-key="batch-path:${escapeHtml(path)}">
          <span>${escapeHtml(basename(path))}</span>
          <button class="batch-remove-button" type="button" data-remove-batch="${escapeHtml(path)}" aria-label="${t("new.batch_remove")}" title="${t("new.batch_remove")}">${icon("x")}</button>
        </div>
      `).join("")}
    </div>
  `;
}

export function recordingListHtml(recordings, showAll) {
  const visible = showAll ? recordings : recordings.slice(0, 12);
  return `
    <div class="recording-head">${t("new.pick_recording")}
      <button class="button compact-button" id="select-all-recordings" type="button">${t("new.select_all_recordings")} (${recordings.length})</button>
    </div>
    <p id="recording-selection-message" role="status" aria-live="polite"></p>
    <div class="clip-toolbar">
      <label class="check"><input type="checkbox" id="select-recordings-for-delete" />${t("new.delete_select_all")}</label>
      <button class="button compact-button danger" id="delete-selected-recordings" type="button" disabled>${t("new.delete_selected")} (0)</button>
    </div>
    <div class="recording-list">
      ${visible.map((file) => `
        <div class="recording-entry">
        <input type="checkbox" data-recording-selection="${escapeHtml(file.relative_path || file.name || "")}" aria-label="${escapeHtml(t("new.delete_select_file") + ': ' + (file.relative_path || file.name || ""))}" />
        <button class="recording-item" type="button" data-path="${escapeHtml(file.path)}" data-motion-item>
          <span>${escapeHtml(file.relative_path || basename(file.path))}</span>
          <small>${formatBytes(file.size_bytes)}</small>
        </button>
        <button class="button compact-button danger" type="button" data-delete-recording="${escapeHtml(file.relative_path || file.name || "")}" title="${t("new.delete_recording")}" aria-label="${escapeHtml(t("new.delete_recording") + ': ' + (file.relative_path || file.name || ""))}">${icon("x")}</button>
        </div>
      `).join("")}
      ${!showAll && recordings.length > visible.length ? `<button class="button" id="show-all-recordings" type="button">${t("new.show_all_recordings")} (${recordings.length})</button>` : ""}
    </div>
  `;
}

// Binary (1024-based) sizes, labelled with IEC units to match the Health page.
export function formatBytes(value) {
  const bytes = Number(value) || 0;
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024 / 1024).toFixed(1)} GiB`;
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MiB`;
  return `${Math.round(bytes / 1024)} KiB`;
}
