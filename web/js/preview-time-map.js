import { t } from "./i18n.js";
import { escapeHtml } from "./utils.js";

const DURATION_EPS = 0.0011;
const MS = 1000;

const finiteNonneg = v => typeof v === 'number' && Number.isFinite(v) && v >= 0;
const roundMs = v => Math.round(v * MS) / MS;
const floorMs = v => Math.floor(v * MS + 1e-7) / MS;

export function formatPreviewSeconds(seconds) {
  const n = Number.isFinite(seconds) ? roundMs(seconds) : 0;
  return n.toFixed(3) + 's';
}

/**
 * The clips a video plays, from the record beside it. While one video replaces another the record holds that of the last
 * one too (`previous`); the one that names this file is used.
 */
export function readPreviewTimeline(payload, mediaFile) {
  const spans = readRecord(payload, mediaFile);
  return spans.length ? spans : readRecord(payload?.previous, mediaFile);
}

function readRecord(payload, mediaFile) {
  if (!payload || typeof payload !== 'object' || payload.version !== 1) return [];
  const m = payload.media;
  const raw = payload.spans;
  if (!m || typeof m !== 'object' || !Array.isArray(raw) || raw.length === 0) return [];
  if (!mediaFile || typeof mediaFile !== 'object') return [];
  if (typeof m.name !== 'string' || m.name !== mediaFile.name) return [];
  if (!Number.isSafeInteger(m.size_bytes) || m.size_bytes <= 0 || m.size_bytes !== mediaFile.size_bytes) return [];
  if (typeof m.modified_at_ns !== 'string' || !/^\d+$/.test(m.modified_at_ns) || m.modified_at_ns !== mediaFile.modified_at_ns) return [];

  const spans = [];
  let prevEnd = 0;
  for (let i = 0; i < raw.length; i++) {
    const s = raw[i];
    if (!s || typeof s !== 'object') return [];
    const ss = s.source_start, se = s.source_end, os = s.output_start, oe = s.output_end;
    if (!finiteNonneg(ss) || !finiteNonneg(se) || !finiteNonneg(os) || !finiteNonneg(oe)) return [];
    if (!(se > ss) || !(oe > os)) return [];
    if (i === 0 ? os !== 0 : os !== prevEnd) return [];
    if (Math.abs((se - ss) - (oe - os)) > DURATION_EPS) return [];
    spans.push({ index: i + 1, sourceStart: ss, sourceEnd: se, outputStart: os, outputEnd: oe });
    prevEnd = oe;
  }
  return spans;
}

export function mappingAtOutput(spans, seconds) {
  if (!spans.length || !Number.isFinite(seconds)) return null;
  const last = spans[spans.length - 1];
  if (seconds < 0 || seconds > last.outputEnd) return null;
  if (seconds === last.outputEnd) {
    return { sourceTime: roundMs(last.sourceEnd), outputTime: roundMs(seconds), index: last.index };
  }
  let lo = 0, hi = spans.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (spans[mid].outputStart <= seconds) lo = mid + 1;
    else hi = mid - 1;
  }
  const s = spans[hi];
  if (!s || !(seconds < s.outputEnd)) return null;
  return {
    sourceTime: roundMs(s.sourceStart + (seconds - s.outputStart)),
    outputTime: roundMs(seconds),
    index: s.index
  };
}

function seekInside(s) {
  const len = s.outputEnd - s.outputStart;
  const back = Math.min(0.001, len / 2);
  let v = floorMs(s.outputEnd - back);
  if (v < s.outputStart || v >= s.outputEnd) v = roundMs(s.outputStart);
  return v;
}

export function sourceOccurrences(spans, seconds, edge = 'point') {
  if (!spans.length || !Number.isFinite(seconds)) return [];
  const leftRule = edge === 'left';
  const result = [];
  for (const s of spans) {
    const hit = leftRule
      ? (seconds > s.sourceStart && seconds <= s.sourceEnd)
      : (seconds >= s.sourceStart && seconds < s.sourceEnd);
    if (!hit) continue;
    const atEnd = leftRule && Math.abs(seconds - s.sourceEnd) <= 1e-9;
    const outTime = atEnd ? s.outputEnd : s.outputStart + (seconds - s.sourceStart);
    const shown = roundMs(outTime);
    let seek;
    if (atEnd) seek = seekInside(s);
    else {
      seek = shown;
      if (seek >= s.outputEnd) seek = floorMs(outTime);
      if (seek < s.outputStart) seek = roundMs(s.outputStart);
    }
    result.push({ sourceTime: roundMs(seconds), outputTime: shown, seekTime: seek, index: s.index });
  }
  return result;
}

function parseCutTime(value) {
  const numeric = typeof value === "number" || (typeof value === "string" && value.trim() !== "");
  const seconds = numeric ? Number(value) : NaN;
  if (!finiteNonneg(seconds)) return null;
  const millis = seconds * MS;
  if (!Number.isSafeInteger(Math.floor(millis))) return null;
  // Python rounds a half millisecond to the nearest even integer.
  const lower = Math.floor(millis);
  return (millis - lower === 0.5 ? lower + lower % 2 : Math.round(millis)) / MS;
}

export function matchingCutRows(spans, cuts) {
  if (!spans.length || !Array.isArray(cuts)) return null;
  const rows = [];
  for (const [index, clip] of cuts.entries()) {
    if (!clip || typeof clip !== "object" || ("keep" in clip && !clip.keep)) continue;
    const start = parseCutTime(clip.start);
    const end = parseCutTime(clip.end);
    if (start === null || end === null || end <= start) continue;
    const span = spans[rows.length];
    if (!span || span.sourceStart !== start || span.sourceEnd !== end) return null;
    rows.push(index);
  }
  return rows.length === spans.length ? rows : null;
}

export function renderOccurrenceButtons(occurrences) {
  return occurrences.map(({ seekTime, outputTime, index }) => {
    const label = `${t("preview_map.output")} ${formatPreviewSeconds(outputTime)} · ${t("preview_map.occurrence").replace("{index}", index)}`;
    return `<button type="button" class="button compact-button" data-preview-output-seek="${seekTime}" data-preview-occurrence-index="${index}">${escapeHtml(label)}</button>`;
  }).join("");
}
