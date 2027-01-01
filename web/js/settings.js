import { API, isAbortError } from "./api.js";
import { bindDiagnostics, diagnosticsCard } from "./diagnostics.js";
import { confirmAction } from "./confirm-dialog.js";
import { t } from "./i18n.js";
import {
  settingDisplayValue,
  settingEnvLabel,
  settingKeyLabel,
  settingOptionLabel,
  settingRecommendation,
  webToolPathLocked,
} from "./settings-schema.js";
import { errorState, loadingState } from "./ui-states.js";
import { showToast } from "./toast.js";
import { escapeHtml } from "./utils.js";

const groups = [
  ["directories", "settings.directories"],
  ["paths", "settings.paths"],
  ["whisper", "settings.whisper"],
  ["detection", "settings.detection"],
  ["subtitles", "settings.subtitles"],
  ["exports", "settings.exports"],
  ["crop", "settings.crop"],
  ["optional_modules", "settings.optional_modules"],
  ["covers", "settings.covers"],
  ["api", "settings.api"]
];

const SETTINGS_OPEN_GROUPS_KEY = "videoAutomationOpenSettingsGroupsV2";

/**
 * Settings tabs (#/settings/rough|finish|ai|system): each shows some of the editable groups. All groups stay in
 * one form, so a change made on one tab is still saved from another; search looks across every tab.
 */
export const SETTINGS_TABS = {
  rough: ["settings.edit_detection"],
  finish: ["settings.edit_whisper", "settings.edit_subtitles", "settings.edit_exports"],
  ai: ["settings.edit_ai"],
  system: ["settings.edit_paths", "settings.edit_modules"],
};

export function settingsTabFromRoute(routeValue) {
  const tab = Array.isArray(routeValue) ? routeValue[1] : "";
  return Object.hasOwn(SETTINGS_TABS, tab || "") ? tab : "rough";
}

/** Unsaved edits, kept while the user moves between tabs (each tab is its own route render). Secrets are not kept. */
let settingsDraft = {};

const editableGroups = [
  {
    title: "settings.edit_paths",
    note: "settings.edit_paths_note",
    fields: [
      { env: "INPUT_RECORDINGS_DIR", path: ["directories", "input_recordings"] },
      { env: "JOBS_DIR", path: ["directories", "job_outputs"] },
      { env: "LOGS_DIR", path: ["directories", "logs"] },
      { env: "FFMPEG_PATH", path: ["paths", "ffmpeg"] },
      { env: "FFPROBE_PATH", path: ["paths", "ffprobe"] },
      { env: "AUDIOWAVEFORM_PATH", path: ["paths", "audiowaveform"] },
      { env: "WHISPER_BIN", path: ["paths", "whisper"] },
      { env: "DEMUCS_PATH", path: ["paths", "demucs"] },
    ]
  },
  {
    title: "settings.edit_whisper",
    fields: [
      { env: "WHISPER_BACKEND", path: ["whisper", "backend"], type: "select", options: ["faster-whisper", "cli"] },
      { env: "WHISPER_MODEL", path: ["whisper", "model"] },
      { env: "WHISPER_MODEL_FALLBACKS", path: ["whisper", "model_fallbacks"] },
      { env: "WHISPER_LANGUAGE", path: ["whisper", "language"], type: "select", options: ["auto", "zh", "en", "ja", "ko"] },
      { env: "FASTER_WHISPER_DEVICE", path: ["whisper", "faster_whisper_device"], type: "select", options: ["cuda", "cpu", "auto"] },
      { env: "FASTER_WHISPER_COMPUTE_TYPE", path: ["whisper", "faster_whisper_compute_type"], type: "select", options: ["int8_float16", "float16", "int8", "float32"] },
      { env: "FASTER_WHISPER_BATCH_SIZE", path: ["whisper", "faster_whisper_batch_size"], type: "number", min: 1, step: 1 },
      { env: "WHISPER_WORD_TIMESTAMPS", path: ["whisper", "word_timestamps"], type: "checkbox" },
      { env: "WHISPER_VAD_FILTER", path: ["whisper", "vad_filter"], type: "checkbox" },
      { env: "WHISPER_INITIAL_PROMPT", path: ["whisper", "initial_prompt"] },
      { env: "TRANSCRIBE_AUDIO_FILTER", path: ["whisper", "transcribe_audio_filter"] }
    ]
  },
  {
    title: "settings.edit_detection",
    fields: [
      { env: "SILENCE_THRESHOLD_DB", path: ["detection", "silence_threshold_db"], type: "number", step: 0.5 },
      { env: "SILENCE_MIN_LENGTH_SECONDS", path: ["detection", "silence_min_length"], type: "number", min: 0, step: 0.1 },
      { env: "SILENCE_MIN_GAP_SECONDS", path: ["detection", "silence_min_gap"], type: "number", min: 0, step: 0.1 },
      { env: "CUT_MIN_CLIP_SECONDS", path: ["detection", "cut_min_clip_seconds"], type: "number", min: 0, step: 0.1 },
      { env: "CUT_MERGE_GAP_SECONDS", path: ["detection", "cut_merge_gap_seconds"], type: "number", min: 0, step: 0.1 },
      { env: "CLIP_REFINEMENT_ENABLED", path: ["detection", "clip_refinement_enabled"], type: "checkbox" },
      { env: "CLIP_REFINEMENT_MAX_ATTEMPTS", path: ["detection", "clip_refinement_max_attempts"], type: "number", min: 1, step: 1 },
      { env: "CLIP_REFINEMENT_TIME_BUDGET_SECONDS", path: ["detection", "clip_refinement_time_budget_seconds"], type: "number", min: 0.05, step: 0.05 },
      { env: "CLIP_REFINEMENT_BOUNDARY_TOLERANCE_SECONDS", path: ["detection", "clip_refinement_boundary_tolerance_seconds"], type: "number", min: 0, step: 0.01 },
      { env: "CLIP_REFINEMENT_MAX_SHIFT_SECONDS", path: ["detection", "clip_refinement_max_shift_seconds"], type: "number", min: 0, step: 0.05 },
      { env: "SCENE_THRESHOLD", path: ["detection", "scene_threshold"], type: "number", min: 0, max: 1, step: 0.05 },
      { env: "SOURCE_INTEGRITY_SCAN_ENABLED", path: ["detection", "source_integrity_scan_enabled"], type: "checkbox" }
    ]
  },
  {
    title: "settings.edit_subtitles",
    fields: [
      { env: "ASS_PRESET", path: ["subtitles", "preset"] },
      { env: "ASS_FONT_NAME", path: ["subtitles", "font_name"] },
      { env: "ASS_FONT_SIZE", path: ["subtitles", "font_size"], type: "number", min: 8, step: 1 },
      { env: "ASS_VERTICAL_FONT_SIZE", path: ["subtitles", "vertical_font_size"], type: "number", min: 0, step: 1 },
      { env: "ASS_MAX_LINES", path: ["subtitles", "max_lines"], type: "number", min: 1, step: 1 },
      { env: "ASS_MARGIN_V", path: ["subtitles", "margin_v"], type: "number", min: 0, step: 1 },
      { env: "ASS_OUTLINE", path: ["subtitles", "outline"], type: "number", min: 0, step: 0.5 },
      { env: "ASS_SHADOW", path: ["subtitles", "shadow"], type: "number", min: 0, step: 0.5 },
      { env: "SUBTITLE_MIN_DURATION_SECONDS", path: ["subtitles", "min_duration_seconds"], type: "number", min: 0, step: 0.1 },
      { env: "SUBTITLE_CENSOR_REPLACEMENT", path: ["subtitles", "censor_replacement"] }
    ]
  },
  {
    title: "settings.edit_exports",
    fields: [
      { env: "RENDER_VIDEO_ENCODER", path: ["exports", "render_video_encoder"], type: "select", options: ["libx264", "h264_nvenc"] },
      { env: "RENDER_OUTPUT_FPS", path: ["exports", "render_output_fps"], type: "number", min: 0, step: 1 },
      { env: "RENDER_X264_PRESET", path: ["exports", "render_x264_preset"], type: "select", options: ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"] },
      { env: "RENDER_X264_CRF", path: ["exports", "render_x264_crf"], type: "number", min: 0, max: 35, step: 1 },
      { env: "RENDER_NVENC_CQ", path: ["exports", "render_nvenc_cq"], type: "number", min: 1, step: 1 },
      { env: "RENDER_NVENC_PREVIEW_CQ", path: ["exports", "render_nvenc_preview_cq"], type: "number", min: 1, step: 1 },
      { env: "WEB_PREVIEW_ENABLED", path: ["exports", "web_preview_enabled"], type: "checkbox" },
      { env: "WEB_PREVIEW_MAX_WIDTH", path: ["exports", "web_preview_max_width"], type: "number", min: 320, step: 1 },
      { env: "WEB_PREVIEW_MAX_HEIGHT", path: ["exports", "web_preview_max_height"], type: "number", min: 320, step: 1 },
      { env: "WEB_PREVIEW_FPS", path: ["exports", "web_preview_fps"], type: "number", min: 1, step: 1 },
      { env: "WEB_PREVIEW_VIDEO_BITRATE", path: ["exports", "web_preview_video_bitrate"] },
      { env: "BGM_VOLUME", path: ["exports", "bgm_volume"], type: "number", min: 0, step: 0.01 },
      { env: "SOURCE_AUDIO_VOLUME", path: ["exports", "source_audio_volume"], type: "number", min: 0, step: 0.01 }
    ]
  },
  {
    title: "settings.edit_ai",
    note: "settings.edit_ai_note",
    fields: [
      { env: "LLM_PROVIDER", path: ["optional_modules", "llm_provider"], type: "select", options: ["local", "openai", "openai-compatible", "google"] },
      { env: "LLM_MODEL", path: ["optional_modules", "llm_model"], placeholder: "settings.placeholder.llm_model" },
      { env: "LOCAL_MODELS_DIR", path: ["optional_modules", "local_models_dir"] },
      { env: "LOCAL_LLM_SERVER_PATH", path: ["optional_modules", "local_llm_server_path"] },
      { env: "LOCAL_LLM_MODEL_PATH", path: ["optional_modules", "local_llm_model_path"] },
      { env: "LOCAL_LLM_BASE_URL", path: ["optional_modules", "local_llm_base_url"] },
      { env: "LOCAL_LLM_CONTEXT_SIZE", path: ["optional_modules", "local_llm_context_size"], type: "number", min: 4096, step: 1024 },
      { env: "LOCAL_LLM_GPU_LAYERS", path: ["optional_modules", "local_llm_gpu_layers"], type: "number", min: 0, step: 1 },
      { env: "LOCAL_LLM_THREADS", path: ["optional_modules", "local_llm_threads"], type: "number", min: 1, step: 1 },
      { env: "LOCAL_LLM_STARTUP_TIMEOUT_SECONDS", path: ["optional_modules", "local_llm_startup_timeout_seconds"], type: "number", min: 1, step: 1 },
      { env: "LOCAL_LLM_REQUEST_TIMEOUT_SECONDS", path: ["optional_modules", "local_llm_request_timeout_seconds"], type: "number", min: 1, step: 1 },
      { env: "COVER_PROVIDER", path: ["covers", "provider"], type: "select", options: ["local", "openai", "openai-compatible", "openrouter", "google", "disabled"] },
      { env: "COVER_BASE_URL", path: ["covers", "base_url"] },
      { env: "COVER_MODEL", path: ["covers", "model"] },
      { env: "LOCAL_COVER_MODEL_PATH", path: ["covers", "local_model_path"] },
      { env: "LOCAL_COVER_DEVICE", path: ["covers", "local_device"] },
      { env: "LOCAL_COVER_QUANTIZATION", path: ["covers", "local_quantization"], type: "select", options: ["nf4", "int8", "none"] },
      { env: "LOCAL_COVER_MAX_SIDE", path: ["covers", "local_max_side"], type: "number", min: 512, step: 64 },
      { env: "LOCAL_COVER_STEPS", path: ["covers", "local_steps"], type: "number", min: 1, step: 1 },
      { env: "LOCAL_COVER_GUIDANCE_SCALE", path: ["covers", "local_guidance_scale"], type: "number", min: 0, step: 0.1 },
      { env: "LOCAL_COVER_SEED", path: ["covers", "local_seed"], type: "number", min: 0, step: 1 },
      { env: "LOCAL_COVER_MAX_SEQUENCE_LENGTH", path: ["covers", "local_max_sequence_length"], type: "number", min: 64, step: 64 },
      { env: "COVER_COUNT", path: ["covers", "count"], type: "number", min: 1, max: 5, step: 1 },
      { env: "COVER_QUALITY", path: ["covers", "quality"], type: "select", options: ["low", "medium", "high", "auto"] },
      { env: "COVER_OUTPUT_FORMAT", path: ["covers", "output_format"], type: "select", options: ["jpeg", "png", "webp"] },
      { env: "COVER_API_KEY", secret: true, configuredPath: ["covers", "cover_api_key_configured"] },
      { env: "OPENAI_API_KEY", secret: true, configuredPath: ["covers", "openai_api_key_configured"] },
      { env: "GOOGLE_API_KEY", secret: true, configuredPath: ["optional_modules", "google_api_key_configured"] },
      { env: "GOOGLE_BASE_URL", path: ["optional_modules", "google_base_url"] },
      { env: "COVER_HTTP_REFERER", path: ["covers", "http_referer"] },
      { env: "COVER_APP_TITLE", path: ["covers", "app_title"] }
    ]
  },
  {
    title: "settings.edit_modules",
    fields: [
      { env: "API_BATCH_LIMIT", path: ["api", "batch_limit"], type: "number", min: 1, step: 1 },
      { env: "RECORDING_UPLOAD_MAX_BYTES", path: ["api", "recording_upload_max_bytes"], type: "number", min: 0, step: 1048576 },
      { env: "NATIVE_WAVEFORM_ENABLED", path: ["optional_modules", "native_waveform_enabled"], type: "checkbox" },
      { env: "NATIVE_CUTS_ENABLED", path: ["optional_modules", "native_cuts_enabled"], type: "checkbox" },
      { env: "HIGH_QUALITY_AUDIO_ENABLED", path: ["optional_modules", "high_quality_audio_enabled"], type: "checkbox" }
    ]
  }
];

export async function renderSettings(routeValue = "", { signal } = {}) {
  const message = normalizeSettingsMessage(routeValue);
  const tab = settingsTabFromRoute(routeValue);
  const app = document.getElementById("app");
  let disposed = false;
  let loadVersion = 0;
  let latestPreferences = { event_count: 0, clip_feedback: {}, subtitle_replacements: {}, platforms: {} };
  const isActive = () => !disposed && !signal?.aborted;
  const loadingTimer = setTimeout(() => {
    if (isActive()) app.innerHTML = loadingState(t("common.loading"));
  }, 150);

  const context = {
    tab,
    isActive,
    render(payload, nextMessage = "") {
      if (isActive()) renderSettingsPage(payload, nextMessage, latestPreferences, context);
    },
    refresh,
  };

  async function refresh(nextMessage = "") {
    const version = ++loadVersion;
    try {
      const [payload, preferences] = await Promise.all([
        API.getHealth({ signal }),
        API.getPreferences({ signal }).catch((error) => {
          if (isAbortError(error, signal)) throw error;
          return latestPreferences;
        }),
      ]);
      if (!isActive() || version !== loadVersion) return;
      latestPreferences = preferences;
      clearTimeout(loadingTimer);
      context.render(payload, nextMessage);
    } catch (error) {
      clearTimeout(loadingTimer);
      if (!isActive() || version !== loadVersion || isAbortError(error, signal)) return;
      app.innerHTML = errorState(`${t("common.error")} ${error.message}`, { retryLabel: t("common.retry") });
      app.querySelector("[data-retry]")?.addEventListener("click", () => refresh());
    }
  }

  await refresh(message);
  return () => {
    disposed = true;
    loadVersion += 1;
    clearTimeout(loadingTimer);
  };
}

export function normalizeSettingsMessage(value) {
  return typeof value === "string" ? value : "";
}

function renderSettingsPage(payload, message = "", preferences = {}, context = {}) {
  const settings = payload.settings || {};
  const checks = payload.checks || [];
  const security = payload.security || {};
  const recommendedUpdates = recommendedSettingsUpdates(editableGroups, settings, checks, security);
  const recommendedCount = Object.keys(recommendedUpdates).length;
  const tab = context.tab || "rough";
  const app = document.getElementById("app");
  app.innerHTML = `
    <section class="page-head">
      <div>
        <h1 class="page-title">${t(`settings.tab_${tab}`)}</h1>
        <p class="page-subtitle">${t(`settings.tab_${tab}_note`)}</p>
      </div>
    </section>
    ${renderCredentialMigration(payload.security || {})}
    <form class="panel settings-editor" id="settings-editor" data-settings-tab="${tab}" novalidate>
      <div class="panel-head">
        <div>
          <h2>${t("settings.edit_title")}</h2>
          <p>${t("settings.defaults_scope")}</p>
        </div>
        <button class="button primary" type="submit" id="save-settings">${t("settings.save")}</button>
      </div>
      <div class="settings-search">
        <label class="sr-only" for="settings-search">${t("settings.search_label")}</label>
        <input id="settings-search" type="search" autocomplete="off" placeholder="${escapeHtml(t("settings.search_placeholder"))}">
        <span class="muted" id="settings-search-status" aria-live="polite"></span>
      </div>
      <div id="settings-message" class="${message ? "notice" : "settings-message"}">${message ? escapeHtml(message) : ""}</div>
      <section class="settings-quick-setup" ${recommendedCount || tab === "system" ? "" : "hidden"}>
        <div>
          <h3>${t("settings.quick_title")}</h3>
          <p>${recommendedCount
            ? t("settings.quick_note").replace("{count}", String(recommendedCount))
            : t("settings.quick_ready")}</p>
        </div>
        <button class="button" id="apply-settings-recommendations" type="button" ${recommendedCount ? "" : "disabled"}>
          ${t("settings.quick_apply").replace("{count}", String(recommendedCount))}
        </button>
      </section>
      <div class="settings-edit-grid">
        ${editableGroups.map((group, index) => renderEditableGroup(group, settings, checks, index, security)).join("")}
      </div>
      <p class="muted settings-search-empty" id="settings-search-empty" hidden>${t("settings.search_empty")}</p>
      <div class="settings-save-bar" id="settings-save-bar" hidden>
        <span id="settings-unsaved-count"></span>
        <button class="button" type="button" id="discard-settings">${t("settings.discard")}</button>
        <button class="button primary" type="submit">${t("settings.save")}</button>
      </div>
    </form>
    ${tab === "system" ? `${renderLocalPreferences(preferences)}${renderSettingsSnapshot(settings, checks)}` : ""}
    ${diagnosticsCard()}
  `;
  bindDiagnostics(app.querySelector("#diagnostics"));
  bindSettingsEditor(context);
  bindCredentialMigration(context);
  bindLocalPreferences(context);
}

export function renderCredentialMigration(security = {}) {
  const keys = Array.isArray(security.legacy_secret_keys) ? security.legacy_secret_keys : [];
  if (!keys.length) return "";
  return `
    <section class="panel settings-security-warning">
      <div>
        <h2>${t("settings.secret_migration_title")}</h2>
        <p>${t("settings.secret_migration_note")}</p>
        <code>${escapeHtml(keys.join(", "))}</code>
      </div>
      <button class="button primary" id="migrate-settings-secrets" type="button">${t("settings.secret_migration_button")}</button>
    </section>`;
}

function bindCredentialMigration(context) {
  const button = document.getElementById("migrate-settings-secrets");
  if (!button) return;
  button.addEventListener("click", async () => {
    setButtonLoading(button, true);
    try {
      const payload = await API.migrateSettingsSecrets();
      if (!context.isActive?.()) return;
      context.render?.(payload, t("settings.secret_migration_done"));
    } catch (error) {
      if (!context.isActive?.()) return;
      const preserved = Boolean(error?.payload?.error?.plaintext_preserved);
      showToast(
        preserved
          ? t("settings.secret_migration_failed_preserved")
          : `${t("settings.secret_migration_failed")} ${error.message}`,
        "error",
      );
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  });
}

export const editableGroupsForTest = editableGroups;

export function renderLocalPreferences(preferences = {}) {
  const clips = preferences.clip_feedback || {};
  const replacements = Object.keys(preferences.subtitle_replacements || {}).length;
  const platforms = Object.entries(preferences.platforms || {});
  return `
    <section class="panel local-preferences">
      <div class="panel-head">
        <div>
          <h2>${t("preferences.title")}</h2>
          <p>${t("preferences.note")}</p>
        </div>
        <a class="button" href="#/health">${t("nav.health")}</a>
      </div>
      <div class="preference-stats">
        <span>${t("preferences.events")}: <strong>${Number(preferences.event_count || 0)}</strong></span>
        <span>${t("preferences.accepted")}: <strong>${Number(clips.accepted || 0)}</strong></span>
        <span>${t("preferences.rejected")}: <strong>${Number(clips.rejected || 0)}</strong></span>
        <span>${t("preferences.replacements")}: <strong>${replacements}</strong></span>
      </div>
      ${platforms.length ? `<p>${t("preferences.platforms")}: ${platforms.map(([name, count]) => `${escapeHtml(name)} (${Number(count)})`).join(" · ")}</p>` : ""}
      <div class="toolbar">
        <button class="button" type="button" data-preferences-action="export">${t("preferences.export")}</button>
        <button class="button danger" type="button" data-preferences-action="clear">${t("preferences.clear")}</button>
      </div>
    </section>`;
}

function bindLocalPreferences(context) {
  const panel = document.querySelector(".local-preferences");
  if (!panel) return;
  panel.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-preferences-action]");
    if (!button) return;
    if (button.dataset.preferencesAction === "clear") {
      const confirmed = await confirmAction(t("preferences.clear_confirm"), {
        title: t("preferences.clear"),
        confirmLabel: t("preferences.clear"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed) return;
    }
    setButtonLoading(button, true);
    try {
      if (button.dataset.preferencesAction === "clear") {
        await API.clearPreferences();
        if (!context.isActive?.()) return;
        await context.refresh?.(t("preferences.cleared"));
        return;
      }
      const payload = await API.exportPreferences();
      if (!context.isActive?.()) return;
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = "video-automation-preferences.json";
        link.click();
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch (error) {
      if (context.isActive?.()) showToast(`${t("common.error")} ${error.message}`, "error");
    } finally {
      if (button.isConnected) setButtonLoading(button, false);
    }
  });
}

export function renderEditableGroup(group, settings, checks, index = 0, security = {}) {
  const savedOpenGroups = readOpenSettingsGroups();
  const open = savedOpenGroups.has(group.title);
  return `<details class="settings-edit-group" data-settings-group="${escapeHtml(group.title)}"${open ? " open" : ""}>
    <summary class="settings-edit-summary">
      <span>
        <strong>${t(group.title)}</strong>
        <small>${formatItemCount(group.fields.length)}</small>
      </span>
      <span class="settings-disclosure" aria-hidden="true"></span>
    </summary>
    <div class="settings-edit-body">
      ${group.note ? `<p class="settings-edit-note">${t(group.note)}</p>` : ""}
      ${group.fields.map((field) => renderEditableField(field, settings, checks, security)).join("")}
    </div>
  </details>`;
}

function renderEditableField(field, settings, checks, security) {
  const toolPathLocked = webToolPathLocked(field.env, security);
  const value = field.secret ? "" : settingValue(settings, field.path);
  const configured = field.configuredPath ? Boolean(settingValue(settings, field.configuredPath)) : false;
  const recommendationGroup = field.path?.[0] || field.configuredPath?.[0] || "";
  const recommendationKey = field.path?.[1] || field.configuredPath?.[1] || field.env.toLowerCase();
  const recommendation = settingRecommendation({
    env: field.env,
    group: recommendationGroup,
    key: recommendationKey,
    value: field.secret ? configured : value,
    checks,
    unused: settings.unused,
  });
  const original = field.type === "checkbox" ? String(Boolean(value)) : String(value ?? "");
  const recommended = recommendation.recommended;
  const recommendedAttribute = !toolPathLocked && !field.secret && recommended != null && !recommendation.matches
    ? ` data-recommended="${escapeHtml(JSON.stringify(recommended))}"`
    : "";
  const common = `data-env="${escapeHtml(field.env)}" data-original="${escapeHtml(original)}"${field.secret ? " data-secret=\"1\"" : ""}${recommendedAttribute}`;
  const backend = String(settingValue(settings, ["whisper", "backend"]) || "");
  const fieldLabel = field.env === "WHISPER_MODEL" && backend.startsWith("funasr")
    ? t("settings.key.whisper_fallback_model")
    : settingEnvLabel(field.env);
  const label = `<span class="settings-edit-label"><span>${escapeHtml(fieldLabel)}</span><small>${escapeHtml(field.env)}</small></span>`;
  const recommendationHtml = toolPathLocked
    ? `<p class="muted settings-edit-note">${escapeHtml(t("settings.web_tool_path_read_only"))}</p>`
    : renderRecommendation(recommendation)
      + (field.env === "COVER_BASE_URL" ? renderCoverDestination(settings, checks) : "")
      + (["COVER_BASE_URL", "GOOGLE_BASE_URL", "COVER_PROVIDER"].includes(field.env)
        ? `<p class="muted settings-edit-note">${escapeHtml(t("settings.secret_route_change_hint"))}</p>` : "");
  if (field.type === "checkbox") {
    return `<label class="settings-edit-field checkbox-field">
      ${label}
      <input type="checkbox" ${common} ${value ? "checked" : ""}>
      ${recommendationHtml}
    </label>`;
  }
  if (field.type === "select") {
    const options = field.options.includes(String(value)) || !String(value)
      ? field.options
      : [String(value), ...field.options];
    return `<label class="settings-edit-field">
      ${label}
      <select ${common}>
        ${options.map((option) => `<option value="${escapeHtml(option)}" ${String(option) === String(value) ? "selected" : ""}>${escapeHtml(settingOptionLabel(field.env, option))}</option>`).join("")}
      </select>
      ${recommendationHtml}
    </label>`;
  }
  const type = field.secret ? "password" : field.type === "number" ? "number" : "text";
  const placeholder = field.secret
    ? (configured ? t("settings.secret_keep") : t("settings.secret_empty"))
    : field.placeholder
      ? t(field.placeholder)
      : "";
  if (field.secret) {
    return `<div class="settings-edit-field">
      <label>
        ${label}
        <input ${common} type="password" autocomplete="new-password" value="" placeholder="${escapeHtml(placeholder)}">
      </label>
      ${configured ? `<button class="button danger" type="button" data-clear-secret="${escapeHtml(field.env)}">${escapeHtml(t("settings.secret_clear"))}</button>` : ""}
      ${recommendationHtml}
    </div>`;
  }
  return `<label class="settings-edit-field">
    ${label}
    <input ${common}${toolPathLocked ? ' readonly data-tool-path-locked="1"' : ""} type="${type}"${field.secret ? ' autocomplete="new-password"' : ""} value="${escapeHtml(value)}" placeholder="${escapeHtml(placeholder)}"${field.min !== undefined ? ` min="${field.min}"` : ""}${field.max !== undefined ? ` max="${field.max}"` : ""}${field.step !== undefined ? ` step="${field.step}"` : ""}>
    ${recommendationHtml}
  </label>`;
}

/** Shows the tab's groups, or with a query every field (on any tab) whose label, key or hint contains it. */
export function filterSettingsGroups(form, tab, query = "") {
  const needle = String(query || "").trim().toLowerCase();
  const tabGroups = new Set(SETTINGS_TABS[tab] || []);
  const saved = readOpenSettingsGroups();
  form.dataset.searching = needle ? "1" : "";
  let matches = 0;
  for (const group of form.querySelectorAll("[data-settings-group]")) {
    const title = group.dataset.settingsGroup;
    const fields = [...group.querySelectorAll(".settings-edit-field")];
    if (!needle) {
      fields.forEach((field) => { field.hidden = false; });
      group.hidden = !tabGroups.has(title);
      const open = saved.has(title) || (tabGroups.size === 1 && tabGroups.has(title));
      if (group.open !== open) group.open = open;
      continue;
    }
    let groupMatches = 0;
    for (const field of fields) {
      const env = field.querySelector("[data-env]")?.dataset.env || "";
      const hit = `${field.textContent} ${env}`.toLowerCase().includes(needle);
      field.hidden = !hit;
      if (hit) groupMatches += 1;
    }
    group.hidden = !groupMatches;
    if (groupMatches && !group.open) group.open = true;
    matches += groupMatches;
  }
  return matches;
}

/** Puts back edits made on another tab, as long as the saved value they started from has not changed since. */
function restoreSettingsDraft(form) {
  for (const input of form.querySelectorAll("[data-env]")) {
    const draft = settingsDraft[input.dataset.env];
    if (!draft || input.dataset.toolPathLocked === "1" || input.dataset.secret === "1" || draft.original !== (input.dataset.original ?? "")) continue;
    if (input.type === "checkbox") input.checked = draft.value === "true";
    else input.value = draft.value;
  }
}

function rememberSettingsDraft(form) {
  const draft = {};
  for (const input of form.querySelectorAll("[data-env]")) {
    if (input.dataset.toolPathLocked === "1" || input.dataset.secret === "1") continue;
    const value = settingsControlValue(input);
    const original = input.dataset.original ?? "";
    if (value !== original) draft[input.dataset.env] = { value, original };
  }
  settingsDraft = draft;
}

export async function confirmedSecretClearRequest(key, confirm = confirmAction) {
  if (!["COVER_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY"].includes(key)) return null;
  const accepted = await confirm(t("settings.secret_clear_confirm").replace("{key}", key), {
    title: t("settings.secret_clear"), confirmLabel: t("settings.secret_clear"), cancelLabel: t("common.cancel"),
  });
  return accepted ? { env: { [key]: "" }, clear_secret: key } : null;
}

function bindSettingsEditor(context) {
  const form = document.getElementById("settings-editor");
  const message = document.getElementById("settings-message");
  const saveButton = document.getElementById("save-settings");
  const applyRecommendations = document.getElementById("apply-settings-recommendations");
  const search = document.getElementById("settings-search");
  const searchStatus = document.getElementById("settings-search-status");
  const searchEmpty = document.getElementById("settings-search-empty");
  const saveBar = document.getElementById("settings-save-bar");
  const unsavedCount = document.getElementById("settings-unsaved-count");
  const tab = context.tab || form?.dataset.settingsTab || "rough";
  if (!form) return;
  restoreSettingsDraft(form);
  filterSettingsGroups(form, tab, "");
  bindSettingsDisclosure(form);
  const updateSaveBar = () => {
    const count = Object.keys(collectUpdates(form)).length;
    saveBar.hidden = count === 0;
    unsavedCount.textContent = t("settings.unsaved").replace("{count}", String(count));
  };
  updateSaveBar();
  const handleEdit = (event) => {
    if (event.target === search) return;
    rememberSettingsDraft(form);
    updateSaveBar();
  };
  form.addEventListener("input", handleEdit);
  form.addEventListener("change", handleEdit);
  search?.addEventListener("input", () => {
    const query = search.value;
    const matches = filterSettingsGroups(form, tab, query);
    searchStatus.textContent = query.trim() ? t("settings.search_results").replace("{count}", String(matches)) : "";
    searchEmpty.hidden = !query.trim() || matches > 0;
  });
  search?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") event.preventDefault();
    if (event.key === "Escape" && search.value) {
      search.value = "";
      search.dispatchEvent(new Event("input"));
    }
  });
  document.getElementById("discard-settings")?.addEventListener("click", () => {
    for (const input of form.querySelectorAll("[data-env]")) {
      const original = input.dataset.original ?? "";
      if (input.type === "checkbox") input.checked = original === "true";
      else input.value = input.dataset.secret === "1" ? "" : original;
    }
    settingsDraft = {};
    updateSaveBar();
    setSettingsMessage(message, t("settings.discarded"));
  });
  applyRecommendations?.addEventListener("click", () => {
    let applied = 0;
    for (const input of form?.querySelectorAll("[data-recommended]") || []) {
      if (input.dataset.toolPathLocked === "1") continue;
      let recommended;
      try {
        recommended = JSON.parse(input.dataset.recommended);
      } catch {
        continue;
      }
      if (input.type === "checkbox") input.checked = Boolean(recommended);
      else input.value = String(recommended ?? "");
      input.dispatchEvent(new Event("change", { bubbles: true }));
      applied += 1;
    }
    setSettingsMessage(
      message,
      t("settings.quick_applied").replace("{count}", String(applied)),
    );
    applyRecommendations.disabled = true;
  });
  for (const button of form.querySelectorAll("[data-clear-secret]")) {
    button.addEventListener("click", async () => {
      const request = await confirmedSecretClearRequest(button.dataset.clearSecret);
      if (!request) return;
      rememberSettingsDraft(form);
      setButtonLoading(button, true);
      try {
        const payload = await API.updateSettings(request);
        context.render?.(payload, t("settings.secret_cleared"));
      } catch (error) {
        if (context.isActive?.()) setSettingsMessage(message, `${t("settings.save_failed")} ${error.message}`, true);
      } finally {
        if (button.isConnected) setButtonLoading(button, false);
      }
    });
  }
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const invalid = firstInvalidChangedSettingsControl(form.querySelectorAll("[data-env]"));
    if (invalid) {
      const group = invalid.closest?.("[data-settings-group]");
      if (group) {
        group.hidden = false;
        group.open = true;
      }
      const field = invalid.closest?.(".settings-edit-field");
      if (field) field.hidden = false;
      requestAnimationFrame(() => {
        invalid.focus?.({ preventScroll: false });
        invalid.reportValidity?.();
      });
      return;
    }
    const updates = collectUpdates(form);
    if (!Object.keys(updates).length) {
      setSettingsMessage(message, t("settings.no_changes"));
      return;
    }
    setButtonLoading(saveButton, true);
    try {
      const payload = await API.updateSettings({ env: updates });
      settingsDraft = {};
      context.render?.(payload, t("settings.saved"));
    } catch (error) {
      if (context.isActive?.()) setSettingsMessage(message, `${t("settings.save_failed")} ${error.message}`, true);
    } finally {
      if (saveButton?.isConnected) setButtonLoading(saveButton, false);
    }
  });
}

function bindSettingsDisclosure(form) {
  form?.querySelectorAll("[data-settings-group]").forEach((details) => {
    details.addEventListener("toggle", () => {
      // Search opens every group with a match; that is not the user's choice, so it is not remembered.
      if (form.dataset.searching === "1") return;
      const open = [...form.querySelectorAll("[data-settings-group][open]")]
        .map((item) => item.dataset.settingsGroup)
        .filter(Boolean);
      try {
        localStorage.setItem(SETTINGS_OPEN_GROUPS_KEY, JSON.stringify(open));
      } catch {
        // Persisting disclosure state is optional.
      }
    });
  });
}

function collectUpdates(form) {
  const updates = {};
  for (const input of form.querySelectorAll("[data-env]")) {
    if (input.dataset.toolPathLocked === "1") continue;
    const env = input.dataset.env;
    const isSecret = input.dataset.secret === "1";
    const value = settingsControlValue(input);
    if (isSecret && !value) continue;
    const original = input.dataset.original ?? "";
    if (String(value) !== original) {
      updates[env] = value;
    }
  }
  return updates;
}

export function firstInvalidChangedSettingsControl(controls) {
  for (const input of controls || []) {
    if (input.dataset?.toolPathLocked === "1") continue;
    const value = settingsControlValue(input);
    const isSecret = input.dataset?.secret === "1";
    if (isSecret && !value) continue;
    if (String(value) === String(input.dataset?.original ?? "")) continue;
    if (typeof input.checkValidity === "function" && !input.checkValidity()) return input;
  }
  return null;
}

function settingsControlValue(input) {
  if (input.type === "checkbox") return input.checked ? "true" : "false";
  return String(input.value ?? "").trim();
}

function setSettingsMessage(target, text, error = false) {
  if (!target) return;
  target.className = text ? `notice${error ? " warning" : ""}` : "settings-message";
  target.textContent = text || "";
}

function setButtonLoading(button, loading) {
  if (!button) return;
  button.disabled = loading;
  button.classList.toggle("is-loading", loading);
}

function settingValue(settings, path = []) {
  let value = settings;
  for (const key of path) {
    if (value == null || typeof value !== "object") return "";
    value = value[key];
  }
  return value ?? "";
}

export function recommendedSettingsUpdates(fieldGroups, settings, checks, security = {}) {
  const updates = {};
  for (const group of fieldGroups || []) {
    for (const field of group.fields || []) {
      if (field.secret || webToolPathLocked(field.env, security)) continue;
      const value = settingValue(settings, field.path);
      const recommendation = settingRecommendation({
        env: field.env,
        group: field.path?.[0] || "",
        key: field.path?.[1] || field.env.toLowerCase(),
        value,
        checks,
        unused: settings.unused,
      });
      if (recommendation.recommended != null && !recommendation.matches) {
        updates[field.env] = recommendation.recommended;
      }
    }
  }
  return updates;
}

function renderGroup(titleKey, values, checks, unused) {
  const group = groups.find(([, key]) => key === titleKey)?.[0] || "";
  return `<section class="panel">
    <h2>${t(titleKey)}</h2>
    ${Object.entries(values).map(([key, value]) => {
      const recommendation = settingRecommendation({ group, key, value, checks, unused });
      return `
        <div class="kv">
          <span>${escapeHtml(settingKeyLabel(group, key))}</span>
          <span>${escapeHtml(settingDisplayValue(group, key, value))}</span>
          ${renderRecommendation(recommendation)}
        </div>
      `;
    }).join("") || `<div class="empty">${t("common.empty")}</div>`}
  </section>`;
}

export function renderSettingsSnapshot(settings, checks) {
  const count = groups.reduce(
    (total, [name]) => total + Object.keys(settings[name] || {}).length,
    0,
  );
  return `<details class="settings-snapshot">
    <summary class="settings-snapshot-summary">
      <span>
        <strong>${t("settings.snapshot_title")}</strong>
        <small>${t("settings.snapshot_note")}</small>
      </span>
      <span class="settings-snapshot-count">${formatItemCount(count)}</span>
      <span class="settings-disclosure" aria-hidden="true"></span>
    </summary>
    <div class="settings-grid">
      ${groups.map(([name, key]) => renderGroup(key, settings[name] || {}, checks, settings.unused)).join("")}
    </div>
  </details>`;
}

// COVER_BASE_URL alone does not say where covers go (the provider picks the route, Google ignores it), so show
// the address /health built from the saved settings with the transport's own URL helpers.
export function renderCoverDestination(settings = {}, checks = []) {
  const url = String(settings?.covers?.request_url || "");
  const conflict = (Array.isArray(checks) ? checks : []).some((check) => check?.name === "cover_endpoint" && check.status === "conflict");
  if (!url) return "";
  const text = t(conflict ? "settings.cover_destination_conflict" : "settings.cover_destination").replace("{url}", url);
  return `<small class="settings-recommendation${conflict ? " is-different" : ""}" data-cover-destination>${escapeHtml(text)}</small>`;
}

function renderRecommendation(recommendation) {
  const state = recommendation.matches ? "" : " is-different";
  return `<small class="settings-recommendation${state}">${escapeHtml(recommendation.text)}</small>`;
}

function readOpenSettingsGroups() {
  try {
    const value = JSON.parse(localStorage.getItem(SETTINGS_OPEN_GROUPS_KEY) || "[]");
    return new Set(Array.isArray(value) ? value : []);
  } catch {
    return new Set();
  }
}

function formatItemCount(count) {
  return t("settings.item_count").replace("{count}", String(count));
}
