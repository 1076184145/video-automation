import { API, isAbortError } from "./api.js";
import { t } from "./i18n.js";
import { clearTranscriptDraft, discardEarlierEdit, loadTranscriptDrafts, transcriptDraftConfirmed } from "./review-drafts.js";
import { isTerminal, jobName } from "./utils.js";

export async function loadJobFile(jobName, files, filename, options = {}) {
  if (!files.has(filename)) return null;
  try {
    return await API.getJobFile(jobName, filename, options);
  } catch (error) {
    if (isAbortError(error, options.signal)) throw error;
    return null;
  }
}

// The transcript with its version. If the version is not known, a save could undo a newer transcript: then the page gets the
// error, and no text to edit.
export async function loadTranscript(jobName, files, options = {}) {
  if (!files.has("transcript.json")) return null;
  try {
    const snapshot = await API.getTranscriptSnapshot(jobName, options);
    if (!snapshot?.transcript_version) throw new Error(t("job.transcript_version_unknown"));
    return snapshot;
  } catch (error) {
    if (isAbortError(error, options.signal)) throw error;
    return { transcript: null, transcript_version: null, error };
  }
}

// What the transcript section shows. The editor has the saved transcript, or the unsaved edit of it that this computer keeps;
// `versions.saved` names the saved transcript this text was made in, and is null only if there is no text. An `earlier` edit
// that names none is shown beside it. `own` (windowTranscriptDraft) is what the page knows of the unsaved edit: one that another
// window stored since the page was opened does not take the place of what is shown.
export function transcriptSources(jobName, snapshot, saveState = null, own = null) {
  let { draft, earlier } = loadTranscriptDrafts(jobName);
  if (own) draft = own.holds();
  const saved = snapshot?.transcript ?? null;
  // The server confirmed the deferred save, and the saved transcript holds exactly these edits.
  if (draft && transcriptDraftConfirmed(draft.data, saved?.segments, saveState)) {
    if (own) own.settle();
    else clearTranscriptDraft(jobName);
    draft = null;
  }
  if (earlier && transcriptDraftConfirmed(earlier.data, saved?.segments, saveState)) {
    discardEarlierEdit(jobName);
    earlier = null;
  }
  return {
    draft,
    earlier,
    transcript: draft ? { ...saved, segments: draft.data } : saved,
    versions: { saved: snapshot?.transcript_version || null, held: null, ...draft?.transcript_versions },
    error: draft ? null : snapshot?.error || null,
  };
}

// For a job that has no transcript, so that the page knows no version: what the server calls that. Null if it has got one.
export async function versionWithoutTranscript(jobName, options = {}) {
  const snapshot = await API.getTranscriptSnapshot(jobName, options);
  return snapshot?.transcript ? null : snapshot?.transcript_version || null;
}

export async function loadHealthSafe(options = {}) {
  try {
    return await API.getHealth({ ...options, timeout: 5000, retries: 0 });
  } catch (error) {
    if (isAbortError(error, options.signal)) throw error;
    return null;
  }
}

export function parseEventPayload(event) {
  try {
    return JSON.parse(event.data || "{}");
  } catch {
    return {};
  }
}

export function isJobEventForName(job, name) {
  return Boolean(job?.job_dir) && jobName(job) === name;
}

export function shouldApplyLiveJobEvent(runtimeStale) {
  return !runtimeStale;
}

// A job page keeps listening while its job is finished and idle, so work started elsewhere (another
// tab, an API client, an automation) shows at once. Events that still show the job finished are left
// alone, as when the page did not listen: its own Save and Approve re-render it themselves.
export function isIdleFinishedJobEvent(pageStatus, pageRuntimeActive, eventStatus) {
  return isTerminal(pageStatus) && !pageRuntimeActive && isTerminal(eventStatus);
}

export function isTypingTarget(target) {
  return Boolean(target?.closest?.("input, textarea, select, button, a, [contenteditable='true']"));
}
