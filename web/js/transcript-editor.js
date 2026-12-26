import { API } from "./api.js";
import { parseClipTime } from "./clip-time.js";
import { confirmAction } from "./confirm-dialog.js";
import { errorHintHtml } from "./error-hints.js";
import { copyText } from "./job-actions.js";
import { projectKeptTranscript } from "./kept-transcript.js";
import { t, tCount } from "./i18n.js";
import { createDraftSaver, discardEarlierEdit, linesNotIn, windowTranscriptDraft } from "./review-drafts.js";
import { setButtonLoading, showToast } from "./toast.js";
import { errorState } from "./ui-states.js";
import { escapeHtml, formatTime } from "./utils.js";
export const TRANSCRIPT_PAGE_SIZE = 200;
const transcriptStates = new WeakMap();
// Every job page renders into the same root element, so pending saves are tracked by job name and
// each root remembers which job's editor is bound to it right now.
const transcriptSavesInFlight = new Set();
const boundTranscriptJobs = new WeakMap();

export function renderTranscript(transcript, error = null, earlier = null) {
  const segments = transcript?.segments || [];
  const note = earlier ? earlierEditNote(earlier.data, segments) : "";
  if (error) return note + errorState(errorHintHtml(error.message), { retryLabel: t("common.retry"), trustedHtml: true });
  if (!segments.length) return `${note}<div class="empty">${t("job.no_transcript")}</div>`;
  const backend = transcriptBackendLabel(transcript);
  return `${note}
    <section aria-label="${t("job.kept_transcript")}">
      <strong>${t("job.kept_transcript")}</strong>
      <p class="muted">${t("job.kept_transcript_help")}</p>
      <div class="scroll-list" data-kept-transcript></div>
    </section>
    <details><summary>${t("job.source_transcript")}</summary>
    <div class="transcript-editor">
      ${backend ? `<div class="transcript-backend"><strong>${t("job.transcript_backend")}</strong> ${backend}</div>` : ""}
      <div class="clip-toolbar">
        <button class="button primary" id="save-transcript" type="button">${t("job.save_transcript")}</button>
        ${segments.length > TRANSCRIPT_PAGE_SIZE ? `
          <div class="transcript-pagination" aria-label="${t("transcript.pagination")}">
            <button class="button compact-button" type="button" data-transcript-page="previous" disabled>${t("common.previous")}</button>
            <span data-transcript-page-label>1 / ${Math.ceil(segments.length / TRANSCRIPT_PAGE_SIZE)}</span>
            <button class="button compact-button" type="button" data-transcript-page="next">${t("common.next")}</button>
          </div>` : ""}
        <div id="transcript-editor-message"></div>
      </div>
      ${untimedLinesNote(segments)}
      <div class="scroll-list" data-transcript-list>${renderTranscriptRows(segments, 0)}</div>
      <script type="application/json" data-transcript-data>${safeJsonForHtml(segments)}</script>
    </div></details>
  `;
}

// An unsaved edit that does not say which saved transcript it was made in (see review-drafts.js) cannot be saved, only read:
// here is what it has and the editor does not, to copy from.
function earlierEditNote(lines, segments) {
  const missing = linesNotIn(segments, lines);
  const label = t(!missing.length ? "job.earlier_edit_nothing_new" : segments.length ? "job.earlier_edit_lines" : "job.earlier_edit_all_lines");
  const text = missing.map((line) => `${formatTime(line.start)}  ${String(line.text || "").trim()}`).join("\n");
  return `
    <section class="notice earlier-edit" data-earlier-edit aria-label="${t("job.earlier_edit")}">
      <strong>${t("job.earlier_edit")}</strong>
      <p>${t("job.earlier_edit_help")}</p>
      ${missing.length
    ? `<label>${label}<textarea readonly rows="${Math.min(missing.length, 6)}" data-earlier-edit-text>${escapeHtml(text)}</textarea></label>`
    : `<p>${label}</p>`}
      <div class="button-row">
        ${missing.length ? `<button class="button compact-button" type="button" data-copy-earlier-edit>${t("common.copy")}</button>` : ""}
        <button class="button compact-button" type="button" data-discard-earlier-edit>${t("job.earlier_edit_discard")}</button>
      </div>
    </section>`;
}

// Word times decide which words of a line a cut removes. Where some lines have none (the recogniser gave none, or the
// line was written anew), say what its captions do.
function untimedLinesNote(segments) {
  const untimed = segments.filter((segment) => String(segment.text || "").trim() && !segment.words?.length).length;
  return untimed && segments.some((segment) => segment.words?.length)
    ? `<p class="muted" data-untimed-lines>${tCount("job.transcript_untimed_lines", untimed)}</p>` : "";
}

function renderTranscriptRows(segments, page) {
  const start = page * TRANSCRIPT_PAGE_SIZE;
  return segments.slice(start, start + TRANSCRIPT_PAGE_SIZE).map((segment, offset) => {
    const index = start + offset;
    return `
        <div class="transcript-item editable-transcript" data-transcript-row data-motion-item data-motion-key="transcript:${index}">
          <button class="time transcript-seek" type="button" data-seek="${Number(segment.start || 0)}" title="${t("job.seek_to_time")}">${formatTime(segment.start)}</button>
          <textarea class="transcript-input" data-index="${index}" data-start="${Number(segment.start || 0)}" data-end="${Number(segment.end || segment.start || 0)}">${escapeHtml(segment.text || "")}</textarea>
        </div>
      `;
  }).join("");
}

function safeJsonForHtml(value) {
  return JSON.stringify(value).replace(/</g, "\\u003c");
}

function transcriptBackendLabel(transcript) {
  const rawBackend = String(transcript?.backend || "").trim();
  if (!rawBackend) return "";
  const backend = rawBackend.toLowerCase().startsWith("funasr")
    ? "FunASR"
    : rawBackend.toLowerCase().includes("whisper")
      ? "Faster-Whisper"
      : rawBackend === "cli" ? "Whisper CLI" : rawBackend;
  const details = [transcript?.model, transcript?.device]
    .filter(Boolean)
    .map((value) => escapeHtml(String(value)));
  return `<span class="badge optional">${escapeHtml(backend)}</span>${details.length ? ` <span class="muted">${details.join(" · ")}</span>` : ""}`;
}

// `versions` is shared with the page: `saved` names the saved transcript the rows were loaded from, and `held` the one
// that this window's own save (held by the server while a render runs) will leave. The server refuses an edit made in
// any other transcript, so a window that was left open cannot undo what another one saved. `draft` is shared with the page too:
// it tells this window's unsaved edit from another one's.
export function bindTranscriptEditor(root, jobName, reload, setEditing, seekPreview = () => {}, onTranscriptSaved = () => {}, versions = { saved: null, held: null }, draft = windowTranscriptDraft(jobName)) {
  initializeTranscriptState(root);
  const binding = { jobName };
  boundTranscriptJobs.set(root, binding);
  let sent = null;  // the text the last save request carried
  const draftSaver = createDraftSaver(jobName, "transcript", () => collectEditedTranscript(root), undefined, () => versions, draft.store);
  const send = () => {
    const segments = collectEditedTranscript(root);
    sent = JSON.stringify(segments);
    return API.updateTranscript(jobName, segments, versions.saved);
  };
  const save = async () => {
    try {
      return await send();
    } catch (error) {
      // The held edit was applied before the page heard of it: this one was made on top of it.
      if (!isVersionConflict(error) || !versions.held || error.payload.transcript_version !== versions.held) throw error;
      Object.assign(versions, { saved: versions.held, held: null });
      return send();
    }
  };
  const handler = async (e) => {
    const seekButton = e.target?.closest?.("[data-seek]");
    if (seekButton) {
      seekPreview(Number(seekButton.dataset.seek || 0));
      return;
    }
    if (e.target?.closest?.("#section-transcript [data-retry]")) {
      await reload();
      return;
    }
    const pageButton = e.target?.closest?.("[data-transcript-page]");
    if (pageButton) {
      changeTranscriptPage(root, pageButton.dataset.transcriptPage === "next" ? 1 : -1);
      return;
    }
    if (e.target?.closest?.("[data-copy-earlier-edit]")) {
      try {
        await copyText(root.querySelector("[data-earlier-edit-text]")?.value || "");
        showToast(t("report.copied"), "success");
      } catch {
        showToast(t("report.copy_failed"), "error");
      }
      return;
    }
    if (e.target?.closest?.("[data-discard-earlier-edit]")) {
      const confirmed = await confirmAction(t("job.earlier_edit_discard_confirm"), {
        title: t("job.earlier_edit_discard"),
        confirmLabel: t("job.earlier_edit_discard"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed || boundTranscriptJobs.get(root) !== binding) return;
      discardEarlierEdit(jobName);
      root.querySelector("[data-earlier-edit]")?.remove();
      return;
    }
    if (e.target.id === "reload-latest-transcript") {
      const confirmed = await confirmAction(t("job.transcript_version_discard_confirm"), {
        title: t("job.transcript_version_reload"),
        confirmLabel: t("job.transcript_version_reload"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed || boundTranscriptJobs.get(root) !== binding) return;
      draftSaver.cancel();
      draft.settle(null, versions.saved);
      await reload();
      return;
    }
    if (e.target.id !== "save-transcript") return;
    const button = e.target;
    setButtonLoading(button, true, t("common.loading"));
    transcriptSavesInFlight.add(jobName);
    // The message box and toasts are page-wide, so this save's result is reported only while its
    // job is still the one on screen. Back on this job, the page shows a held or failed save from
    // the server's state (showTranscriptSaveState).
    const shownHere = () => boundTranscriptJobs.get(root)?.jobName === jobName;
    try {
      const result = await save();
      if (result?.pending) {
        // HTTP 202: the server holds the edit while a render runs and applies it once the render
        // ends, so the local draft stays until the saved transcript matches it.
        versions.held = result.held_version || null;
        const kept = draft.holds(sent);
        if (kept && boundTranscriptJobs.get(root) === binding) draftSaver.flush();
        else if (kept) draft.store(kept.data, versions);  // the rows on the page can be those of another job by now
        if (shownHere()) {
          setTranscriptMessage(t("job.save_transcript_pending"));
          showToast(t("job.save_transcript_pending"), "info");
        }
        return;
      }
      // Saved (200): the response names the cuts versions just before and after this save, so an open clip
      // draft built on the earlier one can follow it (it rewrote cuts.json with the same clips).
      try { onTranscriptSaved(result); } catch { /* the transcript itself is saved */ }
      if (result?.transcript_version) Object.assign(versions, { saved: result.transcript_version, held: null });
      // Edits made while the save was on its way are not in it: they stay, unsaved. They are on the page if it is still
      // open, else in the draft it stored when it closed. That draft now builds on the transcript just saved. One that
      // another window stored stays as it is, and its save is checked against the transcript it was made in.
      const open = boundTranscriptJobs.get(root) === binding;
      const later = open ? collectEditedTranscript(root) : draft.holds(sent)?.data;
      if (later && JSON.stringify(later) !== sent) {
        const stored = open ? draftSaver.flush() : draft.store(later, versions);
        if (shownHere()) {
          const kept = stored ? `${t("job.save_transcript_preview")} ${t("job.transcript_unsaved_draft")}` : t("job.save_transcript_preview");
          setTranscriptMessage(kept);
          showToast(kept, "success");
        }
        await reload({ keepTranscriptEdits: true });
        return;
      }
      draftSaver.cancel();
      draft.settle(sent);
      if (shownHere()) {
        setTranscriptMessage(t("job.save_transcript_preview"));
        showToast(t("job.save_transcript_preview"), "success");
      }
      await reload();
    } catch (error) {
      if (shownHere() && isVersionConflict(error)) {
        const message = t("job.transcript_version_conflict");
        setTranscriptMessage(`${escapeHtml(message)} <button type="button" id="reload-latest-transcript" class="button compact-button">${escapeHtml(t("job.transcript_version_reload"))}</button>`, true);
        showToast(message, "error");
      } else if (shownHere()) {
        const message = saveFailureMessage("job.save_transcript_failed", error.message, error.payload?.error?.code);
        setTranscriptMessage(escapeHtml(message), true);
        showToast(message, "error");
      }
    } finally {
      transcriptSavesInFlight.delete(jobName);
      setButtonLoading(button, false);
      // The root may show another job by now; this recomputes the button for whichever job is bound.
      syncTranscriptSaveButton(root);
    }
  };
  const inputHandler = (e) => {
    if (e.target?.closest?.(".transcript-editor")) {
      setEditing(true);
      draft.typed();
      draftSaver.schedule();
      syncKeptTranscript(root);
      if (root.querySelector("#save-transcript")?.dataset.saveLocked) setTranscriptSaveLock(root, { locked: true, unsaved: true });
    }
  };
  const closed = new AbortController();
  window.addEventListener("storage", draft.keep, { signal: closed.signal });  // another window changed what is stored
  root.addEventListener("click", handler);
  root.addEventListener("input", inputHandler);
  return () => {
    closed.abort();
    root.removeEventListener("click", handler);
    root.removeEventListener("input", inputHandler);
    draftSaver.dispose();
    if (boundTranscriptJobs.get(root) === binding) boundTranscriptJobs.delete(root);
  };
}

// A video that another program has open is named in the language of the page, with what to do; for a save made here and for
// one the server held.
export function saveFailureMessage(prefix, message, code) {
  if (code === "video_in_use") return t("job.save_video_in_use");
  return `${t(prefix)}${code === "transcript_version_required" ? t("job.transcript_version_unknown") : message || ""}`;
}

function isVersionConflict(error) {
  return error.payload?.error?.code === "transcript_version_conflict";
}

// The API rejects transcript saves (HTTP 409) while the job is queued or processing, for example
// during the review re-render that "Save cuts" starts. Say so before the click: disable the button,
// show the reason, and note that unsaved edits stay in the local draft.
export function setTranscriptSaveLock(root, { locked = false, unsaved = false } = {}) {
  const button = root.querySelector("#save-transcript");
  if (!button) return;
  let note = root.querySelector("#transcript-save-lock");
  if (!locked) {
    if (button.dataset.saveLocked) {
      delete button.dataset.saveLocked;
      button.removeAttribute("aria-describedby");
    }
    note?.remove();
    syncTranscriptSaveButton(root);
    return;
  }
  button.dataset.saveLocked = "true";
  syncTranscriptSaveButton(root);
  if (!note) {
    note = document.createElement("span");
    note.id = "transcript-save-lock";
    note.className = "muted";
    note.setAttribute("role", "status");
    button.insertAdjacentElement("afterend", note);
  }
  const text = unsaved ? `${t("job.transcript_save_locked")} ${t("job.transcript_unsaved_draft")}` : t("job.transcript_save_locked");
  if (note.textContent !== text) note.textContent = text;
  button.setAttribute("aria-describedby", note.id);
}

// Two independent conditions disable Save transcript: the job lock above and a save request still in
// flight for the job shown. Whichever ends first must not re-enable the button, so both paths
// recompute it from both; another job's pending save never affects it.
function syncTranscriptSaveButton(root) {
  const button = root.querySelector("#save-transcript");
  if (!button) return;
  const jobName = boundTranscriptJobs.get(root)?.jobName;
  button.disabled = Boolean(button.dataset.saveLocked) || (jobName !== undefined && transcriptSavesInFlight.has(jobName));
}

function collectEditedTranscript(root = document) {
  const state = currentTranscriptState(root);
  if (state) {
    syncVisibleTranscriptRows(root, state);
    return state.segments.map((segment) => ({
      start: Number(segment.start),
      end: Number(segment.end),
      text: String(segment.text || "").trim(),
    }));
  }
  return Array.from(root.querySelectorAll("[data-transcript-row] .transcript-input")).map((input) => ({
    start: Number(input.dataset.start),
    end: Number(input.dataset.end),
    text: input.value.trim()
  }));
}

function initializeTranscriptState(root) {
  const data = root.querySelector?.("[data-transcript-data]");
  if (!data) return null;
  try {
    const segments = JSON.parse(data.textContent || "[]");
    const state = { segments: Array.isArray(segments) ? segments : [], page: 0, data };
    transcriptStates.set(root, state);
    return state;
  } catch {
    return null;
  }
}

function syncVisibleTranscriptRows(root, state) {
  for (const input of root.querySelectorAll("[data-transcript-row] .transcript-input")) {
    const index = Number(input.dataset.index);
    if (!Number.isInteger(index) || !state.segments[index]) continue;
    state.segments[index] = {
      ...state.segments[index],
      // Edited prose no longer has a trustworthy word-to-text alignment here; the server works it out when it is saved.
      ...(input.value.trim() !== String(state.segments[index].text || "").trim() ? { words: [] } : {}),
      start: Number(input.dataset.start),
      end: Number(input.dataset.end),
      text: input.value.trim(),
    };
  }
}

function changeTranscriptPage(root, delta) {
  const state = currentTranscriptState(root);
  if (!state) return;
  syncVisibleTranscriptRows(root, state);
  const pageCount = Math.max(1, Math.ceil(state.segments.length / TRANSCRIPT_PAGE_SIZE));
  state.page = Math.max(0, Math.min(pageCount - 1, state.page + delta));
  const list = root.querySelector("[data-transcript-list]");
  if (list) list.innerHTML = renderTranscriptRows(state.segments, state.page);
  const label = root.querySelector("[data-transcript-page-label]");
  if (label) label.textContent = `${state.page + 1} / ${pageCount}`;
  const previous = root.querySelector('[data-transcript-page="previous"]');
  const next = root.querySelector('[data-transcript-page="next"]');
  if (previous) previous.disabled = state.page === 0;
  if (next) next.disabled = state.page >= pageCount - 1;
}

function setTranscriptMessage(message, isError = false) {
  const box = document.getElementById("transcript-editor-message");
  if (!box) return;
  box.innerHTML = `<div class="${isError ? "error" : "notice"}">${message}</div>`;
}

// Shows the server's state for a save it held during a render (GET /jobs/<name> "transcript_save").
export function showTranscriptSaveState(state) {
  const box = document.getElementById("transcript-editor-message");
  if (!box || !state) return;
  if (state.state === "failed") {
    setTranscriptMessage(escapeHtml(saveFailureMessage("job.save_transcript_failed", state.error, state.code)), true);
  } else if (state.state === "pending" || state.state === "applying") {
    setTranscriptMessage(t("job.save_transcript_pending"));
  } else if (state.state === "applied" && box.textContent.trim() === t("job.save_transcript_pending")) {
    setTranscriptMessage(t("job.save_transcript_preview"));
  }
}
export const collectEditedTranscriptForTest = collectEditedTranscript;

function currentTranscriptState(root) {
  const state = transcriptStates.get(root);
  return state && state.data === root.querySelector?.("[data-transcript-data]")
    ? state : initializeTranscriptState(root);
}

export function syncKeptTranscript(root) {
  const box = root.querySelector?.("[data-kept-transcript]");
  const state = currentTranscriptState(root);
  if (!box || !state) return;
  syncVisibleTranscriptRows(root, state);
  const clips = Array.from(root.querySelectorAll("[data-clip-row]")).map((row) => {
    const content = row.querySelector('[data-field="content"]');
    return {
      start: parseClipTime(row.querySelector('[data-field="start"]')?.value),
      end: parseClipTime(row.querySelector('[data-field="end"]')?.value),
      keep: row.querySelector('[data-field="keep"]')?.checked !== false,
      subtitle_override: content?.dataset.subtitleOverride === "1" || content?.value.trim() !== String(content?.dataset.original || "").trim(),
      subtitle_text: content?.value || "",
    };
  });
  const projected = projectKeptTranscript(state.segments, clips);
  box.innerHTML = projected.length ? projected.map((segment) => `<div class="transcript-item">
    <span class="time">${formatTime(segment.start)}–${formatTime(segment.end)}</span>
    <span>${escapeHtml(segment.text)}${segment.partial ? `<small class="muted"> (${t("job.partial_transcript")})</small>` : ""}</span>
  </div>`).join("") : `<p class="muted">${t("job.no_kept_transcript")}</p>`;
}
