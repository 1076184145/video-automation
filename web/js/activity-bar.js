import { API, isAbortError } from "./api.js";
import { refreshVisibleFiles, sessionFetch } from "./session-auth.js";
import { bindQueuePanel, renderQueuePanel, shouldUpdateQueue } from "./automation.js";
import { eventHub } from "./event-hub.js";
import { groupVideos, videoNeedsYou, videoPhase } from "./flow.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { basename, escapeHtml, jobName, progressForJob, stageForStatus, statusLabelKey } from "./utils.js";

// Persistent activity bar under every page: a one-line summary (what is running, how far), and on demand a
// Queue tab (reorder, pause, cancel, rerun a stage) and a Log tab that tails one job's job.log by polling
// GET /jobs/<job>/log?offset=N&log_id=<file>. Pages open it on a job's log with a `data-open-log="<job>"` button or a
// `va:show-log` event; it reports how many videos wait for the creator with a `va:needs-you` event (the Home badge).

const STORAGE_KEY = "videoAutomationActivityBar";
const QUEUE_POLL_MS = 2000;
const QUEUE_IDLE_POLL_MS = 6000;
const LOG_POLL_MS = 2000;
const JOBS_POLL_MS = 60000;
const LOG_TAIL_BYTES = 64 * 1024;
const LOG_KEEP_CHARS = 256 * 1024;
const LOG_JOB_LIMIT = 30;

// Why the Log tab shows the job it does, weakest reason first. `final` is the user's own choice, or the dock's once
// the queue has answered.
const PICK = { none: 0, waiting: 1, newest: 2, page: 3, running: 4, final: 5 };

export function installActivityBar(root) {
  if (!root) return () => {};
  const saved = readSaved();
  const state = {
    expanded: saved.expanded === true,
    tab: saved.tab === "log" ? "log" : "queue",
    queue: { paused: false, items: [] },
    queueKey: "",
    queueError: "",
    queueLoaded: false,
    jobs: new Map(),
    jobsLoaded: false,
    jobsFailed: false,
    needsYou: -1,
    log: createLogState(),
    logPick: PICK.none,
  };
  let queueTimer = null;
  let logTimer = null;
  let jobsTimer = null;
  let eventUnsubscribers = [];
  let queueVersion = 0;
  let logPoll = 0;
  let renderedLogText = null;

  root.innerHTML = shellHtml();
  const strip = root.querySelector("[data-activity-strip]");
  const panel = root.querySelector("[data-activity-panel]");
  const queueMount = root.querySelector("[data-activity-queue]");
  const logMount = root.querySelector("[data-activity-log]");
  const unbindQueue = bindQueuePanel(queueMount, loadQueue);

  function save() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ expanded: state.expanded, tab: state.tab }));
    } catch {}
  }

  function shellHtml() {
    return `
      <div class="activity-strip" data-activity-strip></div>
      <div class="activity-panel" id="activity-panel" data-activity-panel hidden>
        <div class="activity-panel-body" data-activity-queue role="tabpanel" id="activity-tabpanel-queue" aria-labelledby="activity-tab-queue"></div>
        <div class="activity-panel-body activity-log" data-activity-log role="tabpanel" id="activity-tabpanel-log" aria-labelledby="activity-tab-log" hidden></div>
      </div>`;
  }

  function activeItems() {
    return (state.queue.items || []).filter((item) => !["completed", "canceled"].includes(item.status));
  }

  function jobTitle(name) {
    const job = state.jobs.get(name);
    return job ? basename(job.source_path) || name : name;
  }

  function renderStrip() {
    const items = activeItems();
    const running = items.find((item) => item.status === "running");
    const failed = items.filter((item) => item.status === "failed").length;
    let summary = "";
    if (running) {
      const job = state.jobs.get(running.job_name) || null;
      const stage = job?.current_stage || stageForStatus(job?.status) || running.retry_stage || "";
      const percent = job ? progressForJob(job) : 0;
      summary = `
        <span class="activity-dot live" aria-hidden="true"></span>
        <a class="activity-title" href="#/jobs/${encodeURIComponent(running.job_name || "")}">${escapeHtml(jobTitle(running.job_name || running.id))}</a>
        ${stage ? `<span class="activity-stage">${escapeHtml(t(`stage.${stage}`))}</span>` : ""}
        ${job ? `<span class="activity-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-label="${escapeHtml(t("activity.progress"))}"><i style="width:${percent}%"></i></span><span class="activity-percent">${percent}%</span>` : ""}`;
    } else if (state.queue.paused) {
      summary = `<span class="activity-dot paused" aria-hidden="true"></span><span>${t("activity.paused")}</span>`;
    } else if (items.length) {
      summary = `<span class="activity-dot" aria-hidden="true"></span><span>${t("activity.waiting").replace("{count}", String(items.length))}</span>`;
    } else {
      summary = `<span class="activity-dot ok" aria-hidden="true"></span><span class="muted">${t("activity.idle")}</span>`;
    }
    const tab = (id, iconName, label, count = "") => `
      <button class="activity-tab" type="button" role="tab" id="activity-tab-${id}" aria-controls="activity-tabpanel-${id}"
        aria-selected="${state.expanded && state.tab === id ? "true" : "false"}" data-activity-tab="${id}">
        ${icon(iconName)}<span>${label}</span>${count}
      </button>`;
    const queueCount = items.length ? `<span class="activity-count${failed ? " failed" : ""}">${items.length}</span>` : "";
    strip.innerHTML = `
      <div class="activity-tabs" role="tablist" aria-label="${t("activity.title")}">
        ${tab("queue", "queue", t("activity.queue"), queueCount)}
        ${tab("log", "log", t("activity.log"))}
      </div>
      <div class="activity-summary" aria-live="polite">${summary}</div>
      <button class="activity-toggle" type="button" data-activity-toggle aria-expanded="${state.expanded}" aria-controls="activity-panel"
        title="${state.expanded ? t("activity.collapse") : t("activity.expand")}" aria-label="${state.expanded ? t("activity.collapse") : t("activity.expand")}">
        ${icon(state.expanded ? "chevron_down" : "chevron_up")}
      </button>`;
  }

  function renderPanel() {
    panel.hidden = !state.expanded;
    document.body.classList.toggle("activity-expanded", state.expanded);
    queueMount.hidden = state.tab !== "queue";
    logMount.hidden = state.tab !== "log";
    if (!state.expanded) return;
    if (state.tab === "queue") renderQueue(true);
    else renderLogPanel();
  }

  function renderQueue(force = false) {
    if (!state.expanded || state.tab !== "queue") return;
    const key = state.queueKey;
    if (!force && !shouldUpdateQueue(queueMount.dataset.renderedKey || "", key, Boolean(queueMount.innerHTML.trim()))) return;
    queueMount.dataset.renderedKey = key;
    if (state.queueError && !(state.queue.items || []).length) {
      queueMount.innerHTML = `<div class="error activity-error">${escapeHtml(state.queueError)}</div>`;
      return;
    }
    const queue = {
      ...state.queue,
      items: (state.queue.items || []).map((item) => ({ ...item, job_title: item.job_name ? jobTitle(item.job_name) : "" })),
    };
    queueMount.innerHTML = renderQueuePanel(queue);
  }

  async function loadQueue() {
    const version = ++queueVersion;
    try {
      const next = await API.getQueue({ timeout: 8000, retries: 0 });
      if (version !== queueVersion) return;
      state.queue = next && typeof next === "object" ? next : { paused: false, items: [] };
      state.queueError = "";
      state.queueLoaded = true;
    } catch (error) {
      if (version !== queueVersion || isAbortError(error)) return;
      state.queueError = error?.message || t("common.error");
    }
    state.queueKey = JSON.stringify([state.queue, state.queueError]);
    renderStrip();
    renderQueue();
    scheduleQueue();
    if (state.tab === "log" && state.expanded) syncLogOptions();
  }

  function scheduleQueue() {
    clearTimeout(queueTimer);
    if (document.visibilityState !== "visible") return;
    const busy = state.expanded || activeItems().length > 0;
    queueTimer = setTimeout(loadQueue, busy ? QUEUE_POLL_MS : QUEUE_IDLE_POLL_MS);
  }

  // ----- jobs (titles, needs-you count, log choices) -----

  function mergeJobs(list, { replace = false } = {}) {
    if (replace) {
      const previous = state.jobs;
      state.jobs = new Map();
      for (const job of list) {
        const name = jobName(job);
        state.jobs.set(name, { ...(previous.get(name) || {}), ...job, files: job.files || previous.get(name)?.files });
      }
      state.jobsLoaded = true;
    } else {
      for (const job of list) {
        const name = jobName(job);
        const current = state.jobs.get(name);
        const currentVersion = Number(current?.state_version || 0);
        const nextVersion = Number(job.state_version || 0);
        if (current && currentVersion > 0 && (nextVersion === 0 || currentVersion > nextVersion)) continue;
        state.jobs.set(name, { ...(current || {}), ...job, files: job.files || current?.files });
      }
    }
    publishNeedsYou();
  }

  function publishNeedsYou() {
    const count = groupVideos([...state.jobs.values()]).filter((video) => videoNeedsYou(videoPhase(video))).length;
    if (count === state.needsYou) return;
    state.needsYou = count;
    window.dispatchEvent(new CustomEvent("va:needs-you", { detail: { count } }));
  }

  async function loadJobs() {
    try {
      const jobs = await API.getJobs({ timeout: 15000, retries: 0 });
      if (Array.isArray(jobs)) mergeJobs(jobs, { replace: true });
      renderStrip();
    } catch {
      state.jobsFailed = true;
    }
    if (state.tab === "log" && state.expanded) syncLogOptions();
  }

  function startEvents() {
    if (eventUnsubscribers.length || document.visibilityState !== "visible") return;
    eventUnsubscribers = [
      eventHub.subscribe("hello", (payload) => {
        if (Array.isArray(payload?.jobs)) mergeJobs(payload.jobs, { replace: true });
        renderStrip();
        if (state.tab === "log" && state.expanded) syncLogOptions();
      }),
      eventHub.subscribe("job", (job) => {
        if (!job?.job_dir) return;
        mergeJobs([job]);
        renderStrip();
        if (state.tab === "log" && state.expanded && jobName(job) === state.log.job) renderLogMeta();
      }),
    ];
  }

  function stopEvents() {
    eventUnsubscribers.forEach((unsubscribe) => unsubscribe());
    eventUnsubscribers = [];
  }

  // ----- log tail -----

  function logChoices() {
    const names = [];
    const add = (name) => {
      if (name && !names.includes(name) && names.length < LOG_JOB_LIMIT) names.push(name);
    };
    if (state.log.job) add(state.log.job);
    for (const item of activeItems()) add(item.job_name);
    const pageJob = currentPageJob();
    if (pageJob) add(pageJob);
    newestJobs().forEach((job) => add(jobName(job)));
    return names;
  }

  function newestJobs() {
    return [...state.jobs.values()].sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  }

  /** The log to show when nobody chose one, and why: the running job, else the open page's, else the newest. */
  function defaultLogJob() {
    const items = activeItems().filter((item) => item.job_name);
    const running = items.find((item) => item.status === "running");
    if (running) return { job: running.job_name, pick: PICK.running };
    const pageJob = currentPageJob();
    if (pageJob) return { job: pageJob, pick: PICK.page };
    const newest = newestJobs()[0];
    if (newest) return { job: jobName(newest), pick: PICK.newest };
    // An entry that only waits in the queue may have no log yet: it counts once the job list has nothing better.
    if (items.length && (state.jobsLoaded || state.jobsFailed)) return { job: items[0].job_name, pick: PICK.waiting };
    return { job: "", pick: PICK.none };
  }

  /**
   * Pick the log to show while the dock starts up; true when that changed the job. The queue, the job list and the
   * event stream answer in any order, so an early pick is provisional: it shows at once, and a better reason
   * replaces it until the queue has answered. After that, and after any choice by the user, refreshes keep the job.
   */
  function autoPickLogJob({ render = true } = {}) {
    if (state.logPick === PICK.final) return false;
    const { job, pick } = defaultLogJob();
    const better = pick > state.logPick || (pick === PICK.page && state.logPick === PICK.page);
    const changed = better && job !== state.log.job;
    if (better) state.logPick = pick;
    if (state.queueLoaded && state.logPick > (state.jobsLoaded ? PICK.none : PICK.waiting)) state.logPick = PICK.final;
    if (changed) selectLogJob(job, { render });
    return changed;
  }

  /** The user's own choice, which no later answer overrides. */
  function chooseLogJob(name, options) {
    state.logPick = PICK.final;
    selectLogJob(name, options);
  }

  function renderLogPanel() {
    autoPickLogJob({ render: false });
    const choices = state.log.job ? logChoices() : [];
    logMount.innerHTML = `
      <div class="activity-log-head">
        <label class="activity-log-job">
          <span class="sr-only">${t("activity.log_job")}</span>
          <select data-log-job aria-label="${t("activity.log_job")}">
            ${choices.length ? choices.map((name) => `<option value="${escapeHtml(name)}" ${name === state.log.job ? "selected" : ""}>${escapeHtml(jobTitle(name))}</option>`).join("") : `<option value="">${t("activity.log_no_jobs")}</option>`}
          </select>
        </label>
        <label class="activity-follow"><input type="checkbox" data-log-follow ${state.log.follow ? "checked" : ""} /> ${t("activity.log_follow")}</label>
        <span class="activity-log-meta" data-log-meta></span>
        ${state.log.job ? `<a class="button compact-button" href="${API.jobFileUrl(state.log.job, "job.log", true)}" download>${icon("download")}${t("activity.log_download")}</a>` : ""}
      </div>
      <pre class="activity-log-text" data-log-text tabindex="0" aria-label="${t("activity.log")}" aria-live="off"></pre>`;
    renderLogText(true);
    renderLogMeta();
    void refreshVisibleFiles();
    pollLog();
  }

  function syncLogOptions() {
    // A Log tab restored open on reload renders before the queue and jobs arrive, with no job to tail yet. A new
    // pick renders the whole panel, options included, and starts polling.
    if (autoPickLogJob() || !state.log.job) return;
    const select = logMount.querySelector("[data-log-job]");
    if (!select) return;
    const choices = logChoices();
    const current = Array.from(select.options).map((option) => option.value).join("\n");
    if (current === choices.join("\n")) return;
    select.innerHTML = choices.map((name) => `<option value="${escapeHtml(name)}" ${name === state.log.job ? "selected" : ""}>${escapeHtml(jobTitle(name))}</option>`).join("");
  }

  function renderLogMeta() {
    const meta = logMount.querySelector("[data-log-meta]");
    if (!meta) return;
    const job = state.jobs.get(state.log.job);
    const parts = [];
    if (job?.status) parts.push(t(statusLabelKey(job.status)));
    if (state.log.size > 0) parts.push(formatBytes(state.log.size));
    if (state.log.error) parts.push(state.log.error);
    meta.textContent = parts.join(" · ");
  }

  function renderLogText(scroll = false) {
    const target = logMount.querySelector("[data-log-text]");
    if (!target) return;
    if (!state.log.job) {
      target.textContent = t("activity.log_pick");
      target.dataset.rendered = "";
      return;
    }
    if (state.log.text) {
      // Poll ticks without new bytes keep the rendered lines (and the reader's selection) as they are.
      if (target.dataset.rendered !== "lines" || renderedLogText !== state.log.text) {
        target.innerHTML = renderLogLines(state.log.text);
        target.dataset.rendered = "lines";
        renderedLogText = state.log.text;
      }
    } else {
      target.textContent = state.log.loaded ? t("activity.log_empty") : t("common.loading");
      target.dataset.rendered = "";
    }
    if (state.log.follow || scroll) target.scrollTop = target.scrollHeight;
  }

  function selectLogJob(name, { render = true } = {}) {
    if (name === state.log.job && state.log.loaded) return;
    state.log = { ...createLogState(), follow: state.log.follow, job: name || "" };
    if (render && state.expanded && state.tab === "log") renderLogPanel();
  }

  async function pollLog() {
    clearTimeout(logTimer);
    if (!state.expanded || state.tab !== "log" || !state.log.job || document.visibilityState !== "visible") return;
    // Only the latest poll counts. One still in flight when the job changes or the panel renders again must neither
    // apply its bytes (a second time) nor schedule the next poll (a second loop).
    const poll = ++logPoll;
    const token = state.log.token;
    const stale = () => poll !== logPoll || state.log.token !== token;
    try {
      const chunk = await fetchLogChunk(state.log.job, state.log);
      if (stale()) return;
      applyLogChunk(state.log, chunk);
      state.log.error = "";
    } catch (error) {
      if (stale()) return;
      state.log.loaded = true;
      state.log.error = error?.status === 404 ? t("activity.log_missing") : (error?.message || t("common.error"));
    }
    renderLogText();
    renderLogMeta();
    logTimer = setTimeout(pollLog, LOG_POLL_MS);
  }

  // ----- events -----

  const handleStripClick = (event) => {
    const tabButton = event.target.closest?.("[data-activity-tab]");
    if (tabButton) {
      const tab = tabButton.dataset.activityTab;
      if (state.expanded && state.tab === tab) {
        setExpanded(false);
      } else {
        state.tab = tab;
        setExpanded(true);
      }
      return;
    }
    if (event.target.closest?.("[data-activity-toggle]")) setExpanded(!state.expanded);
  };

  const handleLogChange = (event) => {
    if (event.target.matches?.("[data-log-job]")) chooseLogJob(event.target.value);
    if (event.target.matches?.("[data-log-follow]")) {
      state.log.follow = event.target.checked;
      if (state.log.follow) renderLogText(true);
    }
  };

  const handleOpenLog = (event) => {
    const trigger = event.target.closest?.("[data-open-log]");
    if (!trigger) return;
    event.preventDefault();
    openLog(trigger.dataset.openLog || "");
  };

  const handleShowLog = (event) => openLog(String(event.detail?.job || ""));
  const handleShowQueue = () => {
    state.tab = "queue";
    setExpanded(true);
  };

  function openLog(name) {
    state.tab = "log";
    if (name) chooseLogJob(name, { render: false });
    setExpanded(true, { force: true });
  }

  function setExpanded(expanded, { force = false } = {}) {
    const changed = state.expanded !== expanded;
    state.expanded = expanded;
    save();
    renderStrip();
    if (changed || force || expanded) renderPanel();
    if (!expanded) clearTimeout(logTimer);
    scheduleQueue();
  }

  const handleVisibility = () => {
    if (document.visibilityState === "visible") {
      startEvents();
      loadQueue();
      if (state.expanded && state.tab === "log") pollLog();
    } else {
      stopEvents();
      clearTimeout(queueTimer);
      clearTimeout(logTimer);
    }
  };

  const handleLanguage = () => {
    renderStrip();
    if (state.expanded) renderPanel();
  };

  const handleHashChange = () => {
    if (state.expanded && state.tab === "log") syncLogOptions();
  };

  strip.addEventListener("click", handleStripClick);
  logMount.addEventListener("change", handleLogChange);
  document.addEventListener("click", handleOpenLog);
  window.addEventListener("va:show-log", handleShowLog);
  window.addEventListener("va:show-queue", handleShowQueue);
  window.addEventListener("languagechange", handleLanguage);
  window.addEventListener("hashchange", handleHashChange);
  document.addEventListener("visibilitychange", handleVisibility);

  renderStrip();
  renderPanel();
  startEvents();
  loadQueue();
  loadJobs();
  jobsTimer = setInterval(() => {
    if (document.visibilityState === "visible") loadJobs();
  }, JOBS_POLL_MS);

  return () => {
    stopEvents();
    unbindQueue();
    clearTimeout(queueTimer);
    clearTimeout(logTimer);
    clearInterval(jobsTimer);
    strip.removeEventListener("click", handleStripClick);
    logMount.removeEventListener("change", handleLogChange);
    document.removeEventListener("click", handleOpenLog);
    window.removeEventListener("va:show-log", handleShowLog);
    window.removeEventListener("va:show-queue", handleShowQueue);
    window.removeEventListener("languagechange", handleLanguage);
    window.removeEventListener("hashchange", handleHashChange);
    document.removeEventListener("visibilitychange", handleVisibility);
  };
}

function readSaved() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

function currentPageJob() {
  const match = String(location.hash || "").match(/^#\/jobs\/([^/?]+)/);
  if (!match) return "";
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return "";
  }
}

function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

function createLogState() {
  return {
    job: "",
    token: Symbol("log"),
    fileId: "",
    offset: 0,
    size: 0,
    text: "",
    loaded: false,
    follow: true,
    error: "",
    decoder: null,
    partial: false,
  };
}

// ----- Log lines -----

const LOG_LINE = /^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?)\s+\[([A-Za-z]+)\]\s?(.*)$/;
const LOG_LEVELS = { CRITICAL: "error", ERROR: "error", WARNING: "warning", WARN: "warning", INFO: "info", DEBUG: "debug" };

/**
 * job.log text (`%(asctime)s [%(levelname)s] %(message)s`) as escaped, level-tinted lines. A line without the
 * prefix (a traceback, a wrapped message) keeps the level of the line above it.
 */
export function renderLogLines(text) {
  let level = "info";
  const lines = String(text || "").replace(/\r\n?/g, "\n").replace(/\n$/, "").split("\n");
  return lines.map((line) => {
    const match = LOG_LINE.exec(line);
    if (!match) return `<span class="log-line is-${level}">${escapeHtml(line)}</span>`;
    level = LOG_LEVELS[match[2].toUpperCase()] || "info";
    return `<span class="log-line is-${level}"><span class="log-ts">${escapeHtml(match[1])}</span> <span class="log-lvl">${escapeHtml(match[2])}</span> ${escapeHtml(match[3])}</span>`;
  }).join("");
}

// ----- Log tail, exported for tests -----

/**
 * The next tail request (GET /jobs/<job>/log): the last `tailBytes` on the first read, then the bytes after those
 * already shown, in the file they came from. The server answers 200 even when nothing is new, so polling an idle or
 * empty log is not an error.
 */
export function logTailRequest(log, tailBytes = LOG_TAIL_BYTES) {
  return log.loaded ? { offset: log.offset, logId: log.fileId, tail: tailBytes } : { offset: null, logId: "", tail: tailBytes };
}

/**
 * Read a tail response's headers: X-Log-Id (which file was read; it changes when the log is rotated), X-Log-Start
 * (offset of the first byte sent), X-Log-Size (the log's size) and X-Log-Reset ("1": replace the text). A missing
 * start reads as a reset from byte 0.
 */
export function parseLogTailHeaders(headers) {
  const number = (name) => {
    const value = String(headers.get(name) ?? "").trim();
    return /^\d+$/.test(value) ? Number(value) : null;
  };
  const start = number("X-Log-Start");
  return {
    fileId: headers.get("X-Log-Id") || "",
    start: start ?? 0,
    size: number("X-Log-Size"),
    reset: start === null || headers.get("X-Log-Reset") === "1",
  };
}

async function fetchLogChunk(job, log) {
  const response = await sessionFetch(API.jobLogUrl(job, logTailRequest(log)), { cache: "no-store" });
  if (!response.ok) {
    const error = new Error(response.status === 404 ? "not found" : `${response.status} ${response.statusText}`);
    error.status = response.status;
    throw error;
  }
  const bytes = new Uint8Array(await response.arrayBuffer());
  return { ...parseLogTailHeaders(response.headers), bytes };
}

/**
 * Apply one tail response to the log state.
 * - A reset (the first read, or the log was rotated or truncated) replaces the text. A tail that starts mid-file
 *   starts mid-line (maybe mid-character), so everything before its first full line is dropped; when that line has
 *   not ended yet, the rest of it is dropped from the next appends too.
 * - Otherwise the new bytes are appended; there are none when nothing was written since the last poll.
 */
export function applyLogChunk(log, { fileId = "", start, size, reset, bytes }, decoderFactory = () => new TextDecoder("utf-8")) {
  if (reset || !log.loaded) {
    log.decoder = decoderFactory();
    log.partial = start > 0;
    log.text = trimLog(withoutPartialLine(log, log.decoder.decode(bytes, { stream: true })));
  } else if (bytes.length) {
    if (!log.decoder) log.decoder = decoderFactory();
    log.text = trimLog(log.text + withoutPartialLine(log, log.decoder.decode(bytes, { stream: true })));
  }
  log.fileId = fileId;
  log.offset = start + bytes.length;
  log.size = size ?? log.offset;
  log.loaded = true;
  return log;
}

function withoutPartialLine(log, text) {
  if (!log.partial) return text;
  const newline = text.indexOf("\n");
  if (newline < 0) return "";
  log.partial = false;
  return text.slice(newline + 1);
}

function trimLog(text) {
  if (text.length <= LOG_KEEP_CHARS) return text;
  const cut = text.slice(text.length - LOG_KEEP_CHARS);
  const newline = cut.indexOf("\n");
  return newline >= 0 ? cut.slice(newline + 1) : cut;
}
