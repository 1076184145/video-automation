import { API, isAbortError } from "./api.js";
import { legacyProfilesToRecipes } from "./automation.js";
import { confirmAction, promptAction } from "./confirm-dialog.js";
import { supportsJobFraming } from "./framing.js";
import { t } from "./i18n.js";
import {
  NEW_JOB_OPTIONS,
  batchListHtml,
  formatBytes,
  recordingListHtml,
  renderNewJobForm,
  summaryCard,
  updateUploadProgress,
} from "./new-job-view.js";
import { roughCutPayload } from "./flow.js";
import { removeWithMotion } from "./motion.js";
import { createScreenRecorder } from "./screen-recording.js";
import { setButtonLoading, showToast } from "./toast.js";
import { basename, escapeHtml, jobName } from "./utils.js";

// New-job wizard controller: owns batch/upload state, profile logic, and all
// event wiring. Markup lives in new-job-view.js; this module only reads and
// drives the DOM.

const options = NEW_JOB_OPTIONS;
const CUSTOM_PROFILE_STORAGE_KEY = "videoAutomationCustomProfiles";
const CUSTOM_PROFILE_BACKUP_KEY = "videoAutomationCustomProfiles.migratedBackup";
const NEW_JOB_DISCLOSURE_STORAGE_KEY = "videoAutomationNewJobDisclosures";
const NEW_JOB_PATH_STORAGE_KEY = "videoAutomationNewJobPath";
const BUILTIN_PROFILES = {
  fast: { source_integrity_scan: false, detect_silence: true, detect_freeze: false, detect_scenes: true, plan_crop: false, render_review: false, render_final: true, vertical: false, burn_subtitles: true },
  analysis: { source_integrity_scan: true, detect_silence: true, detect_freeze: true, detect_scenes: true, plan_crop: true },
  douyin: { source_integrity_scan: true, detect_silence: true, detect_freeze: true, detect_scenes: true, plan_crop: true, render_review: false, render_final: true, vertical: true, burn_subtitles: true },
  bilibili: { source_integrity_scan: true, detect_silence: true, detect_freeze: true, detect_scenes: true, plan_crop: true, render_review: false, render_final: true, vertical: false, burn_subtitles: true },
  youtube_shorts: { source_integrity_scan: true, detect_silence: true, detect_freeze: true, detect_scenes: true, plan_crop: true, render_review: false, render_final: true, vertical: true, burn_subtitles: true }
};
const UPLOAD_CONCURRENCY = 2;
const UPLOAD_PROGRESS_THROTTLE_MS = 160;
const BATCH_PATH_LIMIT = 30;
const UPLOAD_FILE_LIMIT = 8;
const UPLOAD_TOTAL_LIMIT_BYTES = 20 * 1024 * 1024 * 1024;
const BROWSER_UPLOAD_CONFIRM_BYTES = 512 * 1024 * 1024;
export async function renderNewJob(_match, { signal } = {}) {
  const controller = new AbortController();
  const abortSession = () => controller.abort(signal?.reason);
  signal?.addEventListener("abort", abortSession, { once: true });
  const state = {
    batchPaths: [],
    sourcePathBatchMirror: false,
    serverRecipes: [],
    disposed: false,
    uploadInProgress: false,
    recordingLoadVersion: 0,
    screenRecorder: null,
    screenCleanup: null,
    signal: controller.signal,
  };
  const app = document.getElementById("app");
  const [library, framingSupported] = await Promise.all([loadLibraryOptions(state.signal), supportsJobFraming(state.signal)]);
  state.signal.throwIfAborted();
  state.serverRecipes = library.recipes || [];
  state.framingSupported = framingSupported;
  const query = new URLSearchParams(String(location.hash || "").split("?", 2)[1] || "");
  const queryPath = query.get("path") || "";
  state.jobPath = queryPath === "auto" ? "auto" : queryPath ? "stage" : storedJobPath();
  app.innerHTML = renderNewJobFormForTest(loadNewJobDisclosureState(), library, { path: state.jobPath });
  document.getElementById("new-job-form").addEventListener("submit", (event) => submit(event, state));
  document.getElementById("workflow-profile").addEventListener("change", (event) => applyProfile(event, state));
  bindQuickProfileChoices();
  document.getElementById("save-current-profile").addEventListener("click", () => saveCurrentProfile(state));
  document.getElementById("delete-current-profile").addEventListener("click", () => deleteCurrentProfile(state));
  document.getElementById("source-path").addEventListener("input", () => {
    if (state.sourcePathBatchMirror && state.batchPaths.length <= 1) {
      state.batchPaths = [];
      state.sourcePathBatchMirror = false;
      renderBatchList(state);
    }
    updateWizardSummary(state);
  });
  document.getElementById("source-path").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    addCurrentSourceToBatch(state);
  });
  document.getElementById("add-source-to-batch").addEventListener("click", () => addCurrentSourceToBatch(state));
  document.getElementById("whisper-language").addEventListener("change", () => updateWizardSummary(state));
  document.getElementById("vertical-mode").addEventListener("change", () => updateWizardSummary(state));
  document.getElementById("project-id")?.addEventListener("change", () => applyProjectDefaultKit(state));
  document.querySelectorAll(".options input").forEach((input) => input.addEventListener("change", () => updateWizardSummary(state)));
  bindWizardRail();
  bindJobPathChoice(state);
  bindNewJobDisclosures();
  bindUploadDropzone(state);
  state.screenCleanup = bindScreenCapture(state);
  renderBatchList(state);
  selectProjectFromHash(state);
  // Library › Capture links here with ?path=<file> (start that recording) or ?capture=1 (record the screen).
  if (queryPath && queryPath !== "auto") {
    const input = document.getElementById("source-path");
    if (input) input.value = queryPath;
  }
  if (query.get("capture") === "1") {
    const capture = document.getElementById("screen-capture");
    capture?.scrollIntoView({ block: "center" });
    document.getElementById("screen-start")?.focus({ preventScroll: true });
  }
  updateWizardSummary(state);
  loadRecordings(state);
  const handleVisibility = () => {
    if (document.visibilityState === "visible") {
      loadRecordings(state);
    }
  };
  document.addEventListener("visibilitychange", handleVisibility);
  const handlePageHide = () => {
    state.screenCleanup?.();
    state.screenCleanup = null;
  };
  const handlePageShow = (event) => {
    if (!event.persisted || state.disposed || state.signal.aborted) return;
    state.screenCleanup = bindScreenCapture(state);
  };
  window.addEventListener("pagehide", handlePageHide);
  window.addEventListener("pageshow", handlePageShow);
  return () => {
    state.disposed = true;
    state.recordingLoadVersion += 1;
    state.screenCleanup?.();
    state.screenCleanup = null;
    controller.abort();
    signal?.removeEventListener("abort", abortSession);
    document.removeEventListener("visibilitychange", handleVisibility);
    window.removeEventListener("pagehide", handlePageHide);
    window.removeEventListener("pageshow", handlePageShow);
  };
}

export function renderNewJobFormForTest(disclosures = {}, library = {}, { path = "stage" } = {}) {
  const recipes = Array.isArray(library.recipes) ? library.recipes : [];
  return renderNewJobForm(disclosures, library, renderProfileOptions(recipes), { path });
}

function storedJobPath() {
  try {
    return localStorage.getItem(NEW_JOB_PATH_STORAGE_KEY) === "auto" ? "auto" : "stage";
  } catch {
    return "stage";
  }
}

function bindJobPathChoice(state) {
  const form = document.getElementById("new-job-form");
  form?.querySelectorAll('input[name="job-path"]').forEach((input) => {
    input.addEventListener("change", () => {
      if (!input.checked) return;
      state.jobPath = input.value === "auto" ? "auto" : "stage";
      form.dataset.path = state.jobPath;
      form.querySelectorAll(".path-card").forEach((card) => card.classList.toggle("on", card.contains(input)));
      try {
        localStorage.setItem(NEW_JOB_PATH_STORAGE_KEY, state.jobPath);
      } catch {}
      updateWizardSummary(state);
    });
  });
}

/** Payloads for the 3-stage path: one rough-cut job per file, each starting its own flow. */
export function roughCutSubmissionForTest(paths, { freeze = true, scenes = true, scan = true, context = {} } = {}, newId) {
  const items = paths.map((path) => roughCutPayload(path, { freeze, scenes, scan, context, ...(newId ? { flowId: newId() } : {}) }));
  return items.length > 1 ? { batch: { ...context, items } } : { job: items[0] };
}

function readStoredDisclosures() {
  try {
    const value = JSON.parse(localStorage.getItem(NEW_JOB_DISCLOSURE_STORAGE_KEY) || "{}");
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

function loadNewJobDisclosureState() {
  const value = readStoredDisclosures();
  return {
    sourceTools: Boolean(value.sourceTools),
    processingOptions: Boolean(value.processingOptions),
  };
}

function bindNewJobDisclosures() {
  const sourceTools = document.getElementById("new-job-source-tools");
  const processingOptions = document.getElementById("new-job-processing-options");
  // Each disclosure stores only its own key, so a stored key is always a choice the user made there.
  const save = (key, open) => {
    try {
      localStorage.setItem(NEW_JOB_DISCLOSURE_STORAGE_KEY, JSON.stringify({ ...readStoredDisclosures(), [key]: open }));
    } catch {
      // Storage is optional; the page remains fully usable without persistence.
    }
  };
  sourceTools?.addEventListener("toggle", () => {
    // An automatic open (openSourceToolsForRecordings) is not the user's preference; don't store it.
    if (sourceTools.dataset.autoOpened) {
      delete sourceTools.dataset.autoOpened;
      return;
    }
    save("sourceTools", Boolean(sourceTools.open));
  });
  processingOptions?.addEventListener("toggle", () => save("processingOptions", Boolean(processingOptions.open)));
}

// Local recordings live inside the "more input methods" disclosure. When the list has entries and
// the user has never opened or closed that disclosure themselves, open it once per visit so the
// recordings are visible without an extra click. A saved choice always wins, on every visit.
function openSourceToolsForRecordings(state) {
  if (state.sourceToolsAutoOpened) return;
  state.sourceToolsAutoOpened = true;
  if ("sourceTools" in readStoredDisclosures()) return;
  const sourceTools = document.getElementById("new-job-source-tools");
  if (!sourceTools || sourceTools.open) return;
  sourceTools.dataset.autoOpened = "true";
  sourceTools.open = true;
}

function bindWizardRail() {
  document.querySelectorAll("[data-wizard-target]").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll("[data-wizard-target]").forEach((item) => item.classList.remove("active"));
      button.classList.add("active");
      document.getElementById(button.dataset.wizardTarget || "")?.scrollIntoView({
        behavior: "smooth",
        block: "start"
      });
    });
  });
}

function updateWizardSummary(state) {
  const target = document.getElementById("new-job-summary");
  const form = document.getElementById("new-job-form");
  if (!target || !form) return;
  // Only a vertical video is framed, and only a server that knows the choice is asked for it.
  document.getElementById("framing-field").hidden = !(state.framingSupported && form.elements.vertical?.checked);
  const sourcePath = cleanSourcePath(document.getElementById("source-path")?.value || "");
  const sourceText = state.batchPaths.length
    ? `${t("new.wizard_batch_source")} ${state.batchPaths.length} ${t("new.batch_files")}`
    : sourcePath
      ? `${t("new.wizard_single_source")} ${basename(sourcePath)}`
      : t("new.wizard_no_source");
  if (state.jobPath !== "auto") {
    const checks = [["rough_freeze", "new.detect_freeze"], ["rough_scenes", "new.detect_scenes"], ["rough_scan", "new.source_integrity_scan"]]
      .filter(([name]) => Boolean(form.elements[name]?.checked)).map(([, key]) => t(key));
    target.innerHTML = `
      ${summaryCard(t("new.wizard_source_summary"), sourceText)}
      ${summaryCard(t("new.wizard_profile_summary"), t("new.path_stage"))}
      ${summaryCard(t("new.wizard_outputs_summary"), [t("new.rough_output"), ...checks].join(" / "))}
    `;
    return;
  }
  const profileText = selectedOptionText("workflow-profile") || t("new.profile_custom");
  const languageText = selectedOptionText("whisper-language") || t("new.language_auto");
  const outputs = selectedOutputLabels(form);
  target.innerHTML = `
    ${summaryCard(t("new.wizard_source_summary"), sourceText)}
    ${summaryCard(t("new.wizard_profile_summary"), profileText)}
    ${summaryCard(t("new.wizard_language_summary"), languageText)}
    ${summaryCard(t("new.wizard_outputs_summary"), outputs.length ? outputs.join(" / ") : t("new.wizard_outputs_none"))}
  `;
}

function selectedOptionText(id) {
  const select = document.getElementById(id);
  return select?.selectedOptions?.[0]?.textContent?.trim() || "";
}

function selectedOutputLabels(form) {
  return options
    .filter(([name]) => Boolean(form.elements[name]?.checked))
    .map(([name, key]) => (name === "vertical" && chosenFraming() ? `${t(key)} (${t(`framing.${chosenFraming()}`)})` : t(key)));
}

/** The framing chosen for this video; "" follows the default. */
function chosenFraming() {
  return document.getElementById("framing-field")?.hidden ? "" : document.getElementById("vertical-mode")?.value || "";
}

function bindUploadDropzone(state) {
  const dropzone = document.getElementById("upload-dropzone");
  const input = document.getElementById("upload-file");
  if (!dropzone || !input) return;
  dropzone.addEventListener("click", () => input.click());
  dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", () => {
    const files = Array.from(input.files || []).filter(isMediaFile);
    if (files.length) uploadRecordings(files, state);
    input.value = "";
  });
  for (const eventName of ["dragenter", "dragover"]) {
    dropzone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropzone.classList.add("dragging");
    });
  }
  for (const eventName of ["dragleave", "drop"]) {
    dropzone.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropzone.classList.remove("dragging");
    });
  }
  dropzone.addEventListener("drop", (event) => {
    const files = Array.from(event.dataTransfer?.files || []).filter(isMediaFile);
    if (!files.length) {
      setUploadMessage(t("new.drop_invalid"), true);
      return;
    }
    uploadRecordings(files, state);
  });
}

function bindScreenCapture(state) {
  const container = document.getElementById("screen-capture");
  const startButton = document.getElementById("screen-start");
  const stopButton = document.getElementById("screen-stop");
  const useButton = document.getElementById("screen-use");
  const discardButton = document.getElementById("screen-discard");
  const status = document.getElementById("screen-status");
  const recovery = document.getElementById("screen-recovery");
  const retryButton = document.getElementById("screen-retry");
  const downloadButton = document.getElementById("screen-download");
  if (!container || !startButton || !stopButton || !useButton || !discardButton || !status
    || !recovery || !retryButton || !downloadButton) return;

  let phase = "idle";
  let errorStatus = false;
  let importing = false;
  let importFailed = false;
  let downloadName = "";
  let downloadUrl = "";
  let revokeTimer = null;
  let audioNote = false;
  let micNote = false;
  const alive = () => !state.disposed && !state.signal.aborted && status.isConnected;

  const setStatus = (message, isError = false) => {
    if (!alive()) return;
    status.textContent = message;
    status.classList.toggle("error", isError);
    status.classList.toggle("notice", !isError);
  };
  // After a failed or timed-out import the recording is still in this page's memory: offer to import it
  // again or to save the original WebM. Hidden again once it is imported, discarded or replaced.
  const syncRecovery = () => {
    const show = importFailed && phase === "ready";
    recovery.hidden = !show;
    retryButton.disabled = !show || importing;
    downloadButton.disabled = !show || importing;
  };
  const setPhase = (next) => {
    if (!alive()) return;
    phase = next;
    if (next !== "ready") importFailed = false;
    startButton.disabled = next !== "idle";
    stopButton.disabled = next !== "recording";
    useButton.disabled = next !== "ready" || importing;
    discardButton.disabled = (next !== "ready" && next !== "recording" && next !== "requesting") || importing;
    syncRecovery();
    container.setAttribute("aria-busy", next === "recording" || next === "requesting" || next === "stopping" ? "true" : "false");
  };
  const formatTime = (ms) => {
    const seconds = Math.max(0, Math.floor(ms / 1000));
    return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
  };
  const capNote = (reason) => {
    if (reason === "duration_cap") return ` ${t("new.screen_duration_cap")}`;
    if (reason === "size_cap") return ` ${t("new.screen_size_cap")}`;
    if (reason === "source_ended") return ` ${t("new.screen_source_ended")}`;
    return "";
  };
  // A denied/unavailable microphone is a note, not a recording failure: it is
  // shown when recording begins and again on the ready status.
  const micNoteText = () => (micNote ? ` ${t("new.screen_mic_note")}` : "");

  const recorder = createScreenRecorder({
    onPhase: (next, detail) => {
      if (!alive()) return;
      setPhase(next);
      if (next === "requesting") {
        errorStatus = false;
        audioNote = false;
        micNote = false;
        setStatus(t("new.screen_requesting"));
      } else if (next === "recording") {
        setStatus(`${t("new.screen_recording").replace("{time}", formatTime(0))}${micNoteText()}`);
      } else if (next === "stopping") {
        setStatus(t("new.screen_stopping"));
      } else if (next === "ready") {
        downloadName = `screen-recording-${new Date().toISOString().replace(/[:.]/g, "-")}.webm`;
        const size = formatBytes(detail?.size || 0);
        const note = `${audioNote ? ` ${t("new.screen_audio_note")}` : ""}${micNoteText()}`;
        setStatus(`${t("new.screen_ready").replace("{size}", size)}${capNote(detail?.reason)}${note}`);
      } else if (next === "idle" && !errorStatus) {
        setStatus(t("new.screen_idle"));
      }
    },
    onProgress: (elapsed, bytes) => {
      if (!alive()) return;
      setStatus(`${t("new.screen_recording").replace("{time}", formatTime(elapsed))} · ${formatBytes(bytes)}${micNoteText()}`);
    },
    onError: (code, error) => {
      if (!alive()) return;
      if (code === "no_display_audio") {
        audioNote = true;
        return;
      }
      if (code === "mic_unavailable") {
        micNote = true;
        return;
      }
      const key = {
        denied: "new.screen_denied",
        cancelled: "new.screen_cancelled",
        unavailable: "new.screen_unavailable",
        unsupported: "new.screen_unsupported",
        empty: "new.screen_empty",
        failed: "new.screen_failed",
      }[code];
      // Keep the browser error itself; neither its name nor the user's data is dropped.
      state.screenError = error || null;
      errorStatus = true;
      const detail = error?.name ? ` (${error.name})` : "";
      setStatus(`${t(key || "new.screen_failed")}${detail}`, true);
    },
  });
  state.screenRecorder = recorder;
  setPhase("idle");
  setStatus(t("new.screen_idle"));

  const onStart = () => {
    if (!alive() || phase !== "idle") return;
    errorStatus = false;
    state.screenError = null;
    // getDisplayMedia must be reached in the same user gesture; the mic option
    // is only read here and requested later, after the display choice.
    const microphone = Boolean(document.getElementById("screen-mic")?.checked);
    void recorder.start({ microphone }).catch((error) => {
      if (!alive()) return;
      state.screenError = error;
      errorStatus = true;
      setStatus(`${t("new.screen_failed")}${error?.name ? ` (${error.name})` : ""}`, true);
    });
  };
  const onStop = () => { if (alive()) recorder.stop("manual"); };
  const onUse = async () => {
    if (!alive() || phase !== "ready" || importing) return;
    const blob = recorder.getBlob();
    if (!blob) return;
    const filename = "screen-recording-" + Date.now() + "-" + crypto.randomUUID().slice(0, 8) + ".webm";
    const file = new File([blob], filename, { type: blob.type || "video/webm" });
    importing = true;
    errorStatus = false;
    setPhase("ready");
    setStatus(t("new.screen_importing"));
    let failure = null;
    let imported = false;
    try {
      imported = await uploadRecordings([file], state, {
        screenCapture: true,
        onFailure: (error) => { failure = error; },
      });
    } catch (error) {
      failure = error;
    } finally {
      importing = false;
    }
    if (!alive()) return;
    if (imported) {
      importFailed = false;
      recorder.consume();
      const profile = document.getElementById("workflow-profile");
      const review = document.getElementById("new-job-form")?.elements.render_review;
      if (profile?.value === "" && review) {
        review.checked = true;
        updateWizardSummary(state);
      }
      return;
    }
    if (phase !== "ready" || !recorder.getBlob()) return;
    importFailed = true;
    errorStatus = true;
    setPhase("ready");
    const reason = String(failure?.message || "").trim().replace(/[.。!！?？\s]+$/u, "");
    const failed = reason ? t("new.screen_import_failed_reason").replace("{reason}", reason) : t("new.screen_import_failed");
    setStatus(`${failed} ${t("new.screen_import_kept")}`, true);
  };
  const onDownload = () => {
    if (!alive() || phase !== "ready" || importing) return;
    const blob = recorder.getBlob();
    if (!blob) return;
    // A recording can be hundreds of MB, and the browser reads the blob after click() returns: revoke a link
    // only once its download has had time to start.
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    clearTimeout(revokeTimer);
    downloadUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = downloadUrl;
    link.download = downloadName || "screen-recording.webm";
    link.click();
    const url = downloadUrl;
    revokeTimer = setTimeout(() => {
      URL.revokeObjectURL(url);
      if (downloadUrl === url) downloadUrl = "";
    }, 60000);
  };
  const onDiscard = () => { if (alive() && !importing) recorder.discard(); };
  startButton.addEventListener("click", onStart);
  stopButton.addEventListener("click", onStop);
  useButton.addEventListener("click", onUse);
  retryButton.addEventListener("click", onUse);
  downloadButton.addEventListener("click", onDownload);
  discardButton.addEventListener("click", onDiscard);
  return () => {
    startButton.removeEventListener("click", onStart);
    stopButton.removeEventListener("click", onStop);
    useButton.removeEventListener("click", onUse);
    retryButton.removeEventListener("click", onUse);
    downloadButton.removeEventListener("click", onDownload);
    discardButton.removeEventListener("click", onDiscard);
    clearTimeout(revokeTimer);
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    downloadUrl = "";
    recorder.dispose();
    if (state.screenRecorder === recorder) state.screenRecorder = null;
  };
}

async function uploadRecordings(files, state, options = {}) {
  const dropzone = document.getElementById("upload-dropzone");
  if (!dropzone || state.disposed || state.signal.aborted) return;
  if (state.uploadInProgress) {
    setUploadMessage(t("new.upload_in_progress"), true);
    return;
  }
  if (files.length > UPLOAD_FILE_LIMIT) {
    setUploadMessage(t("new.upload_too_many").replace("{count}", String(UPLOAD_FILE_LIMIT)), true);
    return;
  }
  const totalInputBytes = files.reduce((sum, file) => sum + (Number(file.size) || 0), 0);
  if (UPLOAD_TOTAL_LIMIT_BYTES > 0 && totalInputBytes > UPLOAD_TOTAL_LIMIT_BYTES) {
    setUploadMessage(
      t("new.upload_too_large")
        .replace("{limit}", formatBytes(UPLOAD_TOTAL_LIMIT_BYTES))
        .replace("{size}", formatBytes(totalInputBytes)),
      true
    );
    return;
  }
  const directPaths = [];
  const uploadFiles = [];
  for (const file of files) {
    const localPath = localPathFromFile(file);
    if (localPath) {
      directPaths.push(localPath);
    } else {
      uploadFiles.push(file);
    }
  }
  const projectedBatch = new Set(state.batchPaths);
  for (const path of directPaths) projectedBatch.add(cleanSourcePath(path));
  const projectedCount = projectedBatch.size + uploadFiles.length;
  if (projectedCount > BATCH_PATH_LIMIT) {
    setUploadMessage(t("new.batch_limit").replace("{count}", String(BATCH_PATH_LIMIT)), true);
    return;
  }
  for (const path of directPaths) {
    addBatchPath(state, path);
    const input = document.getElementById("source-path");
    if (input) {
      input.value = path;
      state.sourcePathBatchMirror = true;
    }
  }
  if (!uploadFiles.length) {
    setUploadMessage(`${t("new.batch_direct_added")} ${directPaths.length} ${t("new.batch_files")}`);
    return;
  }
  if (shouldConfirmBrowserUploadForTest(files) && !options.confirmBrowserUpload) {
    setBrowserUploadConfirmation(uploadFiles, () => uploadRecordings(files, state, { confirmBrowserUpload: true }));
    return;
  }
  state.uploadInProgress = true;
  const uploadController = new AbortController();
  const abortUploads = () => uploadController.abort(state.signal.reason);
  state.signal.addEventListener("abort", abortUploads, { once: true });
  dropzone.classList.add("uploading");
  const uploaded = [];
  const totalBytes = uploadFiles.reduce((sum, file) => sum + (Number(file.size) || 0), 0);
  const progress = new Map(uploadFiles.map((_, index) => [index, 0]));
  let completed = 0;
  let lastRenderAt = 0;

  const renderProgress = (force = false) => {
    const now = Date.now();
    if (!force && now - lastRenderAt < UPLOAD_PROGRESS_THROTTLE_MS) return;
    lastRenderAt = now;
    const loadedBytes = uploadFiles.reduce((sum, file, index) => {
      const percent = progress.get(index) || 0;
      return sum + (Number(file.size) || 0) * percent / 100;
    }, 0);
    const percent = totalBytes > 0 ? loadedBytes / totalBytes * 100 : 0;
    updateUploadProgress(document.getElementById("form-error"), `${completed}/${uploadFiles.length} ${t("new.batch_files")}`, percent);
  };

  try {
    renderProgress(true);
    await runWithConcurrency(uploadFiles, UPLOAD_CONCURRENCY, async (file, index) => {
      const payload = await API.uploadRecording(file, (percent) => {
        if (state.disposed) return;
        progress.set(index, percent);
        renderProgress(false);
      }, { signal: uploadController.signal, screenCapture: options.screenCapture });
      if (state.disposed || uploadController.signal.aborted) return;
      if (payload.path) {
        uploaded.push(payload.path);
        addBatchPath(state, payload.path);
        const input = document.getElementById("source-path");
        if (input) {
          input.value = payload.path;
          state.sourcePathBatchMirror = true;
        }
      }
      progress.set(index, 100);
      completed += 1;
      renderProgress(true);
    });
    const totalAdded = uploaded.length + directPaths.length;
    if (state.disposed || state.signal.aborted) return;
    setUploadMessage(`${t("new.upload_done")} ${totalAdded} ${t("new.batch_files")}`);
    await loadRecordings(state);
    return totalAdded > 0;
  } catch (error) {
    uploadController.abort();
    if (isAbortError(error, state.signal) || state.disposed) return;
    setUploadMessage(`${t("new.upload_failed")}${escapeHtml(error.message)}`, true);
    options.onFailure?.(error);
  } finally {
    state.signal.removeEventListener("abort", abortUploads);
    state.uploadInProgress = false;
    if (dropzone.isConnected) dropzone.classList.remove("uploading");
  }
}

async function runWithConcurrency(items, limit, worker) {
  let cursor = 0;
  const count = Math.max(1, Math.min(limit, items.length));
  await Promise.all(Array.from({ length: count }, async () => {
    while (cursor < items.length) {
      const index = cursor;
      cursor += 1;
      await worker(items[index], index);
    }
  }));
}

function localPathFromFile(file) {
  const path = file?.path || file?.mozFullPath;
  if (typeof path === "string" && (/^[A-Za-z]:[\\/]/.test(path) || path.startsWith("\\\\"))) {
    return cleanSourcePath(path);
  }
  return "";
}

export function shouldConfirmBrowserUploadForTest(files) {
  const items = Array.from(files || []).filter(Boolean);
  if (!items.length) return false;
  const filesToCopy = items.filter((file) => !localPathFromFile(file));
  if (!filesToCopy.length) return false;
  const copyBytes = filesToCopy.reduce((sum, file) => sum + (Number(file.size) || 0), 0);
  return copyBytes >= BROWSER_UPLOAD_CONFIRM_BYTES;
}

export function localPathFromFileForTest(file) {
  return localPathFromFile(file);
}

function setBrowserUploadConfirmation(files, onConfirm) {
  const totalBytes = files.reduce((sum, file) => sum + (Number(file.size) || 0), 0);
  setUploadMessage(`
    <div class="upload-confirm">
      <strong>${t("new.browser_upload_confirm_title")}</strong>
      <p>${t("new.browser_upload_confirm_note")
        .replace("{count}", String(files.length))
        .replace("{size}", formatBytes(totalBytes))}</p>
      <p>${t("new.browser_upload_path_tip")}</p>
      <button class="button compact-button" id="confirm-browser-upload" type="button">${t("new.browser_upload_confirm_action")}</button>
    </div>
  `);
  document.getElementById("confirm-browser-upload")?.addEventListener("click", onConfirm, { once: true });
}

function addBatchPath(state, path) {
  const value = cleanSourcePath(path);
  if (!value) return false;
  if (!state.batchPaths.includes(value)) {
    if (state.batchPaths.length >= BATCH_PATH_LIMIT) {
      setUploadMessage(t("new.batch_limit").replace("{count}", String(BATCH_PATH_LIMIT)), true);
      return false;
    }
    state.batchPaths.push(value);
  }
  renderBatchList(state);
  updateWizardSummary(state);
  return true;
}

function addCurrentSourceToBatch(state) {
  const input = document.getElementById("source-path");
  const value = cleanSourcePath(input?.value || "");
  if (!value) {
    setUploadMessage(t("new.path_required"), true);
    return;
  }
  addBatchPath(state, value);
  state.sourcePathBatchMirror = false;
  if (input) input.value = "";
  setUploadMessage(`${t("new.batch_direct_added")} 1 ${t("new.batch_files")}`);
}

async function removeBatchPath(state, path, item) {
  await removeWithMotion(item);
  state.batchPaths = state.batchPaths.filter((item) => item !== path);
  renderBatchList(state);
  updateWizardSummary(state);
}

function renderBatchList(state) {
  const target = document.getElementById("batch-box");
  if (!target) return;
  target.innerHTML = batchListHtml(state.batchPaths, BATCH_PATH_LIMIT);
  target.querySelector("#clear-batch")?.addEventListener("click", async () => {
    await Promise.all(Array.from(target.querySelectorAll(".batch-item")).map((item) => removeWithMotion(item)));
    state.batchPaths = [];
    renderBatchList(state);
    updateWizardSummary(state);
  });
  target.querySelectorAll("[data-remove-batch]").forEach((button) => {
    button.addEventListener("click", () => removeBatchPath(
      state,
      button.dataset.removeBatch || "",
      button.closest(".batch-item"),
    ));
  });
}

function setUploadMessage(message, isError = false) {
  const errorBox = document.getElementById("form-error");
  if (!errorBox) return;
  errorBox.innerHTML = `<div class="${isError ? "error" : "notice"}">${message}</div>`;
}

function isMediaFile(file) {
  return file && (
    file.type.startsWith("video/") ||
    file.type.startsWith("audio/") ||
    /\.(mp4|mkv|mov|flv|avi|m4v|webm|mp3|m4a|wav)$/i.test(file.name)
  );
}

async function loadRecordings(state) {
  const version = ++state.recordingLoadVersion;
  const target = document.getElementById("recording-picker");
  if (!target || state.disposed || state.signal.aborted) return;
  try {
    const recordings = await API.getRecordings({ signal: state.signal });
    if (state.disposed || state.signal.aborted || version !== state.recordingLoadVersion || !target.isConnected) return;
    if (!recordings.length) {
      target.innerHTML = `<div class="empty">${t("new.no_recordings")}</div>`;
      return;
    }
    renderRecordingList(target, recordings, false, state);
    openSourceToolsForRecordings(state);
  } catch (error) {
    if (isAbortError(error, state.signal) || state.disposed || version !== state.recordingLoadVersion) return;
    target.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
  }
}

function renderRecordingList(target, recordings, showAll, state) {
  target.innerHTML = recordingListHtml(recordings, showAll);
  const available = new Set(recordings.map((file) => file.relative_path));
  state.recordingDeleteSelection = new Set([...state.recordingDeleteSelection || []].filter((path) => available.has(path)));
  const selected = state.recordingDeleteSelection;
  const all = target.querySelector("#select-recordings-for-delete");
  const deleteButton = target.querySelector("#delete-selected-recordings");
  const refreshSelection = () => {
    all.checked = selected.size > 0 && selected.size === available.size;
    all.indeterminate = selected.size > 0 && selected.size < available.size;
    deleteButton.disabled = !selected.size;
    deleteButton.textContent = `${t("new.delete_selected")} (${selected.size})`;
    target.querySelectorAll("[data-recording-selection]").forEach((box) => { box.checked = selected.has(box.dataset.recordingSelection); });
  };
  all.addEventListener("change", () => {
    selected.clear();
    if (all.checked) available.forEach((path) => selected.add(path));
    refreshSelection();
  });
  target.querySelectorAll("[data-recording-selection]").forEach((box) => {
    box.addEventListener("change", () => {
      if (box.checked) selected.add(box.dataset.recordingSelection);
      else selected.delete(box.dataset.recordingSelection);
      refreshSelection();
    });
  });
  refreshSelection();
  deleteButton.addEventListener("click", async () => {
    const files = recordings.filter((file) => selected.has(file.relative_path));
    if (!files.length || state.recordingDeleteBusy) return;
    state.recordingDeleteBusy = true;
    try {
      if (!await confirmAction(t("new.delete_selected_confirm").replace("{count}", String(files.length)) + "\n\n" + files.map((file) => file.relative_path).join("\n"), {
        title: t("new.delete_selected"), confirmLabel: t("common.delete"), cancelLabel: t("common.cancel"), scrollMessage: true,
      })) return;
      target.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
      const result = await deleteRecordingSelection(files, (path) => API.deleteRecording(path), () => state.disposed || state.signal.aborted);
      const removed = new Set(result.deleted.map((file) => file.path));
      state.batchPaths = state.batchPaths.filter((path) => !removed.has(path));
      result.deleted.forEach((file) => selected.delete(file.relative_path));
      if (state.disposed || state.signal.aborted) return;
      const input = document.getElementById("source-path");
      if (removed.has(cleanSourcePath(input.value))) { input.value = ""; state.sourcePathBatchMirror = false; }
      renderBatchList(state);
      updateWizardSummary(state);
      await loadRecordings(state);
      const report = t("new.delete_selected_result").replace("{deleted}", String(result.deleted.length)).replace("{failed}", String(result.failed.length));
      setUploadMessage(escapeHtml(report) + result.failed.map(({ file, error }) => `<div>${escapeHtml(file.relative_path)}: ${escapeHtml(error)}</div>`).join(""), result.failed.length > 0);
    } finally { state.recordingDeleteBusy = false; }
  });
  target.querySelectorAll("[data-delete-recording]").forEach((button) => {
    button.addEventListener("click", async () => {
      const relativePath = button.dataset.deleteRecording;
      if (!await confirmAction(t("new.delete_recording_confirm").replace("{name}", relativePath), {
        title: t("new.delete_recording"), confirmLabel: t("common.delete"), cancelLabel: t("common.cancel"),
      })) return;
      setButtonLoading(button, true);
      try {
        const result = await API.deleteRecording(relativePath);
        const removed = recordings.find((file) => file.relative_path === relativePath);
        if (removed) {
          state.batchPaths = state.batchPaths.filter((path) => path !== removed.path);
          const input = document.getElementById("source-path");
          if (cleanSourcePath(input.value) === removed.path) { input.value = ""; state.sourcePathBatchMirror = false; }
        }
        renderBatchList(state);
        updateWizardSummary(state);
        await loadRecordings(state);
        showToast(t("new.delete_recording_done") + result.recovery_path, "success");
      } catch (error) {
        showToast(t("new.delete_recording_failed") + error.message, "error");
      } finally { setButtonLoading(button, false); }
    });
  });
  target.querySelector("#select-all-recordings")?.addEventListener("click", () => {
    const result = selectRecordingPaths(state.batchPaths, recordings, BATCH_PATH_LIMIT);
    state.batchPaths = result.paths;
    // Bulk selection must survive edits to the single-source input.
    state.sourcePathBatchMirror = false;
    renderBatchList(state);
    updateWizardSummary(state);
    target.querySelector("#recording-selection-message").textContent = t("new.select_all_recordings_result")
      .replace("{added}", String(result.added)).replace("{skipped}", String(result.skipped))
      .replace("{limit}", String(BATCH_PATH_LIMIT));
  });
  target.querySelectorAll("[data-path]").forEach((button) => {
    button.addEventListener("click", () => {
      document.getElementById("source-path").value = button.dataset.path || "";
      state.sourcePathBatchMirror = true;
      addBatchPath(state, button.dataset.path || "");
    });
  });
  document.getElementById("show-all-recordings")?.addEventListener("click", () => {
    renderRecordingList(target, recordings, true, state);
  });
}

export async function deleteRecordingSelection(files, deleteFile, shouldStop = () => false) {
  const deleted = [];
  const failed = [];
  // Serial requests avoid a burst of source-reference scans and filesystem moves.
  for (const file of files) {
    if (shouldStop()) break;
    try { await deleteFile(file.relative_path); deleted.push(file); }
    catch (error) { failed.push({ file, error: String(error.message || error) }); }
  }
  return { deleted, failed };
}

export function selectRecordingPaths(existing, recordings, limit) {
  const paths = [...existing];
  const seen = new Set(paths);
  let skipped = 0;
  for (const recording of recordings) {
    const path = cleanSourcePath(recording.path || "");
    if (!path || seen.has(path)) continue;
    seen.add(path);
    if (paths.length >= limit) { skipped += 1; continue; }
    paths.push(path);
  }
  return { paths, added: paths.length - existing.length, skipped };
}

function applyProfile(event, state) {
  const form = document.getElementById("new-job-form");
  const preset = event.currentTarget.value;
  const selected = getProfilePayload(preset, state);
  if (!form) return;
  if (selected?.whisper_language) document.getElementById("whisper-language").value = selected.whisper_language;
  for (const [name, , checked] of options) {
    if (!form.elements[name]) continue;
    form.elements[name].checked = selected && Object.prototype.hasOwnProperty.call(selected, name)
      ? Boolean(selected[name])
      : Boolean(checked);
  }
  updateWizardSummary(state);
}

function renderProfileOptions(recipes = []) {
  const customProfiles = loadCustomProfiles();
  return `
    <option value="">${t("new.profile_custom")}</option>
    <optgroup label="${t("new.profile_builtin_group")}">
      <option value="fast">${t("new.profile_fast")}</option>
      <option value="analysis">${t("new.profile_analysis")}</option>
      <option value="douyin">${t("new.profile_douyin")}</option>
      <option value="bilibili">${t("new.profile_bilibili")}</option>
      <option value="youtube_shorts">${t("new.profile_youtube_shorts")}</option>
    </optgroup>
    ${recipes.length ? `<optgroup label="${t("new.recipe_server_group")}">
      ${recipes.map((recipe) => `<option value="recipe:${escapeHtml(recipe.id)}">${escapeHtml(recipe.name)}</option>`).join("")}
    </optgroup>` : ""}
    ${customProfiles.length ? `<optgroup label="${t("new.profile_custom_group")}">
      ${customProfiles.map((profile) => `<option value="custom:${escapeHtml(profile.id)}">${escapeHtml(profile.name)}</option>`).join("")}
    </optgroup>` : ""}
  `;
}

function getProfilePayload(value, state) {
  if (!value) return null;
  if (value.startsWith("custom:")) {
    const id = value.slice("custom:".length);
    return loadCustomProfiles().find((profile) => profile.id === id)?.payload || null;
  }
  if (value.startsWith("recipe:")) {
    const id = value.slice("recipe:".length);
    return state.serverRecipes.find((recipe) => recipe.id === id)?.options || null;
  }
  return BUILTIN_PROFILES[value] || null;
}

export function builtInProfileForTest(value) {
  return { ...(BUILTIN_PROFILES[value] || {}) };
}

function loadCustomProfiles() {
  try {
    const parsed = JSON.parse(localStorage.getItem(CUSTOM_PROFILE_STORAGE_KEY) || "[]");
    return Array.isArray(parsed)
      ? parsed.filter((item) => item && typeof item.id === "string" && typeof item.name === "string" && item.payload)
      : [];
  } catch {
    return [];
  }
}

function storeCustomProfiles(profiles) {
  try {
    localStorage.setItem(CUSTOM_PROFILE_STORAGE_KEY, JSON.stringify(profiles.slice(0, 30)));
    return true;
  } catch {
    return false;
  }
}

function currentProfilePayload(form) {
  const payload = { whisper_language: document.getElementById("whisper-language").value };
  for (const [name] of options) payload[name] = Boolean(form.elements[name]?.checked);
  return payload;
}

function refreshProfileSelect(state, selectedValue = "") {
  const select = document.getElementById("workflow-profile");
  if (!select) return;
  select.innerHTML = renderProfileOptions(state.serverRecipes);
  select.value = selectedValue;
  syncQuickProfileChoices();
  updateWizardSummary(state);
}

// The one-click profile row mirrors the full profile select: choosing a radio
// sets the select and fires its normal change handling; any select change
// (including saved or server profiles) is reflected back on the radios.
function bindQuickProfileChoices() {
  const select = document.getElementById("workflow-profile");
  if (!select) return;
  document.querySelectorAll('input[name="profile-choice"]').forEach((radio) => {
    radio.addEventListener("change", () => {
      if (!radio.checked || select.value === radio.value) return;
      select.value = radio.value;
      select.dispatchEvent(new Event("change"));
    });
  });
  select.addEventListener("change", syncQuickProfileChoices);
  syncQuickProfileChoices();
}

function syncQuickProfileChoices() {
  const value = document.getElementById("workflow-profile")?.value ?? "";
  document.querySelectorAll('input[name="profile-choice"]').forEach((radio) => {
    radio.checked = radio.value === value;
  });
}

async function saveCurrentProfile(state) {
  const form = document.getElementById("new-job-form");
  if (!form) return;
  const name = await promptAction(t("new.profile_name_prompt"), {
    title: t("new.profile_save"),
    confirmLabel: t("common.save"),
    cancelLabel: t("common.cancel"),
    maxlength: 40,
  });
  if (!name?.trim()) return;
  const legacy = [{
    id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
    name: name.trim().slice(0, 40),
    payload: currentProfilePayload(form),
  }];
  try {
    const recipe = await API.createRecipe(legacyProfilesToRecipes(legacy)[0]);
    if (state.disposed) return;
    state.serverRecipes = [recipe, ...state.serverRecipes.filter((item) => item.id !== recipe.id)];
    refreshProfileSelect(state, `recipe:${recipe.id}`);
    showToast(t("new.profile_saved"), "success");
  } catch (error) {
    if (!state.disposed) showToast(`${t("new.profile_save_failed")} ${error.message}`, "error");
  }
}

async function deleteCurrentProfile(state) {
  const select = document.getElementById("workflow-profile");
  if (!select?.value?.startsWith("custom:") && !select?.value?.startsWith("recipe:")) return;
  const confirmed = await confirmAction(t("new.profile_delete_confirm"), {
    title: t("new.profile_delete"),
    confirmLabel: t("common.delete"),
    cancelLabel: t("common.cancel"),
  });
  if (!confirmed) return;
  if (select.value.startsWith("recipe:")) {
    const id = select.value.slice("recipe:".length);
    try {
      await API.deleteRecipe(id);
      if (state.disposed) return;
      state.serverRecipes = state.serverRecipes.filter((recipe) => recipe.id !== id);
      refreshProfileSelect(state, "");
      applyProfile({ currentTarget: { value: "" } }, state);
      showToast(t("new.profile_deleted"), "success");
    } catch (error) {
      if (!state.disposed) showToast(`${t("new.profile_delete_failed")} ${error.message}`, "error");
    }
    return;
  }
  const id = select.value.slice("custom:".length);
  if (!storeCustomProfiles(loadCustomProfiles().filter((profile) => profile.id !== id))) {
    showToast(t("new.profile_delete_failed"), "error");
    return;
  }
  refreshProfileSelect(state, "");
  applyProfile({ currentTarget: { value: "" } }, state);
  showToast(t("new.profile_deleted"), "success");
}

async function submit(event, state) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('[type="submit"]');
  const path = cleanSourcePath(document.getElementById("source-path").value);
  const errorBox = document.getElementById("form-error");
  const paths = state.batchPaths.length ? state.batchPaths : (path ? [path] : []);
  if (!paths.length) {
    errorBox.innerHTML = `<div class="error">${t("new.path_required")}</div>`;
    return;
  }
  if (paths.length > BATCH_PATH_LIMIT) {
    errorBox.innerHTML = `<div class="error">${t("new.batch_limit").replace("{count}", String(BATCH_PATH_LIMIT))}</div>`;
    return;
  }
  const basePayload = collectJobOptions(form);
  setButtonLoading(button, true, t("common.loading"));
  try {
    if (state.jobPath !== "auto") {
      const submission = roughCutSubmissionForTest(paths, {
        freeze: Boolean(form.elements.rough_freeze?.checked),
        scenes: Boolean(form.elements.rough_scenes?.checked),
        scan: Boolean(form.elements.rough_scan?.checked),
        context: { project_id: basePayload.project_id, creator_kit_id: basePayload.creator_kit_id },
      });
      if (submission.batch) {
        await API.submitBatch(submission.batch);
        if (state.disposed) return;
        showToast(`${t("new.batch_submit_started")} ${paths.length} ${t("new.batch_files")}`, "success");
        location.hash = "#/";
      } else {
        const job = await API.submitJob(submission.job);
        if (state.disposed) return;
        location.hash = `#/jobs/${encodeURIComponent(jobName(job))}/1`;
      }
      return;
    }
    if (paths.length > 1) {
      await API.submitBatch({
        ...basePayload,
        items: paths.map((item) => ({ path: item }))
      });
      if (state.disposed) return;
      errorBox.innerHTML = `<div class="notice">${t("new.batch_submit_started")} ${paths.length} ${t("new.batch_files")}</div>`;
      showToast(`${t("new.batch_submit_started")} ${paths.length} ${t("new.batch_files")}`, "success");
      location.hash = "#/";
    } else {
      const job = await API.submitJob({ ...basePayload, path: paths[0] });
      if (state.disposed) return;
      location.hash = `#/jobs/${encodeURIComponent(jobName(job))}`;
    }
  } catch (error) {
    if (state.disposed || isAbortError(error, state.signal)) return;
    errorBox.innerHTML = `<div class="error">${escapeHtml(error.message)}</div>`;
    showToast(error.message, "error");
  } finally {
    if (button?.isConnected) setButtonLoading(button, false);
  }
}

export function collectJobOptions(form) {
  const selectedProfile = document.getElementById("workflow-profile").value;
  const payload = {
    profile: selectedProfile.startsWith("custom:") || selectedProfile.startsWith("recipe:") ? "" : selectedProfile,
    recipe_id: selectedProfile.startsWith("recipe:") ? selectedProfile.slice("recipe:".length) : "",
    whisper_language: document.getElementById("whisper-language").value,
    project_id: document.getElementById("project-id")?.value || "",
    creator_kit_id: document.getElementById("creator-kit-id")?.value || ""
  };
  for (const [name] of options) payload[name] = Boolean(form.elements[name]?.checked);
  const framing = chosenFraming();
  if (framing) payload.vertical_mode = framing;
  return payload;
}

async function loadLibraryOptions(signal) {
  try {
    const [projects, kits, recipesResponse] = await Promise.all([
      API.getProjects({ signal }),
      API.getCreatorKits({ signal }),
      API.getRecipes({ signal }),
    ]);
    signal?.throwIfAborted();
    let recipes = recipesResponse.items || [];
    const legacyProfiles = loadCustomProfiles();
    if (legacyProfiles.length) {
      try {
        const imported = await API.importRecipes(legacyProfilesToRecipes(legacyProfiles));
        signal?.throwIfAborted();
        const byId = new Map([...recipes, ...(imported.items || [])].map((recipe) => [recipe.id, recipe]));
        recipes = [...byId.values()];
        const raw = localStorage.getItem(CUSTOM_PROFILE_STORAGE_KEY);
        if (raw) localStorage.setItem(CUSTOM_PROFILE_BACKUP_KEY, raw);
        localStorage.removeItem(CUSTOM_PROFILE_STORAGE_KEY);
      } catch {
        // Keep the browser profiles intact; the next visit retries migration.
      }
    }
    return { projects: projects.items || [], kits: kits.items || [], recipes };
  } catch (error) {
    if (isAbortError(error, signal)) throw error;
    return { projects: [], kits: [], recipes: [] };
  }
}

function applyProjectDefaultKit(state) {
  const projectSelect = document.getElementById("project-id");
  const kitSelect = document.getElementById("creator-kit-id");
  const defaultKit = projectSelect?.selectedOptions?.[0]?.dataset.defaultKit || "";
  if (kitSelect && defaultKit && Array.from(kitSelect.options).some((option) => option.value === defaultKit)) {
    kitSelect.value = defaultKit;
  }
  updateWizardSummary(state);
}

function selectProjectFromHash(state) {
  const query = String(location.hash || "").split("?", 2)[1] || "";
  const projectId = new URLSearchParams(query).get("project") || "";
  const select = document.getElementById("project-id");
  if (!select || !Array.from(select.options).some((option) => option.value === projectId)) return;
  select.value = projectId;
  applyProjectDefaultKit(state);
}

function cleanSourcePath(value) {
  let path = String(value || "").trim();
  while (path.length >= 2 && path[0] === path[path.length - 1] && (path[0] === "\"" || path[0] === "'")) {
    path = path.slice(1, -1).trim();
  }
  return path;
}
