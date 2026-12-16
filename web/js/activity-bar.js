import { API, isAbortError } from "./api.js";
import { bindQueuePanel, renderQueuePanel, shouldUpdateQueue } from "./automation.js";
import { eventHub } from "./event-hub.js";
import { groupVideos, videoNeedsYou, videoPhase } from "./flow.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { basename, escapeHtml, jobName, progressForJob, stageForStatus, statusLabelKey } from "./utils.js";

// Persistent activity bar under every page: a one-line summary (what is running, how far), and on demand a
// Queue tab (reorder, pause, cancel, rerun a stage) and a Log tab that tails one job's job.log with HTTP
// Range requests. Pages open it on a job's log with a `data-open-log="<job>"` button or a `va:show-log`
// event; it reports how many videos wait for the creator with a `va:needs-you` event (the Home badge).

const STORAGE_KEY = "videoAutomationActivityBar";
const QUEUE_POLL_MS = 2000;
const QUEUE_IDLE_POLL_MS = 6000;
const LOG_POLL_MS = 2000;
const JOBS_POLL_MS = 60000;
const LOG_TAIL_BYTES = 64 * 1024;
const LOG_KEEP_CHARS = 256 * 1024;
const LOG_JOB_LIMIT = 30;

export function installActivityBar(root) {
  if (!root) return () => {};
  const saved = readSaved();
  const state = {
    expanded: saved.expanded === true,
    tab: saved.tab === "log" ? "log" : "queue",
    queue: { paused: false, items: [] },
    queueKey: "",
    queueError: "",
    jobs: new Map(),
    needsYou: -1,
    log: createLogState(),
  };
  let queueTimer = null;
  let logTimer = null;
  let jobsTimer = null;
  let eventUnsubscribers = [];
  let queueVersion = 0;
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
    } catch {}
  }

  function startEvents() {
    if (eventUnsubscribers.length || document.visibilityState !== "visible") return;
    eventUnsubscribers = [
      eventHub.subscribe("hello", (payload) => {
        if (Array.isArray(payload?.jobs)) mergeJobs(payload.jobs, { replace: true });
        renderStrip();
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
    [...state.jobs.values()]
      .sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")))
      .forEach((job) => add(jobName(job)));
    return names;
  }

  function defaultLogJob() {
    const running = activeItems().find((item) => item.status === "running");
    return running?.job_name || currentPageJob() || logChoices()[0] || "";
  }

  function renderLogPanel() {
    if (!state.log.job) selectLogJob(defaultLogJob(), { render: false });
    const choices = logChoices();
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
    pollLog();
  }

  function syncLogOptions() {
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
    const job = state.log.job;
    const token = state.log.token;
    try {
      const chunk = await fetchLogChunk(job, state.log);
      if (state.log.token !== token || state.log.job !== job) return;
      applyLogChunk(state.log, chunk);
      state.log.error = "";
    } catch (error) {
      if (state.log.token !== token) return;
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
    if (event.target.matches?.("[data-log-job]")) selectLogJob(event.target.value);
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
    if (name) selectLogJob(name, { render: false });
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
    offset: 0,
    size: 0,
    text: "",
    loaded: false,
    follow: true,
    error: "",
    decoder: null,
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

// ----- Range tail, exported for tests -----

/**
 * The next Range request for a log tail: the last `tailBytes` on the first read, then everything after the
 * bytes already shown.
 */
export function logRangeHeader(log, tailBytes = LOG_TAIL_BYTES) {
  return log.loaded ? `bytes=${log.offset}-` : `bytes=-${tailBytes}`;
}

/**
 * Read a Content-Range header: `bytes start-end/size` for a 206, `bytes *\/size` for a 416. Returns null for
 * anything else.
 */
export function parseContentRange(value) {
  const text = String(value || "").trim();
  let match = text.match(/^bytes\s+(\d+)-(\d+)\/(\d+|\*)$/i);
  if (match) {
    return { start: Number(match[1]), end: Number(match[2]), size: match[3] === "*" ? null : Number(match[3]) };
  }
  match = text.match(/^bytes\s+\*\/(\d+)$/i);
  if (match) return { start: null, end: null, size: Number(match[1]) };
  return null;
}

async function fetchLogChunk(job, log) {
  const response = await fetch(API.jobFileUrl(job, "job.log"), {
    headers: { Range: logRangeHeader(log) },
    cache: "no-store",
  });
  if (response.status === 404) {
    const error = new Error("not found");
    error.status = 404;
    throw error;
  }
  const range = parseContentRange(response.headers.get("Content-Range"));
  if (response.status === 416) return { status: 416, range, bytes: new Uint8Array() };
  if (!response.ok) {
    const error = new Error(`${response.status} ${response.statusText}`);
    error.status = response.status;
    throw error;
  }
  const bytes = new Uint8Array(await response.arrayBuffer());
  return { status: response.status, range, bytes };
}

/**
 * Apply one Range response to the tail state.
 * - 206: append the slice (first read: a suffix, so the partial first line is dropped).
 * - 200: the server sent the whole file (no Range support, or the file changed): replace the text.
 * - 416: nothing new past the offset; when the file got shorter (rotated), the next read starts again from
 *   its tail.
 */
export function applyLogChunk(log, { status, range, bytes }, decoderFactory = () => new TextDecoder("utf-8")) {
  if (status === 416) {
    const size = range?.size ?? null;
    if (!log.loaded) {
      // An empty file answers a suffix range with 416: show it as empty and read from byte 0 next time.
      log.loaded = true;
      log.offset = 0;
      log.size = size || 0;
      return log;
    }
    if (size !== null && size < log.offset) {
      // The log rotated: start over from its tail.
      log.loaded = false;
      log.offset = 0;
      log.size = size;
      log.text = "";
      log.decoder = null;
    } else if (size !== null) {
      log.size = size;
    }
    return log;
  }
  if (status === 200) {
    log.decoder = decoderFactory();
    log.text = trimLog(log.decoder.decode(bytes, { stream: true }));
    log.offset = bytes.length;
    log.size = bytes.length;
    log.loaded = true;
    return log;
  }
  const firstRead = !log.loaded;
  if (firstRead || !log.decoder) log.decoder = decoderFactory();
  let text = log.decoder.decode(bytes, { stream: true });
  if (firstRead && range && range.start > 0) {
    // A suffix starts mid-line (maybe mid-character): drop everything before the first full line.
    const newline = text.indexOf("\n");
    text = newline >= 0 ? text.slice(newline + 1) : "";
  }
  log.text = trimLog(firstRead ? text : log.text + text);
  log.offset = range && Number.isFinite(range.end) ? range.end + 1 : log.offset + bytes.length;
  log.size = range?.size ?? Math.max(log.size, log.offset);
  log.loaded = true;
  return log;
}

function trimLog(text) {
  if (text.length <= LOG_KEEP_CHARS) return text;
  const cut = text.slice(text.length - LOG_KEEP_CHARS);
  const newline = cut.indexOf("\n");
  return newline >= 0 ? cut.slice(newline + 1) : cut;
}
