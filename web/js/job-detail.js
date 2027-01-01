import { API, isAbortError } from "./api.js";
import { formatClipTimeInput, parseClipTime } from "./clip-time.js";
import { bindCoverActions } from "./cover-panel.js";
import { bindClipEditor, clipFromRow, refreshClipRowNumbers, renderClipRow, setClipMessage } from "./clip-editor.js";
import { confirmAction } from "./confirm-dialog.js";
import { sameMediaResource } from "./session-auth.js";
import { bindCutAudition } from "./cut-audition.js";
import { bindDetailResizer, bindTimelineActions, seekPreview } from "./detail-layout.js";
import { bindJobDetailTabs } from "./detail-tabs.js";
import { bindEnhancementActions } from "./enhancement-panel.js";
import { eventHub } from "./event-hub.js";
import { bindTranscriptEditor, setTranscriptSaveLock, showTranscriptSaveState } from "./transcript-editor.js";
import { errorHintHtml } from "./error-hints.js";
import { language, t } from "./i18n.js";
import { bindDownloadActions, bindJobActions, bindReviewActions } from "./job-actions.js";
import { isIdleFinishedJobEvent, isJobEventForName, isTypingTarget, loadHealthSafe, loadJobFile, loadTranscript, shouldApplyLiveJobEvent, transcriptSources } from "./job-detail-data.js";
import { renderJobDetailShell, selectPreviewName, updateJobDetailView } from "./job-detail-view.js";
import { deriveLiveProgress, updateLiveStatus } from "./job-status.js";
import { restoreNativeVideoControls } from "./preview-player.js";
import {
  formatPreviewSeconds, mappingAtOutput, matchingCutRows, readPreviewTimeline, renderOccurrenceButtons, sourceOccurrences
} from "./preview-time-map.js";
import { isCutsVersion, loadReviewDraft, rebaseCutsDraft, windowTranscriptDraft } from "./review-drafts.js";
import { bindRevisionHistory } from "./revision-history.js";
import {
  bindStagePath, createStageUiState, loadStageRecordings, renderSingleStepNote, renderStageBody, renderStageHeader,
  resolveStageStep, stageMediaFile, stageWorkspaceLabel,
} from "./stage-path.js";
import { FLOW_EDIT, FLOW_FINISH, finishOfRough, jobFlow } from "./flow.js";
import { renderTimeline } from "./timeline.js";
import { createReviewMarkerController } from "./review-markers.js";
import { registerRouteGuard, renderRoute } from "./router.js";
import { showToast } from "./toast.js";
import { errorState, loadingState } from "./ui-states.js";
import { fileMap, formatTime, isTerminal, jobName as nameOfJob } from "./utils.js";

// A selector for a control in the stage card, from its first data-* attribute (e.g. [data-look-preset="douyin"]).
function stageFocusSelector(element) {
  const attribute = Array.from(element?.attributes || []).find((item) => item.name.startsWith("data-"));
  if (!attribute) return "";
  const escape = globalThis.CSS?.escape || ((value) => String(value).replace(/["\\]/g, "\\$&"));
  return attribute.value ? `[${attribute.name}="${escape(attribute.value)}"]` : `[${attribute.name}]`;
}

export async function renderJobDetail(match, { signal } = {}) {
  const name = decodeURIComponent(match[1]);
  const requestedStep = Number(match[2] || 0);
  const app = document.getElementById("app");
  // Stage Path (3-stage videos): the step this page shows, the related rough-cut and finish jobs, UI state that
  // survives re-renders, and the stage video kept outside the re-rendered markup so playback continues.
  const stageUi = createStageUiState();
  let stageFlow = null;
  let stageStep = 0;
  let stageContext = null;
  let stageRelated = { rough: null, finish: null };
  let stageHtml = "";
  let stagePending = false;
  let stageMedia = null;
  let eventUnsubscribers = [];
  let renderedKey = "";
  let lastStatus = "";
  let lastRuntimeStale = false;
  let lastRuntimeActive = false;
  let lastStateVersion = 0;
  let resizeTimer = null;
  let reconciliationTimer = null;
  let timelineData = null;
  let timelineCurrentTime = null;
  let previewSpans = [];
  let cutRows = null;
  let mappedMediaVersion = "";
  let timelineFrame = 0;
  let timelineView = null;
  let activeTranscriptKey = "";
  let isEditingClips = false;
  let cutsEditorVersion = null;
  let isEditingTranscript = false;
  let deferredFullRender = false;
  let disposed = false;
  let loadVersion = 0;
  const actionCleanups = [];
  let deferredReviewLanguage = false;
  const reviewMarkers = createReviewMarkerController(app, name, {onClose: () => {
    if (deferredReviewLanguage && !isEditingClips && !isEditingTranscript && !disposed) {
      deferredReviewLanguage = false;
      void renderRoute({type: "languagechange"});
    }
  }});
  const unregisterReviewGuard = registerRouteGuard({
    active: reviewMarkers.active,
    leave: () => reviewMarkers.confirmNavigation(isEditingClips || isEditingTranscript),
    refresh: type => { if (type === "languagechange") deferredReviewLanguage = true; },
  });
  const hasUnsavedChanges = () => isEditingClips || isEditingTranscript || reviewMarkers.dirty();

  app.innerHTML = loadingState(t("common.loading"));

  const handleResize = () => {
    if (!timelineData) return;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const canvas = document.querySelector("canvas.timeline");
      if (canvas) drawTimeline(canvas);
    }, 120);
  };
  window.addEventListener("resize", handleResize);

  const disableCutLinks = () => {
    app.querySelectorAll("#section-cut-evidence [data-preview-output-seek]").forEach(button => {
      button.disabled = true;
    });
  };

  const setClipEditing = (editing) => {
    isEditingClips = editing;
    if (editing) disableCutLinks();
  };

  // A confirmed save moved the saved cuts from `from` to `to` without changing the clips this window's editor
  // builds on (a transcript save, or this window's own clip save). Only an editor based on `from` follows it;
  // any other base keeps its value, so a genuine concurrent change still gets 409 and keeps the draft.
  const moveCutsBase = (from, to) => {
    if (!isCutsVersion(from) || !isCutsVersion(to) || from === to) return;
    rebaseCutsDraft(name, from, to);
    if (cutsEditorVersion === from) cutsEditorVersion = to;
  };
  // The saved transcript this window's editor was loaded from, see bindTranscriptEditor.
  const transcriptVersions = { saved: null, held: null };
  const transcriptDraft = windowTranscriptDraft(name);
  const followTranscriptSave = (result) => moveCutsBase(result?.prior_cuts_version, result?.cuts_version);

  const markEditing = (event) => {
    if (event.target?.closest?.(".clip-editor, .clip-toolbar")) {
      setClipEditing(true);
    }
    if (event.target?.closest?.(".transcript-editor")) {
      isEditingTranscript = true;
    }
  };
  app.addEventListener("input", markEditing, true);
  app.addEventListener("change", markEditing, true);
  const openFinalReview = (event) => {
    const entry = event.target?.closest?.("[data-review-final]");
    if (entry && app.contains(entry)) reviewMarkers.open(name, "final.mp4", entry);
  };
  app.addEventListener("click", openFinalReview);

  // The page listens while it is visible, also when the job is finished and idle: a render started
  // outside this page must lock Save transcript and update the badge (see isIdleFinishedJobEvent).
  function startEvents() {
    if (document.visibilityState !== "visible" || eventUnsubscribers.length) return;
    eventUnsubscribers = [
      eventHub.subscribe("hello", (payload) => {
      const current = (payload.jobs || []).find((job) => isJobEventForName(job, name));
      if (current) {
        handleLiveJobEvent(current);
      }
      }),
      eventHub.subscribe("job", (job) => {
      if (!isJobEventForName(job, name)) return;
      handleLiveJobEvent(job);
      }),
    ];
  }

  function stopEvents() {
    eventUnsubscribers.forEach((unsubscribe) => unsubscribe());
    eventUnsubscribers = [];
  }

  function handleLiveJobEvent(job) {
    const eventVersion = Number(job?.state_version || 0);
    if (eventVersion > 0 && lastStateVersion > eventVersion) return;
    lastStateVersion = Math.max(lastStateVersion, eventVersion);
    if (isIdleFinishedJobEvent(lastStatus, lastRuntimeActive, job?.status)) return;
    if (!shouldApplyLiveJobEvent(lastRuntimeStale)) {
      load();
      return;
    }
    lastStatus = job.status || lastStatus;
    if (isTerminal(lastStatus)) {
      load(true);
      return;
    }
    deriveLiveProgress(job);
    updateLiveStatus(job);
    syncTranscriptSaveLock(lastStatus);
  }

  // Transcript saves are rejected (409) until the job is terminal; mirror that on the button.
  function syncTranscriptSaveLock(status) {
    setTranscriptSaveLock(app, { locked: !isTerminal(status), unsaved: isEditingTranscript });
  }

  const handleVisibility = () => {
    if (document.visibilityState === "visible") {
      load();
      startEvents();
    } else {
      stopEvents();
    }
  };
  document.addEventListener("visibilitychange", handleVisibility);

  const handleBeforeUnload = (event) => {
    if (!hasUnsavedChanges()) return;
    event.preventDefault();
    event.returnValue = "";
  };
  let navigationPromptOpen = false;
  const guardNavigation = async (event) => {
    const anchor = event.target?.closest?.('a[href^="#/"]');
    if (!anchor || reviewMarkers.active() || !hasUnsavedChanges()) return;
    event.preventDefault();
    event.stopPropagation();
    if (navigationPromptOpen) return;
    navigationPromptOpen = true;
    const destination = anchor.getAttribute("href") || "#/";
    const confirmed = await confirmAction(t("job.unsaved_confirm"), {
      title: t("job.unsaved_title"),
      confirmLabel: t("job.leave_page"),
      cancelLabel: t("common.cancel"),
    });
    navigationPromptOpen = false;
    if (confirmed) location.hash = destination;
  };
  window.addEventListener("beforeunload", handleBeforeUnload);
  document.addEventListener("click", guardNavigation, true);

  const handleKeydown = (event) => {
    if (reviewMarkers.handleKeydown(event)) return;
    if (!event.defaultPrevented && !event.altKey && (event.ctrlKey || event.metaKey) && event.key?.toLowerCase?.() === "z") {
      const body = document.getElementById("clip-editor-body");
      if (body && !event.target?.closest?.(".transcript-editor")) {
        event.preventDefault();
        body.dispatchEvent(new CustomEvent("clip-editor:history", {
          bubbles: true,
          detail: { direction: event.shiftKey ? "redo" : "undo" }
        }));
      }
      return;
    }
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    if (isTypingTarget(event.target)) return;
    const video = document.querySelector("#section-preview video");
    if (!video) return;
    if (event.code === "Space") {
      event.preventDefault();
      if (video.paused) video.play().catch(() => {});
      else video.pause();
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      video.currentTime = Math.max(0, (video.currentTime || 0) - 5);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      const duration = Number.isFinite(video.duration) ? video.duration : Number.MAX_SAFE_INTEGER;
      video.currentTime = Math.min(duration, (video.currentTime || 0) + 5);
    } else if (event.key === "[" || event.key === "]" || event.key?.toLowerCase?.() === "s") {
      event.preventDefault();
      const position = video.readyState >= 1 && !video.error && mappingAtOutput(previewSpans, video.currentTime);
      const rowIndex = position && !isEditingClips ? cutRows?.[position.index - 1] : undefined;
      const row = Number.isInteger(rowIndex) ? app.querySelectorAll("[data-clip-row]")[rowIndex] : null;
      if (!row) {
        showToast(t("preview_map.cut_shortcut_unavailable"), "warning");
      } else if (event.key === "[" || event.key === "]") {
        setActiveClipBoundary(row, event.key === "[" ? "start" : "end", position.sourceTime);
      } else {
        splitActiveClip(row, position.sourceTime);
      }
    }
  };
  document.addEventListener("keydown", handleKeydown);

  function redrawTimeline() {
    const canvas = document.querySelector("canvas.timeline");
    if (canvas && timelineData) {
      drawTimeline(canvas);
    }
  }

  function drawTimeline(canvas) {
    if (!canvas || !timelineData) return;
    ensureTimelineView(timelineData.duration);
    renderTimeline(canvas, timelineData, {
      currentTime: timelineCurrentTime,
      viewStart: timelineView.start,
      viewEnd: timelineView.end,
      onViewChange: updateTimelineView,
      onSeek: seekSourcePosition,
    });
    updateTimelineWindowLabel();
  }

  function ensureTimelineView(duration) {
    const total = Math.max(1, Number(duration || 1));
    if (!timelineView || timelineView.duration !== total) {
      timelineView = { start: 0, end: total, duration: total };
      return;
    }
    const span = Math.max(1, Math.min(total, timelineView.end - timelineView.start));
    const start = Math.max(0, Math.min(total - span, timelineView.start));
    timelineView = { start, end: start + span, duration: total };
  }

  function updateTimelineView(next) {
    if (!timelineView || !next) return;
    const total = timelineView.duration;
    const span = Math.max(1, Math.min(total, Number(next.viewEnd) - Number(next.viewStart)));
    const start = Math.max(0, Math.min(total - span, Number(next.viewStart) || 0));
    timelineView = { start, end: start + span, duration: total };
    redrawTimeline();
  }

  function resetTimelineView() {
    if (!timelineView) return;
    timelineView = { start: 0, end: timelineView.duration, duration: timelineView.duration };
    redrawTimeline();
  }

  function updateTimelineWindowLabel() {
    const label = document.getElementById("timeline-window");
    if (!label || !timelineView) return;
    label.textContent = `${formatTime(timelineView.start)} - ${formatTime(timelineView.end)} / ${formatTime(timelineView.duration)}`;
  }

  function updatePreviewClock() {
    const video = app.querySelector("#section-preview video");
    const clock = app.querySelector("[data-preview-location]");
    if (!clock) return null;
    clock.hidden = !video;
    const outputTime = video?.readyState >= 1 && !video.error ? video.currentTime : null;
    const position = mappingAtOutput(previewSpans, outputTime);
    clock.querySelector("[data-preview-output-position]").textContent =
      outputTime === null ? "—" : formatPreviewSeconds(outputTime);
    clock.querySelector("[data-preview-source-position]").textContent =
      position ? formatPreviewSeconds(position.sourceTime) : "—";
    clock.querySelector("[data-preview-occurrence]").textContent =
      position ? t("preview_map.occurrence").replace("{index}", position.index) : "";
    return position;
  }

  function refreshPreviewLocator() {
    const status = app.querySelector("[data-preview-map-status]");
    const form = app.querySelector("[data-preview-source-form]");
    const input = form.querySelector("[data-preview-source-input]");
    const results = app.querySelector("[data-preview-source-results]");
    form.hidden = !previewSpans.length;
    status.hidden = Boolean(previewSpans.length);
    status.textContent = previewSpans.length ? "" : t("preview_map.unavailable");
    if (!previewSpans.length || input.value === "") {
      results.replaceChildren();
    } else {
      seekSourcePosition(input.valueAsNumber, false);
    }
    scheduleTimelineRedraw();
  }

  function seekOutputPosition(seconds) {
    const video = app.querySelector("#section-preview video");
    if (!video || video.readyState < 1 || video.error || !Number.isFinite(seconds) || !previewSpans.length) return;
    seekPreview(Math.min(seconds, video.duration));
  }

  function seekSourcePosition(seconds, seekSingle = true) {
    if (!previewSpans.length || !Number.isFinite(seconds) || seconds < 0) return;
    const input = app.querySelector("[data-preview-source-input]");
    const results = app.querySelector("[data-preview-source-results]");
    input.value = String(Math.round(seconds * 1000) / 1000);
    const occurrences = sourceOccurrences(previewSpans, seconds);
    if (!occurrences.length) {
      results.textContent = t("preview_map.no_occurrence");
      return;
    }
    results.innerHTML = renderOccurrenceButtons(occurrences);
    if (seekSingle && occurrences.length === 1) seekOutputPosition(occurrences[0].seekTime);
  }

  function bindPreviewMapActions() {
    const form = app.querySelector("[data-preview-source-form]");
    const input = form.querySelector("[data-preview-source-input]");
    const results = app.querySelector("[data-preview-source-results]");
    const submit = (event) => {
      event.preventDefault();
      seekSourcePosition(input.valueAsNumber);
    };
    const clear = () => results.replaceChildren();
    const click = (event) => {
      const button = event.target.closest?.("[data-preview-output-seek]");
      if (button && app.contains(button)) seekOutputPosition(Number(button.dataset.previewOutputSeek));
    };
    form.addEventListener("submit", submit);
    input.addEventListener("input", clear);
    app.addEventListener("click", click);
    return () => {
      form.removeEventListener("submit", submit);
      input.removeEventListener("input", clear);
      app.removeEventListener("click", click);
    };
  }

  function scheduleTimelineRedraw() {
    if (disposed || timelineFrame) return;
    timelineFrame = requestAnimationFrame(() => {
      timelineFrame = 0;
      const position = updatePreviewClock();
      timelineCurrentTime = position?.sourceTime ?? null;
      redrawTimeline();
      updateActiveTranscript(timelineCurrentTime, { allowScroll: !isEditingTranscript });
      const activeRow = position && !isEditingClips ? cutRows?.[position.index - 1] : undefined;
      updateActiveClipRow(activeRow);
    });
  }

  function bindPreviewPlayer(video) {
    if (!video) return;
    if (video.dataset.timelineBound !== "1") {
      video.dataset.timelineBound = "1";
      const sync = scheduleTimelineRedraw;
      const flushDeferred = () => {
        if (!deferredFullRender || hasUnsavedChanges()) return;
        deferredFullRender = false;
        load(true);
      };
      video.addEventListener("timeupdate", sync);
      video.addEventListener("seeked", sync);
      video.addEventListener("loadedmetadata", sync);
      video.addEventListener("ended", sync);
      video.addEventListener("error", sync);
      video.addEventListener("pause", flushDeferred);
      video.addEventListener("ended", flushDeferred);
    }
    restoreNativeVideoControls(video);
  }

  function updateActiveTranscript(currentTime, { allowScroll } = { allowScroll: true }) {
    const rows = Array.from(document.querySelectorAll("[data-transcript-row]"));
    let active = null;
    rows.forEach((row, index) => {
      const input = row.querySelector(".transcript-input");
      const start = Number(input?.dataset.start || 0);
      const end = Number(input?.dataset.end || start);
      const isActive = Number.isFinite(currentTime) && Number.isFinite(start) && Number.isFinite(end) && currentTime >= start && currentTime < Math.max(end, start + 0.25);
      row.classList.toggle("active", isActive);
      if (isActive) active = { row, key: String(index) };
    });
    if (!active) {
      activeTranscriptKey = "";
      return;
    }
    if (allowScroll && active.key !== activeTranscriptKey) {
      active.row.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    activeTranscriptKey = active.key;
  }

  function updateActiveClipRow(activeRow) {
    const rows = app.querySelectorAll("[data-clip-row]");
    rows.forEach((row, index) => row.classList.toggle("active-row", index === activeRow));
  }

  function setActiveClipBoundary(row, field, seconds) {
    const startInput = row.querySelector('[data-field="start"]');
    const endInput = row.querySelector('[data-field="end"]');
    const start = parseClipTime(startInput?.value);
    const end = parseClipTime(endInput?.value);
    const value = Math.max(0, Number(seconds) || 0);
    if (field === "start") {
      if (Number.isFinite(end) && value >= end) {
        showToast(t("job.shortcut_invalid_range"), "warning");
        return;
      }
      row.dispatchEvent(new CustomEvent("clip-editor:before-mutate", { bubbles: true }));
      startInput.value = formatClipTimeInput(value, 1, language());
    } else {
      if (Number.isFinite(start) && value <= start) {
        showToast(t("job.shortcut_invalid_range"), "warning");
        return;
      }
      row.dispatchEvent(new CustomEvent("clip-editor:before-mutate", { bubbles: true }));
      endInput.value = formatClipTimeInput(value, 1, language());
    }
    row.classList.add("active-row");
    setClipEditing(true);
    setClipMessage(t(field === "start" ? "job.shortcut_start_set" : "job.shortcut_end_set"));
  }

  function splitActiveClip(row, seconds) {
    const startInput = row.querySelector('[data-field="start"]');
    const endInput = row.querySelector('[data-field="end"]');
    const start = parseClipTime(startInput?.value);
    const end = parseClipTime(endInput?.value);
    const split = Number(seconds) || 0;
    if (!Number.isFinite(start) || !Number.isFinite(end) || split <= start + 0.05 || split >= end - 0.05) {
      showToast(t("job.shortcut_split_invalid"), "warning");
      return;
    }
    row.dispatchEvent(new CustomEvent("clip-editor:before-mutate", { bubbles: true }));
    const nextClip = clipFromRow(row);
    nextClip.start = split;
    nextClip.end = end;
    nextClip.duration = end - split;
    endInput.value = formatClipTimeInput(split, 1, language());
    row.insertAdjacentHTML("afterend", renderClipRow(nextClip, 0));
    refreshClipRowNumbers(document);
    setClipEditing(true);
    setClipMessage(t("job.shortcut_split_done"));
    showToast(t("job.shortcut_split_done"), "success");
  }

  let isFirstRender = true;

  async function load(forceRender = false) {
    if (disposed) return null;
    const version = ++loadVersion;
    const isCurrent = () => !disposed && !signal?.aborted && version === loadVersion;
    try {
      const job = await API.getJob(name, { signal });
      if (!isCurrent()) return null;
      lastStatus = job.status;
      lastStateVersion = Math.max(lastStateVersion, Number(job.state_version || 0));
      lastRuntimeStale = Boolean(job.runtime?.stale);
      lastRuntimeActive = Boolean(job.runtime?.active);
      const files = fileMap(job);
      const jobState = await loadJobFile(name, files, "job.json", { signal });
      if (!isCurrent()) return null;
      if (jobState) {
        Object.assign(job, jobState);
      }
      deriveLiveProgress(job);
      syncTranscriptSaveLock(job.status);

      const previewName = selectPreviewName(files);
      const previewFile = files.get(previewName);
      const mediaVersion = previewFile ? `${previewName}:${previewFile.size_bytes}:${previewFile.modified_at_ns}` : "";
      if (!forceRender && !isFirstRender && shouldDeferFullRender(job)) {
        deferredFullRender = true;
        if (previewSpans.length && mappedMediaVersion !== mediaVersion) {
          previewSpans = [];
          cutRows = null;
          disableCutLinks();
          refreshPreviewLocator();
        }
        updateLiveStatus(job);
        if (stageContext) renderStageSection(job, files, stageContext.payload);
        return { job, payload: null };
      }

      const nextKey = `${job.status}|${job.updated_at}|${Array.from(files.values()).map((file) => `${file.name}:${file.size_bytes || 0}:${file.modified_at_ns || file.modified_at || 0}`).sort().join("|")}`;
      if (!forceRender && !isFirstRender && renderedKey === nextKey && !detailSectionsNeedRender()) {
        updateLiveStatus(job);
        if (stageContext) renderStageSection(job, files, stageContext.payload);
        return { job, payload: stageContext?.payload || null };
      }

      const timelineMapName = previewName ? `${previewName.slice(0, -4)}_timeline_map.json` : "";
      let [manifest, corrupt, cutsSnapshot, transcriptSnapshot, silence, freeze, scene, waveform, stageTimings, cover, segments, metadata, highlights, highlightCut, highlightRender, publishPackage, projectExport, health, revisions, quality, timelineMap] = await Promise.all([
        loadJobFile(name, files, "manifest.json", { signal }),
        loadJobFile(name, files, "corrupt.json", { signal }),
        API.getCutsSnapshot(name, { signal }).catch(async (error) => {
          if (isAbortError(error, signal)) throw error;
          return { cuts: await loadJobFile(name, files, "cuts.json", { signal }), cuts_version: null, speech_removed: true };
        }),
        loadTranscript(name, files, { signal }),
        loadJobFile(name, files, "silence.json", { signal }),
        loadJobFile(name, files, "freeze.json", { signal }),
        loadJobFile(name, files, "scene.json", { signal }),
        loadJobFile(name, files, "waveform.json", { signal }),
        loadJobFile(name, files, "stage_timings.json", { signal }),
        loadJobFile(name, files, "cover_manifest.json", { signal }),
        loadJobFile(name, files, "segments_manifest.json", { signal }),
        loadJobFile(name, files, "metadata.json", { signal }),
        loadJobFile(name, files, "highlights.json", { signal }),
        loadJobFile(name, files, "highlight_cut.json", { signal }),
        loadJobFile(name, files, "highlight_render_status.json", { signal }),
        loadJobFile(name, files, "publish_package.json", { signal }),
        loadJobFile(name, files, "project_export_manifest.json", { signal }),
        loadHealthSafe({ signal }),
        API.getRevisions(name, { signal }).then((result) => result.items || []).catch((error) => {
          if (isAbortError(error, signal)) throw error;
          return [];
        }),
        job.status === "needs_review" ? API.getJobQuality(name, { signal }).catch((error) => {
          if (isAbortError(error, signal)) throw error;
          return null;
        }) : Promise.resolve(null),
        loadJobFile(name, files, timelineMapName, { signal }),
      ]);
      if (!isCurrent()) return null;

      let cuts = cutsSnapshot.cuts;
      // A transcript save the server held (202) and has now applied: follow it like a direct save.
      if (job.transcript_save?.state === "applied") followTranscriptSave(job.transcript_save);
      const cutsDraft = loadReviewDraft(name, "cuts");
      if (cutsDraft) {
        cuts = { ...(cuts || {}), clips: cutsDraft.data };
        cutsEditorVersion = cutsDraft.base_version ?? null;
      } else if (!isEditingClips) {
        cutsEditorVersion = cutsSnapshot.cuts_version;
      }
      if (isFirstRender) transcriptDraft.open();
      const transcriptSource = transcriptSources(name, transcriptSnapshot, job.transcript_save, transcriptDraft);
      const { transcript } = transcriptSource;
      const transcriptVersion = transcriptSnapshot?.transcript_version || null;
      // Rows being edited stay on the page, and with them the version they were loaded from.
      if (!isEditingTranscript) Object.assign(transcriptVersions, transcriptSource.versions);
      if (transcriptVersions.held && transcriptVersions.held === transcriptVersion) {
        Object.assign(transcriptVersions, { saved: transcriptVersion, held: null });  // this window's held save was applied
      }

      stageFlow = jobFlow(job);
      if (stageFlow) {
        stageRelated = await loadStageRelated(job);
        if (!isCurrent()) return null;
        if (isFirstRender || (!requestedStep && stageStep !== FLOW_FINISH)) {
          stageStep = resolveStageStep(job, requestedStep, { hasFinish: Boolean(stageRelated.finish) });
        }
      }

      previewSpans = readPreviewTimeline(timelineMap, previewFile);
      mappedMediaVersion = previewSpans.length ? mediaVersion : "";
      cutRows = matchingCutRows(previewSpans, cuts?.clips);
      const payload = { manifest, corrupt, cuts, speechRemoved: cutsSnapshot.speech_removed, transcript, transcriptError: transcriptSource.error, earlierEdit: transcriptSource.earlier, silence, freeze, scene, waveform, stageTimings, cover, segments, metadata, highlights, highlightCut, highlightRender, publishPackage, projectExport, health, revisions, quality };

      if (isFirstRender) {
        app.innerHTML = renderJobDetailShell({ staged: Boolean(stageFlow) });
        isFirstRender = false;
        actionCleanups.push(
          bindStagePath(app, {
            getContext: () => stageContext,
            reload: (force) => load(force),
            rerender: rerenderStage,
            openWorkspace: openStageWorkspace,
            signal,
          }),
          bindJobDetailTabs(app, { jobName: name, status: job.status }),
          bindTimelineActions(app, resetTimelineView),
          bindCutAudition(app),
          bindPreviewMapActions(),
          bindDetailResizer(app),
          bindReviewActions(app, name, () => load(true)),
          bindJobActions(app, name, () => load(true)),
          bindRevisionHistory(app, name, () => load(true), () => cutsEditorVersion, followTranscriptSave, () => transcriptVersions.saved, () => transcriptDraft.settle()),
          // keepClipEdits: the rows hold unsaved edits made after a save, or a drag or delete is still running on
          // them, so the reload must not replace them.
          bindClipEditor(app, name, ({ keepClipEdits = false } = {}) => {
            if (!keepClipEdits) isEditingClips = false;
            return load(true);
          }, setClipEditing, seekSourcePosition, () => cutsEditorVersion, moveCutsBase),
          // keepTranscriptEdits: the rows hold edits made while a save was on its way, so the reload must not replace them.
          bindTranscriptEditor(app, name, ({ keepTranscriptEdits = false } = {}) => {
            if (!keepTranscriptEdits) isEditingTranscript = false;
            return load(true);
          }, (editing) => {
            isEditingTranscript = editing;
          }, seekSourcePosition, followTranscriptSave, transcriptVersions, transcriptDraft),
          bindCoverActions(app, name, () => load(true)),
          bindEnhancementActions(app, name, () => load(true), seekPreview),
          bindDownloadActions(app)
        );
      }

      updateJobDetailView(job, files, payload, {
        isEditingClips,
        isEditingTranscript,
        bindPreview: bindPreviewPlayer,
        previewSpans,
        cutRows,
        staged: Boolean(stageFlow),
      });
      renderStageSection(job, files, payload);
      reviewMarkers.bindEntry(app.querySelector("#section-preview"), name, selectPreviewName(files));
      refreshPreviewLocator();
      showTranscriptSaveState(job.transcript_save);
      if (cutsDraft) setClipEditing(true);
      if (transcriptSource.draft) isEditingTranscript = true;
      syncTranscriptSaveLock(job.status);
      renderedKey = nextKey;

      const canvas = document.querySelector("canvas.timeline");
      if (canvas) {
        timelineData = {
          duration: cuts?.duration_seconds || manifest?.duration_seconds || 1,
          clips: cuts?.clips || [],
          invalid: cuts?.invalid_segments || [],
          scenes: scene?.scenes || cuts?.highlight_signals?.scenes || [],
          transcript: transcript?.segments || [],
          waveform
        };
        drawTimeline(canvas);
      }

      startEvents();
      return { job, payload };
    } catch (error) {
      if (!isCurrent() || isAbortError(error, signal)) return null;
      if (isFirstRender) {
        app.innerHTML = errorState(errorHintHtml(error.message), { retryLabel: t("common.retry"), trustedHtml: true });
        app.querySelector("[data-retry]")?.addEventListener("click", () => load());
      } else {
        console.error("Job update failed", error);
      }
    }
  }

  function detailSectionsNeedRender() {
    return ["section-covers", "section-enhancements", "section-downloads", "section-revisions"].some((id) => {
      const element = document.getElementById(id);
      return element && (!element.innerHTML.trim() || Boolean(element.querySelector(".loading")));
    });
  }

  function shouldDeferFullRender(job) {
    if (isTerminal(job.status)) return false;
    if (hasUnsavedChanges()) return true;
    const video = document.querySelector("#section-preview video");
    if (video && !video.paused && !video.ended) return true;
    // The Stage Path workspace wrapper and the stage card's own disclosures keep their state across renders.
    return Boolean(app.querySelector("details[open]:not(.stage-review):not([data-persist-open])"));
  }

  async function loadStageRelated(job) {
    const flow = jobFlow(job);
    if (!flow) return { rough: null, finish: null };
    if (flow.stage === FLOW_FINISH) {
      const rough = flow.parent
        ? await API.getJob(flow.parent, { signal, retries: 0 }).catch((error) => {
          if (isAbortError(error, signal)) throw error;
          return null;
        })
        : null;
      return { rough: rough && jobFlow(rough)?.id === flow.id ? rough : null, finish: job };
    }
    const jobs = await API.getJobs({ signal }).catch((error) => {
      if (isAbortError(error, signal)) throw error;
      return [];
    });
    // The same rule as Home: this rough cut's own finish, never one made from an earlier rough cut of the flow.
    return { rough: job, finish: finishOfRough(Array.isArray(jobs) ? jobs : [], job) };
  }

  function stageMediaElement(job, files) {
    const file = stageMediaFile(stageStep, files);
    if (!file) return null;
    const entry = files.get(file);
    const version = `${entry?.size_bytes || 0}-${entry?.modified_at_ns || entry?.modified_at || 0}`;
    const url = API.jobFileUrl(nameOfJob(job), file, false, version);
    if (!stageMedia) {
      stageMedia = document.createElement("div");
      stageMedia.className = "stage-media-inner";
      stageMedia.innerHTML = '<video controls preload="metadata" playsinline></video>';
    }
    const video = stageMedia.querySelector("video");
    if (!sameMediaResource(video.getAttribute("src"), url)) {
      video.setAttribute("src", url);
      video.load();
    }
    video.setAttribute("aria-label", t(stageStep === FLOW_FINISH ? "stage.media_finish" : "stage.media_rough"));
    return stageMedia;
  }

  function renderStageSection(job, files, payload, { force = false } = {}) {
    const target = document.getElementById("section-stage");
    if (!target) return;
    if (!stageFlow) {
      const note = renderSingleStepNote(job);
      if (target.innerHTML !== note) target.innerHTML = note;
      return;
    }
    stageContext = {
      job,
      files,
      step: stageStep,
      flow: stageFlow,
      rough: stageRelated.rough,
      finish: stageRelated.finish,
      manifest: payload?.manifest || null,
      cuts: payload?.cuts || null,
      freeze: payload?.freeze || null,
      scene: payload?.scene || null,
      stageTimings: payload?.stageTimings || null,
      health: payload?.health || stageContext?.health || null,
      payload,
      ui: stageUi,
    };
    const active = document.activeElement;
    // Do not replace a field the creator is typing in; render once it loses focus.
    if (!force && target.contains(active) && active.matches?.("input[type=text], input:not([type]), textarea")) {
      stagePending = true;
      return;
    }
    stagePending = false;
    const html = `${renderStageHeader(stageContext)}<div class="stage-body">${renderStageBody(stageContext)}</div>`;
    if (html !== stageHtml) {
      const open = new Set(Array.from(target.querySelectorAll("details[data-persist-open][open]")).map((item) => item.dataset.persistOpen));
      // Keyboard focus stays on the same control (a slider, a style chip) when the card is redrawn.
      const focusKey = target.contains(active) ? stageFocusSelector(active) : "";
      target.innerHTML = html;
      stageHtml = html;
      target.querySelectorAll("details[data-persist-open]").forEach((item) => {
        if (open.has(item.dataset.persistOpen)) item.open = true;
      });
      if (focusKey) target.querySelector(focusKey)?.focus({ preventScroll: true });
    }
    const slot = target.querySelector("[data-stage-media-slot]");
    const media = slot ? stageMediaElement(job, files) : null;
    if (slot && media && media.parentElement !== slot) slot.replaceChildren(media);
    const reviewEntry = target.querySelector("[data-stage-review-entry]");
    const reviewFile = media ? (stageStep === FLOW_FINISH && files.has("final.mp4") ? "final.mp4" : stageMediaFile(stageStep, files)) : "";
    reviewMarkers.bindEntry(reviewEntry, nameOfJob(job), reviewFile, reviewFile === "final.mp4");
    if (slot && !media && !slot.querySelector(".stage-media-empty")) {
      slot.innerHTML = `<div class="stage-media-empty">${t("job.no_preview")}</div>`;
    }
    const label = stageWorkspaceLabel(stageStep);
    const title = app.querySelector("[data-stage-workspace-title]");
    const note = app.querySelector("[data-stage-workspace-note]");
    if (title) title.textContent = label.title;
    if (note) note.textContent = label.note;
    if (stageStep === FLOW_EDIT && !Array.isArray(stageUi.recordings)) {
      loadStageRecordings(stageUi, { signal }).then((changed) => {
        if (changed && !disposed && stageContext) renderStageSection(stageContext.job, stageContext.files, stageContext.payload);
      });
    }
  }

  function rerenderStage() {
    if (stageContext && !disposed) renderStageSection(stageContext.job, stageContext.files, stageContext.payload, { force: true });
  }

  function openStageWorkspace(tab) {
    const wrapper = document.getElementById("stage-workspace");
    if (wrapper && !wrapper.open) wrapper.open = true;
    document.getElementById(`job-workspace-tab-${tab}`)?.click();
    const target = tab === "review" ? document.getElementById("section-transcript") : document.getElementById(`job-workspace-${tab}`);
    requestAnimationFrame(() => {
      redrawTimeline();
      target?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  const handleStageFocusOut = (event) => {
    if (!stagePending || !stageContext) return;
    const stage = document.getElementById("section-stage");
    if (stage && event.relatedTarget && stage.contains(event.relatedTarget)) return;
    setTimeout(() => {
      if (stagePending) rerenderStage();
    }, 0);
  };
  app.addEventListener("focusout", handleStageFocusOut);
  const handleStageToggle = (event) => {
    if (event.target?.id === "stage-workspace" && event.target.open) requestAnimationFrame(() => redrawTimeline());
  };
  app.addEventListener("toggle", handleStageToggle, true);

  await load();
  startEvents();
  reconciliationTimer = setInterval(() => {
    if (document.visibilityState === "visible" && (!isTerminal(lastStatus) || lastRuntimeStale || lastRuntimeActive)) load();
  }, 10000);
  return () => {
    disposed = true;
    unregisterReviewGuard();
    reviewMarkers.dispose();
    loadVersion += 1;
    stopEvents();
    clearTimeout(resizeTimer);
    clearInterval(reconciliationTimer);
    if (timelineFrame) cancelAnimationFrame(timelineFrame);
    actionCleanups.forEach((cleanup) => cleanup());
    window.removeEventListener("resize", handleResize);
    document.removeEventListener("visibilitychange", handleVisibility);
    window.removeEventListener("beforeunload", handleBeforeUnload);
    document.removeEventListener("click", guardNavigation, true);
    document.removeEventListener("keydown", handleKeydown);
    app.removeEventListener("input", markEditing, true);
    app.removeEventListener("change", markEditing, true);
    app.removeEventListener("click", openFinalReview);
    app.removeEventListener("focusout", handleStageFocusOut);
    app.removeEventListener("toggle", handleStageToggle, true);
    stageMedia?.querySelector("video")?.pause();
  };
}
