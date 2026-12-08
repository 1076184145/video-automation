import { API, isAbortError } from "./api.js";
import { confirmAction } from "./confirm-dialog.js";
import { llmConfigurationStatus } from "./enhancement-panel.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { showToast } from "./toast.js";
import { emptyState, errorState, loadingState } from "./ui-states.js";
import { basename, escapeHtml, formatDate } from "./utils.js";

// Library › Capture (the recordings folder and screen recording) and Library › AI (which AI helpers are set up).
// Videos, Projects and Publish are separate modules; app.js renders the Library tabs above all of them.

function formatSize(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(1)} GiB`;
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MiB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${value} B`;
}

export function renderRecordingRows(recordings = []) {
  if (!recordings.length) {
    return emptyState({ title: t("library.capture_empty_title"), body: t("library.capture_empty_note"), className: "library-empty" });
  }
  return `
    <div class="library-list">
      ${recordings.map((file) => {
        const label = file.relative_path || basename(file.path);
        const modified = Number(file.modified_at) ? formatDate(new Date(Number(file.modified_at) * 1000).toISOString()) : "";
        return `
          <article class="library-row" data-motion-item data-motion-key="recording:${escapeHtml(label)}">
            <div class="library-row-main">
              <strong title="${escapeHtml(file.path)}">${escapeHtml(label)}</strong>
              <div class="library-row-meta"><span>${formatSize(file.size_bytes)}</span>${modified ? `<span>${escapeHtml(modified)}</span>` : ""}</div>
            </div>
            <div class="library-row-actions">
              <a class="button compact-button primary" href="#/new?path=${encodeURIComponent(file.path)}">${t("library.capture_start")}</a>
              <button class="button compact-button danger" type="button" data-delete-recording="${escapeHtml(file.relative_path || "")}" aria-label="${escapeHtml(`${t("new.delete_recording")}: ${label}`)}">${icon("trash")}</button>
            </div>
          </article>`;
      }).join("")}
    </div>`;
}

export async function renderCaptureLibrary(_match, { signal } = {}) {
  const app = document.getElementById("app");
  app.innerHTML = `
    <section class="page-head library-page-head">
      <div>
        <h1 class="page-title">${t("library.tab_capture")}</h1>
        <p class="page-subtitle">${t("library.capture_note")}</p>
      </div>
    </section>
    <section class="library-tools">
      <article class="panel library-tool-card">
        <h2>${icon("record")}${t("library.capture_record_title")}</h2>
        <p class="muted">${t("library.capture_record_note")}</p>
        <a class="button" href="#/new?capture=1">${t("library.capture_record_action")}</a>
      </article>
      <article class="panel library-tool-card">
        <h2>${icon("folder")}${t("library.capture_folder_title")}</h2>
        <p class="muted">${t("library.capture_folder_note")}</p>
        <a class="button" href="#/settings/system">${t("library.capture_folder_action")}</a>
      </article>
    </section>
    <section class="library-section">
      <div class="section-heading"><div><h2>${t("library.capture_recordings")}</h2></div></div>
      <div id="capture-recordings">${loadingState(t("common.loading"))}</div>
    </section>`;
  const target = app.querySelector("#capture-recordings");

  async function load() {
    try {
      const recordings = await API.getRecordings({ signal });
      if (signal?.aborted || !target.isConnected) return;
      const sorted = (Array.isArray(recordings) ? recordings : []).slice().sort((a, b) => Number(b.modified_at || 0) - Number(a.modified_at || 0));
      target.innerHTML = renderRecordingRows(sorted);
    } catch (error) {
      if (isAbortError(error, signal)) return;
      target.innerHTML = errorState(error.message || t("common.error"), { retryLabel: t("common.retry") });
    }
  }

  const handleClick = async (event) => {
    if (event.target.closest?.("[data-retry]")) {
      load();
      return;
    }
    const button = event.target.closest?.("[data-delete-recording]");
    if (!button) return;
    const path = button.dataset.deleteRecording || "";
    const confirmed = await confirmAction(`${t("library.capture_delete_confirm")}\n${path}`, {
      title: t("new.delete_recording"),
      confirmLabel: t("common.delete"),
      cancelLabel: t("common.cancel"),
    });
    if (!confirmed) return;
    try {
      await API.deleteRecording(path);
      showToast(t("library.capture_deleted"), "success");
      load();
    } catch (error) {
      showToast(error.message || t("common.error"), "error");
    }
  };
  app.addEventListener("click", handleClick);
  await load();
  return () => app.removeEventListener("click", handleClick);
}

const AI_FEATURES = [
  ["covers", "sparkle"],
  ["metadata", "list"],
  ["highlights", "film"],
  ["translation", "external"],
  ["cut_draft", "tune"],
];

export function renderAiOverview(settings = {}) {
  const llm = llmConfigurationStatus(settings);
  const covers = settings.covers || {};
  const coverProvider = String(covers.provider || "").trim();
  const statusFor = (feature) => {
    if (feature === "covers") return coverProvider ? { ok: true, label: coverProvider } : { ok: false, label: t("library.ai_not_set") };
    return llm.configured ? { ok: true, label: String(settings.optional_modules?.llm_provider || "").trim() || t("library.ai_ready") } : { ok: false, label: t(llm.messageKey || "library.ai_not_set") };
  };
  return `
    <div class="library-ai-grid">
      ${AI_FEATURES.map(([feature, iconName]) => {
        const status = statusFor(feature);
        return `
          <article class="panel library-tool-card" data-motion-item data-motion-key="ai:${feature}">
            <h2>${icon(iconName)}${t(`library.ai_${feature}`)}</h2>
            <p class="muted">${t(`library.ai_${feature}_note`)}</p>
            <span class="badge ${status.ok ? "done" : "waiting"}">${escapeHtml(status.label)}</span>
          </article>`;
      }).join("")}
    </div>`;
}

export async function renderAiLibrary(_match, { signal } = {}) {
  const app = document.getElementById("app");
  app.innerHTML = `
    <section class="page-head library-page-head">
      <div>
        <h1 class="page-title">${t("library.tab_ai")}</h1>
        <p class="page-subtitle">${t("library.ai_note")}</p>
      </div>
      <div class="toolbar"><a class="button" href="#/settings/ai">${t("library.ai_settings")}</a></div>
    </section>
    <p class="notice library-ai-privacy">${t("library.ai_privacy")}</p>
    <div id="ai-overview">${loadingState(t("common.loading"))}</div>`;
  const target = app.querySelector("#ai-overview");
  try {
    const health = await API.getHealth({ signal, timeout: 6000, retries: 0 });
    if (signal?.aborted || !target.isConnected) return;
    target.innerHTML = renderAiOverview(health?.settings || {});
  } catch (error) {
    if (isAbortError(error, signal)) return;
    target.innerHTML = renderAiOverview({});
  }
}
