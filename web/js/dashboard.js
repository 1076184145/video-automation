import { API, isAbortError } from "./api.js";
import { shouldUpdateQueue } from "./automation.js";
import { confirmAction } from "./confirm-dialog.js";
import { eventHub } from "./event-hub.js";
import { errorHintHtml } from "./error-hints.js";
import { icon } from "./icons.js";
import { groupVideos, stageHref, videoPhase } from "./flow.js";
import { t, tCount, uiLocale } from "./i18n.js";
import { cardGroup, compareJobs, groupedBatches, MAX_RENDERED_JOBS, renderJobCard, renderJobCollection, renderStageTrack } from "./job-card.js";
import { animateContentRefresh, removeWithMotion } from "./motion.js";
import { showToast } from "./toast.js";
import { emptyState, errorState, skeletonGrid } from "./ui-states.js";
import { basename, escapeHtml, fileMap, formatDate, formatShortDate, jobName } from "./utils.js";

// Home controller: owns job/health state, polling, SSE updates and section composition (start cards, the
// List/Board views). Card markup lives in job-card.js; shared loading / empty / error states live in
// ui-states.js. The queue moved to the persistent activity bar (activity-bar.js). Library › Videos reuses this
// controller in its "library" mode: every video, no start cards.

export { MAX_RENDERED_JOBS };

// How many recent finished jobs with a final video the review inbox shows uncollapsed.
export const READY_TO_POST_LIMIT = 3;

const VIEW_STORAGE_KEY = "videoAutomationHomeView";
let filter = "all";
let search = "";
let lastJobsKey = "";
let view = readView();
let mode = "home";

function readView() {
  try {
    return globalThis.localStorage?.getItem(VIEW_STORAGE_KEY) === "board" ? "board" : "list";
  } catch {
    return "list";
  }
}

export function renderDashboard(match, context = {}) {
  return renderVideos("home", context);
}

export function renderVideoLibrary(match, context = {}) {
  return renderVideos("library", context);
}

async function renderVideos(nextMode, { signal } = {}) {
  const app = document.getElementById("app");
  let eventUnsubscribers = [];
  let jobs = [];
  let projects = [];
  let disposed = false;
  let jobsLoadVersion = 0;
  let healthLoadVersion = 0;
  let jobsMutationVersion = 0;
  let jobsTimer = null;
  const deletedJobNames = new Set();
  const isActive = () => !disposed && !signal?.aborted;
  lastJobsKey = "";
  renderShell(app, nextMode);
  const unbindControls = bindControls(() => updateJobs(jobs, projects, { animate: true }));
  const unbindJobList = bindJobListActions(load);
  const unbindDelete = bindJobDelete(async (button, name) => {
    const confirmed = await confirmAction(t("dashboard.delete_job_confirm"), {
      title: t("dashboard.delete_job"),
      confirmLabel: t("common.delete"),
      cancelLabel: t("common.cancel"),
    });
    if (!confirmed || !isActive()) return;
    await removeWithMotion(button.closest(".job-card"));
    if (!isActive()) return;
    const removedJob = jobs.find((job) => jobName(job) === name) || null;
    deletedJobNames.add(name);
    jobs = withoutDeletedJobsForTest(jobs, deletedJobNames);
    jobsMutationVersion += 1;
    lastJobsKey = "";
    updateJobs(jobs, projects);
    try {
      await API.deleteJob(name);
      if (isActive()) showToast(t("dashboard.delete_job_success"), "success");
    } catch (error) {
      if (!isActive()) return;
      deletedJobNames.delete(name);
      if (removedJob) jobs = mergeJob(jobs, removedJob);
      jobsMutationVersion += 1;
      lastJobsKey = "";
      updateJobs(jobs, projects);
      showToast(`${t("dashboard.delete_completed_failed")} ${deleteJobErrorMessageForTest(error)}`, "error");
      load();
    }
  });

  async function load() {
    const version = ++jobsLoadVersion;
    const mutationVersion = jobsMutationVersion;
    try {
      const [nextJobs, projectPayload] = await Promise.all([
        API.getJobs({ signal }),
        API.getProjects({ signal }).catch((error) => {
          if (isAbortError(error, signal)) throw error;
          return { items: projects };
        }),
      ]);
      if (!isActive() || version !== jobsLoadVersion) return;
      const preserveMissing = mutationVersion !== jobsMutationVersion;
      jobs = withoutDeletedJobsForTest(
        mergeJobSnapshotsForTest(jobs, Array.isArray(nextJobs) ? nextJobs : [], { preserveMissing }),
        deletedJobNames,
      );
      projects = projectPayload.items || projects;
      updateJobs(jobs, projects);
    } catch (error) {
      if (!isActive() || version !== jobsLoadVersion || isAbortError(error, signal)) return;
      const target = document.getElementById("dashboard-jobs");
      if (target) target.innerHTML = errorState(errorHintHtml(error.message || t("common.error")), { retryLabel: t("common.retry"), trustedHtml: true });
    }
  }

  async function loadHealth() {
    const version = ++healthLoadVersion;
    try {
      const health = await API.getHealth({ signal, timeout: 2500, retries: 0 });
      if (!isActive() || version !== healthLoadVersion) return;
      updateHealth(health);
    } catch (error) {
      if (!isActive() || version !== healthLoadVersion || isAbortError(error, signal)) return;
      updateHealth(null);
    }
  }

  function startEvents() {
    if (!isActive() || document.visibilityState !== "visible") return;
    if (!eventUnsubscribers.length) {
      eventUnsubscribers = [
        eventHub.subscribe("hello", (payload) => {
          if (!isActive()) return;
          if (Array.isArray(payload.jobs)) {
            jobsMutationVersion += 1;
            jobs = withoutDeletedJobsForTest(mergeJobSnapshotsForTest(jobs, payload.jobs), deletedJobNames);
            updateJobs(jobs, projects);
          }
        }),
        eventHub.subscribe("job", (job) => {
          if (!isActive() || !job || !job.job_dir) return;
          if (deletedJobNames.has(jobName(job))) return;
          jobsMutationVersion += 1;
          jobs = mergeJob(jobs, job);
          updateJobs(jobs, projects);
        }),
      ];
    }
  }

  function stopEvents() {
    eventUnsubscribers.forEach((unsubscribe) => unsubscribe());
    eventUnsubscribers = [];
  }

  const handleVisibility = () => {
    if (document.visibilityState === "visible") {
      load();
      loadHealth();
      startEvents();
    } else {
      stopEvents();
    }
  };
  document.addEventListener("visibilitychange", handleVisibility);

  await load();
  if (!isActive()) return cleanupDashboard;
  loadHealth();
  startEvents();
  jobsTimer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, 15000);
  return cleanupDashboard;

  function cleanupDashboard() {
    if (disposed) return;
    disposed = true;
    jobsLoadVersion += 1;
    healthLoadVersion += 1;
    stopEvents();
    unbindDelete();
    unbindControls();
    unbindJobList();
    clearInterval(jobsTimer);
    document.removeEventListener("visibilitychange", handleVisibility);
  }
}

export function withoutDeletedJobsForTest(jobs, deletedJobNames) {
  const hidden = deletedJobNames instanceof Set ? deletedJobNames : new Set(deletedJobNames || []);
  return jobs.filter((job) => !hidden.has(jobName(job)));
}

export function deleteJobErrorMessageForTest(error) {
  const code = String(error?.payload?.code || "");
  if (code === "job_files_in_use") return t("dashboard.delete_job_in_use");
  if (code === "job_delete_failed") return t("dashboard.delete_job_backend_failed");
  if (String(error?.message || "") === "Failed to fetch") return t("dashboard.delete_job_network_failed");
  return error?.message || t("common.error");
}

function mergeJob(jobs, nextJob) {
  const index = jobs.findIndex((job) => job.job_dir === nextJob.job_dir);
  if (index < 0) {
    return [nextJob, ...jobs].sort(compareJobs);
  }
  const currentVersion = Number(jobs[index].state_version || 0);
  const nextVersion = Number(nextJob.state_version || 0);
  if (currentVersion > 0 && (nextVersion === 0 || currentVersion > nextVersion)) return jobs;
  const merged = jobs.slice();
  merged[index] = {
    ...merged[index],
    ...nextJob,
    files: nextJob.files || merged[index].files
  };
  return merged.sort(compareJobs);
}

export function mergeJobSnapshotsForTest(currentJobs, nextJobs, { preserveMissing = false } = {}) {
  const currentByName = new Map((currentJobs || []).map((job) => [jobName(job), job]));
  const merged = (nextJobs || []).map((job) => {
    const current = currentByName.get(jobName(job));
    if (!current) return job;
    const currentVersion = Number(current.state_version || 0);
    const nextVersion = Number(job.state_version || 0);
    if (currentVersion > 0 && (nextVersion === 0 || currentVersion > nextVersion)) return current;
    return { ...current, ...job, files: job.files || current.files };
  });
  if (preserveMissing) {
    const nextNames = new Set(merged.map((job) => jobName(job)));
    for (const job of currentJobs || []) {
      if (!nextNames.has(jobName(job))) merged.push(job);
    }
  }
  return merged.sort(compareJobs);
}

/** Start cards on Home: the 3-stage path (recommended), Full Auto, and the Recording Director slot. */
export function renderStartCards() {
  return `
    <section class="home-start" aria-label="${t("home.start_label")}">
      <a class="home-start-card primary" href="#/new">
        <span class="home-start-top"><b>${t("home.start_stage_title")}</b><span class="badge optional">${t("home.recommended")}</span></span>
        <span class="home-flow-mini" aria-hidden="true"><span class="s1">① ${t("stage.name_1")}</span><span class="arrow">→</span><span class="s2">② ${t("stage.name_2")}</span><span class="arrow">→</span><span class="s3">③ ${t("stage.name_3")}</span></span>
        <span class="home-start-note">${t("home.start_stage_note")}</span>
      </a>
      <a class="home-start-card" href="#/new?path=auto">
        <span class="home-start-top"><b>${t("home.start_auto_title")}</b>${icon("sparkle")}</span>
        <span class="home-start-note">${t("home.start_auto_note")}</span>
      </a>
      <a class="home-start-card slot" href="#/director">
        <span class="home-start-top"><b>${t("nav.director")}</b><span class="nav-soon">${t("nav.soon")}</span></span>
        <span class="home-start-note">${t("home.start_director_note")}</span>
      </a>
    </section>`;
}

/** Draw the page around the list. Drawn again while the user types in its search (a reconnect), it keeps the caret. */
function renderShell(app, nextMode) {
  const typing = mode === nextMode && document.activeElement?.id === "search" ? document.activeElement : null;
  const caret = typing ? [typing.selectionStart, typing.selectionEnd] : null;
  mode = nextMode;
  app.innerHTML = pageShell();
  if (!caret) return;
  const input = document.getElementById("search");
  input.focus({ preventScroll: true });
  input.setSelectionRange(...caret);
}

function pageShell() {
  const library = mode === "library";
  return `
    <section class="page-head home-head">
      <div>
        <h1 class="page-title">${t(library ? "library.tab_videos" : "nav.home")}</h1>
        <p class="page-subtitle">${t(library ? "library.videos_note" : "app.subtitle")}</p>
      </div>
      <div class="toolbar">
        <label class="search-field">
          <span class="sr-only">${t("dashboard.search")}</span>
          ${icon("search")}
          <input class="search" id="search" type="search" aria-label="${t("dashboard.search")}" placeholder="${t("dashboard.search")}" value="${escapeHtml(search)}" />
        </label>
        ${library ? "" : `
        <div class="view-toggle" role="group" aria-label="${t("home.view_label")}">
          <button type="button" data-home-view="list" aria-pressed="${view === "list"}" class="${view === "list" ? "on" : ""}">${icon("list")}<span>${t("home.view_list")}</span></button>
          <button type="button" data-home-view="board" aria-pressed="${view === "board"}" class="${view === "board" ? "on" : ""}">${icon("board")}<span>${t("home.view_board")}</span></button>
        </div>`}
        <a class="button primary" href="#/new">${icon("new")}${t("dashboard.new_job") || t("nav.new")}</a>
      </div>
    </section>
    ${library ? "" : renderStartCards()}
    <div class="pill-row dashboard-filters" ${!library && view === "board" ? "hidden" : ""}>${["all", "processing", "review", "done", "failed"].map((item) => `
      <button class="pill ${filter === item ? "active" : ""}" data-filter="${item}">${t(`status.${item}`)}</button>
    `).join("")}</div>
    <div id="health-banner"></div>
    <div id="dashboard-jobs">${skeletonGrid(4)}</div>
  `;
}

// Kept for the queue rendering tests; the queue itself now lives in the activity bar.
export const shouldUpdateQueueForTest = shouldUpdateQueue;

function bindControls(update) {
  let searchTimer = null;
  document.querySelectorAll("[data-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      filter = button.dataset.filter;
      updateFilterButtons();
      update();
    });
  });
  document.querySelectorAll("[data-home-view]").forEach((button) => {
    button.addEventListener("click", () => {
      view = button.dataset.homeView === "board" ? "board" : "list";
      try {
        localStorage.setItem(VIEW_STORAGE_KEY, view);
      } catch {}
      document.querySelectorAll("[data-home-view]").forEach((item) => {
        const on = item.dataset.homeView === view;
        item.classList.toggle("on", on);
        item.setAttribute("aria-pressed", String(on));
      });
      document.querySelector(".dashboard-filters")?.toggleAttribute("hidden", view === "board");
      lastJobsKey = "";
      update();
    });
  });
  const input = document.getElementById("search");
  if (input) {
    input.addEventListener("input", () => {
      search = input.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(update, 200);
    });
  }
  return () => clearTimeout(searchTimer);
}

function bindJobListActions(reload) {
  const target = document.getElementById("dashboard-jobs");
  if (!target) return () => {};
  const handleClick = (event) => {
    if (event.target.closest("[data-retry]")) reload();
  };
  target.addEventListener("click", handleClick);
  return () => target.removeEventListener("click", handleClick);
}

function bindJobDelete(removeJob) {
  const target = document.getElementById("dashboard-jobs");
  if (!target) return () => {};
  const handleClick = (event) => {
    const button = event.target.closest("[data-delete-job]");
    if (!button || !target.contains(button)) return;
    event.preventDefault();
    event.stopPropagation();
    removeJob(button, button.dataset.deleteJob);
  };
  target.addEventListener("click", handleClick);
  return () => target.removeEventListener("click", handleClick);
}

function updateFilterButtons() {
  document.querySelectorAll("[data-filter]").forEach((button) => {
    button.classList.toggle("active", button.dataset.filter === filter);
  });
}

function updateJobs(jobs, projects = [], { animate = false } = {}) {
  const target = document.getElementById("dashboard-jobs");
  if (!target) return;
  const key = `${mode}|${view}|${filter}|${search}|${projects.map((project) => `${project.id}|${project.name}`).join("\n")}|${jobs.map((job) => `${job.job_dir}|${job.batch_id || ""}|${job.status}|${job.updated_at}|${job.state_version || 0}|${job.stage_progress ?? ""}|${job.project_id || ""}|${(job.files || []).length}`).join("\n")}`;
  if (key === lastJobsKey) return;
  lastJobsKey = key;
  const state = { filter, search, projects };
  target.innerHTML = mode === "library"
    ? renderVideoLibraryForTest(jobs, state)
    : view === "board" ? renderBoardForTest(jobs, state) : renderDashboardJobsForTest(jobs, state);
  // Status filters only help once there is at least one job to filter (and not on the board).
  document.querySelector(".dashboard-filters")?.toggleAttribute("hidden", jobs.length === 0 || (mode === "home" && view === "board"));
  if (animate) animateContentRefresh(target);
}

function updateHealth(health) {
  const target = document.getElementById("health-banner");
  if (!target) return;
  if (!health) {
    target.innerHTML = "";
    return;
  }
  const missingChecks = (health.checks || []).filter((check) => !check.exists && !check.optional);
  const warnings = Array.isArray(health.warnings) ? health.warnings : [];
  if (!missingChecks.length) {
    if (!warnings.length) {
      target.innerHTML = "";
      return;
    }
    const warning = warnings[0] || {};
    const key = `health.warning.${String(warning.code || "")}`;
    const localized = t(key);
    const message = localized === key ? String(warning.message || warning.code || "") : localized;
    target.innerHTML = dashboardHealthBanner(message, "warning");
    return;
  }
  const missing = missingChecks.map((check) => check.name).join(", ");
  const message = tCount("dashboard.health_missing_count", missingChecks.length);
  target.innerHTML = dashboardHealthBanner(message, "danger", `${t("health.missing")}: ${missing || "unknown"}`);
}

function dashboardHealthBanner(message, tone, accessibleMessage = message) {
  return `<div class="dashboard-health ${tone}" data-motion-item role="status" aria-label="${escapeHtml(accessibleMessage)}">
    <span class="dashboard-health-indicator" aria-hidden="true"></span>
    <span class="dashboard-health-copy" aria-hidden="true">${escapeHtml(message)}</span>
    <a class="button compact-button" href="#/settings/health">${t("nav.health")}</a>
  </div>`;
}

/**
 * One entry per video: a 3-stage video (two linked jobs) shows as its current job, carrying the video's phase;
 * a job without a flow link stays as it is.
 */
export function videoEntriesForTest(jobs) {
  return groupVideos(jobs).map((video) => {
    if (video.kind !== "flow") return video.current;
    const phase = videoPhase(video);
    return { ...phase.job, __phase: phase, __video: { rough: video.rough, finish: video.finish }, __title: video.rough ? basename(video.rough.source_path) : "" };
  }).sort(compareJobs);
}

function matchesSearch(job, currentSearch) {
  const text = `${job.source_path} ${job.job_dir} ${job.__title || ""}`.toLowerCase();
  return text.includes(currentSearch.toLowerCase());
}

export function renderDashboardJobsForTest(jobs, state = {}) {
  const currentFilter = state.filter || "all";
  const currentSearch = state.search || "";
  jobs = videoEntriesForTest(jobs);
  const visible = jobs.filter((job) => {
    const group = cardGroup(job);
    return (currentFilter === "all" || currentFilter === group) && matchesSearch(job, currentSearch);
  });
  if (!visible.length) {
    if (jobs.length && (currentFilter !== "all" || currentSearch)) {
      return emptyState({
        title: t("dashboard.no_matches_title"),
        body: t("dashboard.no_matches"),
        className: "dashboard-no-results"
      });
    }
    return emptyState({
      title: t("dashboard.empty_title"),
      body: t("dashboard.value_line"),
      className: "onboarding-empty",
      contentHtml: `
        <div class="onboarding-steps" aria-label="${t("dashboard.empty_title")}">
          <a href="#/new"><span>1</span>${t("dashboard.empty_step_new")}</a>
          <a href="#/new"><span>2</span>${t("dashboard.empty_step_profile")}</a>
          <span><span>3</span>${t("dashboard.empty_step_review")}</span>
        </div>`,
      actionHtml: `<a class="button primary" href="#/new">${icon("new")}${t("dashboard.new_job")}</a>
        <a class="onboarding-health-link" href="#/health">${t("dashboard.empty_step_health")}</a>`
    });
  }
  const projectNames = new Map((state.projects || []).map((project) => [project.id, project.name]));
  if (currentFilter !== "all" || currentSearch) {
    return `<div class="grid">${visible.map((job) => renderJobCard(job, projectNames)).join("")}</div>`;
  }

  const batchGroups = groupedBatches(visible);
  const activeBatchIds = new Set([...batchGroups.entries()]
    .filter(([, batchJobs]) => batchJobs.some((job) => cardGroup(job) !== "done"))
    .map(([batchId]) => batchId));
  const actionable = visible
    .filter((job) => ["review", "failed"].includes(cardGroup(job)))
    .sort(compareActionableJobs);
  const processing = visible
    .filter((job) => cardGroup(job) === "processing")
    .sort(compareJobs);
  const completed = visible
    .filter((job) => cardGroup(job) === "done" && !activeBatchIds.has(job.batch_id))
    .sort(compareJobs);
  // Most recent finished jobs whose final video exists; the full history stays collapsed below.
  const ready = completed.filter((job) => fileMap(job).has("final.mp4")).slice(0, READY_TO_POST_LIMIT);
  const readySection = ready.length
    ? `
      <section class="dashboard-ready">
        <div class="section-heading">
          <div>
            <h2>${t("dashboard.ready_title")}</h2>
            <p>${t("dashboard.ready_note")}</p>
          </div>
          <span class="badge optional">${ready.length}</span>
        </div>
        ${renderJobCollection(ready, projectNames)}
      </section>`
    : "";
  // The badge counts the rows listed here. With nothing to review while jobs still run, say so briefly; the
  // "all complete" clear state is for when nothing is running either.
  const actionableContent = actionable.length
    ? renderJobCollection(actionable, projectNames)
    : processing.length
      ? `<p class="dashboard-actionable-none">${t("dashboard.actionable_none")}</p>`
      : `
      <div class="dashboard-clear-state">
        <div>
          <strong>${t("dashboard.clear_title")}</strong>
          <p>${t("dashboard.clear_note")}</p>
        </div>
        <a class="button primary" href="#/new">${icon("new")}${t("dashboard.new_job")}</a>
      </div>`;
  const history = completed.length
    ? `
      <details class="dashboard-history">
        <summary>
          <span>
            <strong>${t("dashboard.history")}</strong>
            <small>${t("dashboard.history_note")}</small>
          </span>
          <span class="dashboard-history-count">${completed.length}</span>
        </summary>
        ${renderJobCollection(completed, projectNames)}
      </details>`
    : "";
  const processingSection = processing.length
    ? `
      <section class="dashboard-processing">
        <div class="section-heading">
          <div>
            <h2>${t("dashboard.processing_title")}</h2>
            <p>${t("dashboard.processing_note")}</p>
          </div>
          <span class="badge optional">${processing.length}</span>
        </div>
        ${renderJobCollection(processing, projectNames)}
      </section>`
    : "";
  return `
    <section class="dashboard-actionable">
      <div class="section-heading">
        <div>
          <h2>${t("dashboard.actionable")}</h2>
          <p>${t("dashboard.actionable_note")}</p>
        </div>
        <span class="badge optional">${actionable.length}</span>
      </div>
      ${actionableContent}
    </section>
    ${processingSection}
    ${readySection}
    ${history}`;
}

/** Library › Videos: every video in one flat, searchable and filterable list. */
export function renderVideoLibraryForTest(jobs, state = {}) {
  const currentFilter = state.filter || "all";
  const currentSearch = state.search || "";
  const entries = videoEntriesForTest(jobs);
  const visible = entries.filter((job) => (currentFilter === "all" || currentFilter === cardGroup(job)) && matchesSearch(job, currentSearch));
  if (!visible.length) {
    return emptyState({
      title: t(entries.length ? "dashboard.no_matches_title" : "dashboard.empty_title"),
      body: t(entries.length ? "dashboard.no_matches" : "dashboard.value_line"),
      className: "dashboard-no-results",
    });
  }
  const projectNames = new Map((state.projects || []).map((project) => [project.id, project.name]));
  return renderJobCollection(visible, projectNames);
}

const BOARD_COLUMNS = [
  ["rough", "s1", "stage.name_1"],
  ["edit", "s2", "stage.name_2"],
  ["vertical", "s3", "stage.name_3"],
  ["done", "done", "home.column_done"],
];

/** Board view: one column per stage (rough cut, your edit, vertical finish, done), one card per video. */
export function renderBoardForTest(jobs, state = {}) {
  const currentSearch = state.search || "";
  const videos = groupVideos(jobs)
    .map((video) => ({ video, phase: videoPhase(video) }))
    .filter(({ video, phase }) => phase && matchesSearch({ ...phase.job, __title: video.rough ? basename(video.rough.source_path) : "" }, currentSearch));
  if (!videos.length) {
    return renderDashboardJobsForTest(jobs, { ...state, filter: "all" });
  }
  return `
    <div class="home-board">
      ${BOARD_COLUMNS.map(([column, tone, label]) => {
        const items = videos.filter(({ phase }) => phase.column === column);
        return `
          <section class="home-column ${tone}" aria-label="${escapeHtml(t(label))}">
            <h2 class="home-column-head"><span class="home-column-bar" aria-hidden="true"></span>${escapeHtml(t(label))}<span class="home-column-count">${items.length}</span></h2>
            ${items.length ? items.slice(0, MAX_RENDERED_JOBS).map(({ video, phase }) => renderBoardCard(video, phase)).join("") : `<p class="home-column-empty">${t("home.column_empty")}</p>`}
          </section>`;
      }).join("")}
    </div>`;
}

function renderBoardCard(video, phase) {
  const job = phase.job;
  const title = (video.rough ? basename(video.rough.source_path) : "") || basename(job.source_path) || jobName(job);
  const needs = phase.state === "needs" || phase.state === "failed";
  const href = video.kind === "flow" ? stageHref(job, phase.step) : `#/jobs/${encodeURIComponent(jobName(job))}`;
  const line = t(`home.phase_${phase.action}`);
  const created = formatShortDate(job.created_at, uiLocale());
  return `
    <a class="home-board-card ${needs ? "needs" : ""} ${phase.state}" href="${href}" data-motion-item data-motion-key="video:${escapeHtml(video.key)}">
      <b class="home-board-title" title="${escapeHtml(title)}">${escapeHtml(title)}</b>
      ${video.kind === "flow" ? renderStageTrack(video) : `<span class="stage-track-legacy">${t("home.single_step")}</span>`}
      <span class="home-board-foot"><span class="home-board-line ${phase.state}">${escapeHtml(line)}</span>${created ? `<time class="home-board-time" datetime="${escapeHtml(String(job.created_at))}" title="${t("common.created")}: ${escapeHtml(formatDate(job.created_at))}">${escapeHtml(created)}</time>` : ""}</span>
    </a>`;
}

function compareActionableJobs(a, b) {
  const priority = { review: 0, failed: 1, processing: 2 };
  const groupA = cardGroup(a);
  const groupB = cardGroup(b);
  const priorityDiff = (priority[groupA] ?? 3) - (priority[groupB] ?? 3);
  return priorityDiff || compareJobs(a, b);
}
