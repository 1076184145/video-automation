import { fileMap, jobName, statusGroup } from "./utils.js";

// Stage Path model: pure helpers, no DOM. A 3-stage video ("flow") is one stage-1 rough-cut job plus, once the
// creator brings back their own edit, one stage-3 vertical-finish job. The jobs share `flow_id`; the stage-3 job
// names its rough cut in `parent_job`. Servers that do not send these fields (the Go/Rust rewrites, older jobs)
// get the single-step view: every helper here treats a job without a valid flow link as a standalone job.

export const FLOW_ROUGH = 1;
export const FLOW_EDIT = 2;
export const FLOW_FINISH = 3;

// Files that show what a job already produced, by their path inside the job folder.
export const ASSET_PACK_MARKER = "project_exports/jianying_package/README_IMPORT.txt";
export const ASSET_PACK_DIR = "project_exports/jianying_package";
export const PREMIERE_MARKER = "project_exports/premiere/premiere_timeline.xml";

const FLOW_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/;

/** The flow link of a job, or null when it has none (single-step fallback). */
export function jobFlow(job) {
  const id = typeof job?.flow_id === "string" ? job.flow_id : "";
  const stage = job?.flow_stage;
  if (!FLOW_ID_PATTERN.test(id) || !Number.isInteger(stage) || ![FLOW_ROUGH, FLOW_FINISH].includes(stage)) return null;
  const parent = typeof job.parent_job === "string" && job.parent_job ? job.parent_job : "";
  return { id, stage, parent };
}

export function newFlowId(now = Date.now(), random = Math.random) {
  const suffix = Math.floor(random() * 36 ** 5).toString(36).padStart(5, "0");
  return `flow-${Number(now).toString(36)}-${suffix}`;
}

/**
 * Stage 1: pauses removed, no transcription, no subtitles, a horizontal rough-cut MP4 (final.mp4).
 * Only on/off flags are per job; the numbers (pause threshold, clip lengths…) are the global settings.
 */
export function roughCutPayload(path, { freeze = true, scenes = true, scan = true, flowId = newFlowId(), context = {} } = {}) {
  return {
    ...context,
    path,
    flow_id: flowId,
    flow_stage: FLOW_ROUGH,
    profile: "",
    skip_transcribe: true,
    source_integrity_scan: Boolean(scan),
    detect_silence: true,
    detect_freeze: Boolean(freeze),
    detect_scenes: Boolean(scenes),
    plan_crop: false,
    plan_uvr: false,
    render_review: false,
    render_final: true,
    vertical: false,
    burn_subtitles: false,
    // The global auto-highlights default is for Full Auto; a flow stage is never a highlights run.
    unattended_highlights: false,
  };
}

/**
 * Stage 3: the creator's own edit, kept 1:1 (no second pause or scene pass): fast transcription, 9:16 framing,
 * burned-in subtitles unless the edit has its own, and one final vertical video. newVersion ("Bring back another edit") asks the server for a new
 * finish job even when the edit was exported over the path of one it already finished; the first return of an edit
 * keeps the server's reuse, so a double submit finds its job. Servers without force_new ignore it. framing is sent
 * only when one was chosen; without it the video follows VERTICAL_MODE.
 */
export function finishPayload(path, { flowId, parentJob, language = "", framing = "", burnSubtitles = true, newVersion = false } = {}) {
  return {
    path,
    flow_id: flowId,
    flow_stage: FLOW_FINISH,
    parent_job: parentJob,
    profile: "",
    whisper_language: language,
    skip_transcribe: false,
    source_integrity_scan: false,
    detect_silence: false,
    detect_freeze: false,
    detect_scenes: false,
    plan_crop: true,
    plan_uvr: false,
    render_review: false,
    render_final: true,
    vertical: true,
    burn_subtitles: burnSubtitles,
    unattended_highlights: false,
    ...(framing ? { vertical_mode: framing } : {}),
    ...(newVersion ? { force_new: true } : {}),
  };
}

const PAYLOAD_LINK_FIELDS = ["path", "flow_id", "flow_stage", "parent_job"];

/**
 * Options a single-stage rerun of a flow job sends with the stage, so the rerun renders this step's output (a
 * horizontal rough cut, or a vertical video with subtitles) even when the options kept for the job are not this
 * step's: a job queued by an older version keeps those of its last task, which can be a command (a package, an
 * export). Empty for jobs without a flow link.
 */
export function flowRerunOptions(job) {
  const flow = jobFlow(job);
  if (!flow) return {};
  const payload = flow.stage === FLOW_FINISH
    ? finishPayload("", { flowId: flow.id, parentJob: flow.parent })
    : roughCutPayload("", { flowId: flow.id });
  for (const field of PAYLOAD_LINK_FIELDS) delete payload[field];
  // Keep the language and the analysis switches the job was submitted with; the rerun route merges the rest into
  // the options kept for the job.
  delete payload.whisper_language;
  delete payload.detect_freeze;
  delete payload.detect_scenes;
  delete payload.source_integrity_scan;
  // Whether a finish has burned-in subtitles was chosen for it. A server that tells the choice keeps it with the job.
  if (flow.stage === FLOW_FINISH && job.render_choices) delete payload.burn_subtitles;
  return payload;
}

function jobTime(job) {
  return String(job?.updated_at || job?.created_at || "");
}

function newerJob(a, b) {
  if (!b) return a;
  return String(a.created_at || "").localeCompare(String(b.created_at || "")) >= 0 ? a : b;
}

/**
 * The vertical finish of a rough cut: the newest stage-3 job of its flow made from it (parent_job). An older finish
 * without parent_job counts only if it was made after the rough cut, so a regenerated rough cut never inherits the
 * finish of an earlier one. Null when the rough cut has none yet.
 */
export function finishOfRough(jobs, rough) {
  const roughFlow = jobFlow(rough);
  if (!roughFlow || roughFlow.stage !== FLOW_ROUGH) return null;
  const name = jobName(rough);
  let found = null;
  for (const job of jobs || []) {
    const flow = jobFlow(job);
    if (flow?.id !== roughFlow.id || flow.stage !== FLOW_FINISH) continue;
    const fromRough = flow.parent
      ? flow.parent === name
      : String(job.created_at || "").localeCompare(String(rough.created_at || "")) >= 0;
    if (fromRough) found = newerJob(job, found);
  }
  return found;
}

/**
 * Group jobs into videos: one entry per flow and one per unlinked job. A flow shows its newest rough cut and that
 * rough cut's finish (finishOfRough); a flow whose rough cut is not listed shows its newest finish. Sorted by the
 * most recent activity first.
 */
export function groupVideos(jobs = []) {
  const flows = new Map();
  const videos = [];
  for (const job of jobs) {
    const flow = jobFlow(job);
    if (!flow) {
      videos.push({ key: `job:${jobName(job)}`, kind: "single", flowId: "", jobs: [job], rough: null, finish: null, current: job });
      continue;
    }
    const entry = flows.get(flow.id) || { key: `flow:${flow.id}`, kind: "flow", flowId: flow.id, jobs: [], rough: null, finish: null, current: null };
    entry.jobs.push(job);
    if (flow.stage === FLOW_ROUGH) entry.rough = newerJob(job, entry.rough);
    else entry.finish = newerJob(job, entry.finish);
    flows.set(flow.id, entry);
  }
  for (const entry of flows.values()) {
    if (entry.rough) entry.finish = finishOfRough(entry.jobs, entry.rough);
    entry.current = entry.finish || entry.rough || entry.jobs[0];
    videos.push(entry);
  }
  const latest = (video) => video.jobs.reduce((max, job) => (jobTime(job) > max ? jobTime(job) : max), "");
  return videos.sort((a, b) => latest(b).localeCompare(latest(a)));
}

export function hasAssetPack(job) {
  return fileMap(job).has(ASSET_PACK_MARKER);
}

function stateOf(job) {
  const group = statusGroup(job?.status);
  if (group === "failed") return "failed";
  if (group === "processing") return ["pending", "queued", "paused"].includes(job?.status) ? "queued" : "running";
  if (group === "review") return "needs";
  return "done";
}

/**
 * Where a video stands: the board column, its state, the step the creator should open next and the job behind
 * it. Columns: rough (①), edit (②), vertical (③) and done. Single-step videos sit in "vertical" until done.
 */
export function videoPhase(video) {
  if (!video) return null;
  if (video.kind !== "flow") {
    const job = video.current;
    const state = stateOf(job);
    return { column: state === "done" ? "done" : "vertical", state, step: 0, job, action: nextAction(state, 0) };
  }
  if (video.finish) {
    const state = stateOf(video.finish);
    return { column: state === "done" ? "done" : "vertical", state, step: FLOW_FINISH, job: video.finish, action: nextAction(state, FLOW_FINISH) };
  }
  const rough = video.rough;
  const state = stateOf(rough);
  if ((state === "done" || state === "needs") && hasAssetPack(rough)) {
    return { column: "edit", state: "needs", step: FLOW_EDIT, job: rough, action: "bring_back" };
  }
  if (state === "done" || state === "needs") {
    return { column: "rough", state: "needs", step: FLOW_ROUGH, job: rough, action: "export" };
  }
  return { column: "rough", state, step: FLOW_ROUGH, job: rough, action: nextAction(state, FLOW_ROUGH) };
}

function nextAction(state, step) {
  if (state === "failed") return "fix";
  if (state === "queued" || state === "running") return "progress";
  if (state === "needs") return step === FLOW_FINISH || step === 0 ? "review" : "export";
  return "open";
}

/** True when the video waits for the creator (a decision, an export, their edit, or a fix). */
export function videoNeedsYou(phase) {
  return Boolean(phase) && (phase.state === "needs" || phase.state === "failed");
}

/** Hash of the page that shows a video at a step. */
export function stageHref(job, step = 0) {
  const name = encodeURIComponent(jobName(job));
  return step === FLOW_ROUGH || step === FLOW_EDIT ? `#/jobs/${name}/${step}` : `#/jobs/${name}`;
}

/**
 * The step a job page opens on when the hash names none: stage-3 jobs show ③; a rough cut shows ② once its
 * asset pack exists (or a finish job exists), else ①.
 */
export function defaultStep(job, { hasFinish = false } = {}) {
  const flow = jobFlow(job);
  if (!flow) return 0;
  if (flow.stage === FLOW_FINISH) return FLOW_FINISH;
  const state = stateOf(job);
  if ((state === "done" || state === "needs") && (hasFinish || hasAssetPack(job))) return FLOW_EDIT;
  return FLOW_ROUGH;
}

/** The stage a failed job stopped in, for "Rerun this stage"; falls back to the advice's stage. */
export function failedStage(job, fallback = "") {
  const stage = String(job?.current_stage || "").trim();
  return stage || fallback;
}

const RENDER_STAGES = new Set(["render_review", "render_final", "render_platform_variants", "render_web_preview", "render_highlights"]);

/** True when a failure looks like a GPU encoder problem, so a CPU (libx264) retry of this job is worth offering. */
export function isEncoderFailure(job) {
  if (job?.error_advice?.code === "nvenc_unavailable") return true;
  const text = String(job?.error || "").toLowerCase();
  return RENDER_STAGES.has(String(job?.current_stage || "")) && /nvenc|openencodesession|h264_nvenc|cuda|no capable devices/.test(text);
}

/** A per-job encoder override from an advice action, accepting the older global-settings form as per-job too. */
export function cpuRetryOverride(action) {
  const overrides = action?.job_overrides;
  if (overrides && typeof overrides === "object" && overrides.render_video_encoder === "libx264") {
    return { render_video_encoder: "libx264" };
  }
  const env = action?.env;
  if (action?.type === "settings_patch_and_rerun" && env && typeof env === "object") {
    const keys = Object.keys(env);
    if (keys.length === 1 && keys[0] === "RENDER_VIDEO_ENCODER" && String(env.RENDER_VIDEO_ENCODER) === "libx264") {
      return { render_video_encoder: "libx264" };
    }
  }
  return null;
}
