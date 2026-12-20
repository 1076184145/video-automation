export const STAGES = [
  "probe",
  "detect_corruption",
  "extract_audio",
  "transcribe",
  "detect_silence",
  "detect_freeze",
  "detect_scenes",
  "plan_cuts",
  "refine_cuts",
  "style_subtitles",
  "plan_crop",
  "plan_uvr",
  "plan_render",
  "render_review",
  "render_final",
  "render_web_preview"
];

export const STATUS_TO_STAGE = Object.freeze({
  probing: "probe",
  detecting_corruption: "detect_corruption",
  extracting_audio: "extract_audio",
  transcribing: "transcribe",
  detecting_silence: "detect_silence",
  detecting_freeze: "detect_freeze",
  detecting_scenes: "detect_scenes",
  planning_cuts: "plan_cuts",
  refining_cuts: "refine_cuts",
  styling_subtitles: "style_subtitles",
  planning_crop: "plan_crop",
  planning_uvr: "plan_uvr",
  planning_render: "plan_render",
  rendering_review: "render_review",
  rendering_final: "render_final",
  rendering_web_preview: "render_web_preview"
});

export function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function basename(path) {
  return String(path || "").split(/[\\/]/).pop() || path || "";
}

export function jobName(job) {
  return basename(job.job_dir);
}

export function statusGroup(status) {
  if (status === "failed" || status === "canceled") return "failed";
  if (status === "done") return "done";
  if (status === "needs_review") return "review";
  return "processing";
}

export function statusLabelKey(status) {
  if (status === "canceled") return "status.canceled";
  return `status.${statusGroup(status)}`;
}

export function formatTime(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  const total = Math.floor(value);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function formatDate(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

/**
 * A compact date and time for dense rows ("Dec 16, 08:50 AM" / "12月16日 08:50"); the full value belongs in a
 * title attribute. Pass the UI locale (uiLocale() in i18n.js) so the month name matches the surrounding text.
 * Missing or unparseable values give "", so a row leaves the cell out instead of showing raw text.
 */
export function formatShortDate(value, locale = undefined) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(locale, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function progressForJob(job) {
  if (["done", "needs_review", "failed", "canceled"].includes(job?.status)) return 100;
  const stage = job?.current_stage || stageForStatus(job?.status);
  const index = STAGES.indexOf(stage);
  return index >= 0 ? Math.round(((index + 1) / STAGES.length) * 100) : 0;
}

export function stageForStatus(status) {
  return STATUS_TO_STAGE[status] || "";
}

/** The job's current files. Output of an earlier cut plan or video, which the server marks, is not current. */
export function fileMap(job) {
  return new Map((job.files || []).filter((file) => !file.from_earlier_plan).map((file) => [file.name, file]));
}

/** Output in the job folder that does not belong to the clips its plan keeps now. */
export function earlierPlanFiles(job) {
  return new Map((job.files || []).filter((file) => file.from_earlier_plan).map((file) => [file.name, file]));
}

/**
 * Why the job has no current video although there are old files: "cut_plan_empty" when its plan keeps no clips,
 * "render_invalid" when the video it would deliver is damaged, "render_outdated" when it shows other clips than the plan
 * keeps, else "".
 */
export function earlierPlanReason(job) {
  const earlier = earlierPlanFiles(job || {});
  if ([...earlier.values()].some((file) => (file.earlier_reason || "cut_plan_empty") === "cut_plan_empty")) return "cut_plan_empty";
  const files = new Set((job?.files || []).map((file) => file.name));
  const video = earlier.get(files.has("final.mp4") ? "final.mp4" : "review.mp4");
  if (!video) return "";
  return video.earlier_reason === "render_invalid" ? "render_invalid" : "render_outdated";
}

/** A job file's modification time in nanoseconds, or null when the server does not send one. */
function fileModifiedNs(entry) {
  const ns = entry?.modified_at_ns;
  if (typeof ns === "string" && /^\d+$/.test(ns)) return BigInt(ns);
  const seconds = Number(entry?.modified_at);
  return Number.isFinite(seconds) && seconds > 0 ? BigInt(Math.floor(seconds)) * 1000000000n : null;
}

/**
 * True when web_preview.mp4 is older than the video it is made from (final.mp4, else review.mp4), as after a
 * single-stage rerun of render_final, which does not rerun render_web_preview. The server applies the same rule
 * before it reuses a preview. Without both times the preview counts as current.
 */
export function webPreviewIsStale(files) {
  const preview = fileModifiedNs(files.get("web_preview.mp4"));
  const source = fileModifiedNs(files.get("final.mp4") || files.get("review.mp4"));
  return preview !== null && source !== null && preview < source;
}

export function isTerminal(status) {
  return ["done", "needs_review", "failed", "canceled"].includes(status);
}
