const PREFIX = "video-automation.review-draft.v1";

function storageKey(jobName, kind) {
  return `${PREFIX}:${encodeURIComponent(jobName)}:${kind}`;
}

function isCuts(kind) {
  return kind === "cuts";
}

// Storage can be missing or disabled (private mode, strict settings). Preserve the
// historical best-effort behaviour: failed storage access becomes a no-op, not a throw.
const NOOP_STORAGE = {
  getItem() { return null; },
  setItem() {},
  removeItem() {},
};

function builtinStorage(which) {
  try {
    const store = globalThis[which];
    if (!store || typeof store.getItem !== "function") return NOOP_STORAGE;
    return store;
  } catch {
    return NOOP_STORAGE;
  }
}

function resolveStorage(kind, storage) {
  // An explicitly supplied storage is always used verbatim: no kind-based default and
  // no legacy localStorage fallback (important for tests and embedded hosts).
  if (storage != null) return storage;
  return builtinStorage(isCuts(kind) ? "sessionStorage" : "localStorage");
}

function safeGet(store, key) {
  try { return store.getItem(key); } catch { return null; }
}

function safeSet(store, key, value) {
  try { store.setItem(key, value); return true; } catch { return false; }
}

function safeRemove(store, key) {
  try { store.removeItem(key); } catch { /* ignore */ }
}

function parseDraft(raw, jobName, kind) {
  if (!raw) return null;
  let draft;
  try { draft = JSON.parse(raw); } catch { return null; }
  if (!draft || draft.job_name !== jobName || draft.kind !== kind) return null;
  return draft;
}

const CUTS_VERSION_RE = /^[0-9a-f]{64}$/;

export function isCutsVersion(value) {
  return typeof value === "string" && CUTS_VERSION_RE.test(value);
}

// Confirmed moves of a job's saved cuts from one version to the next that this window may follow: a transcript
// save that only rewrote the clips' transcript text, or this window's own clip save. A cuts draft built on `from`
// is just as valid on `to`, so a draft written later with the old base (by a draft-saver timer scheduled before
// the move, say) is filed under the newest base. Kept in this window's memory only, per job.
const cutsBaseMoves = new Map();

function currentCutsBase(jobName, baseVersion) {
  const moves = cutsBaseMoves.get(jobName);
  let base = baseVersion;
  for (let step = 0; moves && step < 64 && moves.has(base); step += 1) base = moves.get(base);
  return base;
}

/**
 * Move this window's cuts draft for `jobName` from `fromVersion` to `toVersion`, and remember the move for drafts
 * written later. Call only after the server confirmed that `toVersion` followed `fromVersion` with no other change
 * in between. A draft on any other base is left as it is (its next save gets 409). Returns true if a stored draft
 * was moved.
 */
export function rebaseCutsDraft(jobName, fromVersion, toVersion, storage = undefined) {
  if (!isCutsVersion(fromVersion) || !isCutsVersion(toVersion) || fromVersion === toVersion) return false;
  if (!cutsBaseMoves.has(jobName)) cutsBaseMoves.set(jobName, new Map());
  cutsBaseMoves.get(jobName).set(fromVersion, toVersion);
  const key = storageKey(jobName, "cuts");
  const store = resolveStorage("cuts", storage);
  const draft = parseDraft(safeGet(store, key), jobName, "cuts");
  if (!draft || !Array.isArray(draft.data) || draft.base_version !== fromVersion) return false;
  return safeSet(store, key, JSON.stringify({ ...draft, base_version: currentCutsBase(jobName, toVersion) }));
}

export function saveReviewDraft(jobName, kind, data, storage = undefined, baseVersion = null) {
  const key = storageKey(jobName, kind);
  const store = resolveStorage(kind, storage);
  const explicit = storage != null;
  if (isCuts(kind) && baseVersion != null) baseVersion = currentCutsBase(jobName, baseVersion);

  if (isCuts(kind) && !explicit && baseVersion == null) {
    const existing = parseDraft(safeGet(store, key), jobName, kind);
    if (existing && existing.base_version != null) {
      // Never silently strip the server binding of a draft this window already saved.
      return existing;
    }
  }

  const draft = {
    job_name: jobName,
    kind,
    data,
    updated_at: new Date().toISOString(),
  };
  // base_version belongs to cuts only. A transcript draft names the transcript it was made in, see transcript-editor.js.
  // No server lookup exists here: a null baseVersion leaves an old draft unversioned
  // (the server will reject it) instead of adopting whatever version is current now.
  if (isCuts(kind) && baseVersion != null) draft.base_version = baseVersion;
  if (kind === "transcript" && baseVersion?.saved) {
    draft.transcript_versions = { saved: baseVersion.saved, held: baseVersion.held || null };
    const { earlier } = loadTranscriptDrafts(jobName, storage);
    if (earlier) draft.earlier = earlier;
  }
  safeSet(store, key, JSON.stringify(draft));
  return draft;
}

export function loadReviewDraft(jobName, kind, storage = undefined) {
  const key = storageKey(jobName, kind);
  const store = resolveStorage(kind, storage);
  let raw = safeGet(store, key);

  if (!raw && isCuts(kind) && storage == null) {
    // Legacy cuts drafts were written to localStorage. Consult that shared key only
    // when this window has no session entry at all; explicit storages never fall back.
    raw = safeGet(builtinStorage("localStorage"), key);
  }

  const draft = parseDraft(raw, jobName, kind);
  if (!draft || !Array.isArray(draft.data)) return null;
  // An unversioned legacy draft keeps having no base_version; a versioned one follows confirmed moves only.
  if (isCuts(kind) && draft.base_version != null) {
    const base = currentCutsBase(jobName, draft.base_version);
    if (base !== draft.base_version) return { ...draft, base_version: base };
  }
  return draft;
}

export function clearReviewDraft(jobName, kind, storage = undefined) {
  const key = storageKey(jobName, kind);
  const store = resolveStorage(kind, storage);
  if (isCuts(kind) && storage == null && safeGet(builtinStorage("localStorage"), key) !== null) {
    // Hide an old shared draft in this window without changing another window's data.
    safeSet(store, key, "null");
  } else {
    safeRemove(store, key);
  }
}

// A transcript draft names the saved transcript it was made in. One from before drafts did is the `earlier` edit here: nobody
// can tell what saving it would undo, so it never goes into the editor or gets a version. There is one place per job for all
// windows, so a newer draft keeps the earlier edit inside it, and leaves it there when it is dropped itself.
export function loadTranscriptDrafts(jobName, storage = undefined) {
  const stored = loadReviewDraft(jobName, "transcript", storage);
  const named = Boolean(stored?.transcript_versions?.saved);
  const earlier = named ? stored.earlier : stored;
  return { draft: named ? stored : null, earlier: Array.isArray(earlier?.data) ? earlier : null };
}

function keepOnly(jobName, draft, storage) {
  if (draft) safeSet(resolveStorage("transcript", storage), storageKey(jobName, "transcript"), JSON.stringify(draft));
  else clearReviewDraft(jobName, "transcript", storage);
}

export function clearTranscriptDraft(jobName, storage = undefined) {
  keepOnly(jobName, loadTranscriptDrafts(jobName, storage).earlier, storage);
}

export function discardEarlierEdit(jobName, storage = undefined) {
  const { draft } = loadTranscriptDrafts(jobName, storage);
  keepOnly(jobName, draft && { ...draft, earlier: undefined }, storage);
}

function sameLine(item, segment) {
  return Math.abs(Number(item?.start) - Number(segment?.start)) < 0.0005
    && Math.abs(Number(item?.end) - Number(segment?.end)) < 0.0005
    && String(item?.text || "").trim() === String(segment?.text || "").trim();
}

/** The lines of an edit that are not among `segments`. */
export function linesNotIn(segments, lines) {
  return lines.filter((line, index) => !sameLine(line, segments[index]) && !segments.some((segment) => sameLine(line, segment)));
}

// A transcript draft may be dropped only after the server confirms that a deferred save finished
// ("applied"), and only if the saved transcript still holds exactly the draft's edits. Matching text
// alone is not enough: a failed apply can leave transcript.json written while later steps never ran.
export function transcriptDraftConfirmed(draft, segments, saveState) {
  if (saveState?.state !== "applied") return false;
  if (!Array.isArray(draft) || !Array.isArray(segments) || draft.length !== segments.length) return false;
  return draft.every((item, index) => sameLine(item, segments[index]));
}

export function createDraftSaver(jobName, kind, readData, delay = 250, readBaseVersion = () => null) {
  let timer = null;
  let pendingBase = null;

  const captureBase = () => {
    try {
      const value = readBaseVersion();
      return value == null ? null : value;
    } catch {
      return null;
    }
  };

  const flush = () => {
    // Decision: capture the base when scheduling, not when the timer fires. An old
    // pending timer must not adopt a newer view's server version (that would rebase a
    // draft onto a version its data was never built against). An explicit flush with
    // no timer waiting may capture the current version; while a schedule is pending we
    // deliberately reuse the captured one.
    const baseVersion = timer !== null ? pendingBase : captureBase();
    clearTimeout(timer);
    timer = null;
    pendingBase = null;
    saveReviewDraft(jobName, kind, readData(), undefined, baseVersion);
  };

  const schedule = () => {
    const baseVersion = captureBase();
    clearTimeout(timer);
    timer = setTimeout(flush, delay);
    pendingBase = baseVersion;
  };

  const cancel = () => {
    clearTimeout(timer);
    timer = null;
    pendingBase = null;
  };

  const dispose = () => {
    if (timer) flush();
  };

  return { schedule, flush, cancel, dispose };
}
