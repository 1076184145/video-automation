import { API, isAbortError } from "./api.js";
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

// The transcript with its version. Without an answer the version is not known, and a save that names none could undo a
// newer transcript: then the page gets the error, not the file alone, and a version that matches no saved transcript.
export async function loadTranscript(jobName, files, options = {}) {
  if (!files.has("transcript.json")) return null;
  try {
    return await API.getTranscriptSnapshot(jobName, options);
  } catch (error) {
    if (isAbortError(error, options.signal)) throw error;
    return { transcript: null, transcript_version: "not loaded", error };
  }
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
