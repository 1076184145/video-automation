import { renderCutAuditionButton } from "./cut-audition.js";
import { t } from "./i18n.js";
import { renderOccurrenceButtons, sourceOccurrences } from "./preview-time-map.js";
import { escapeHtml } from "./utils.js";

const WORD_WINDOW_SECONDS = 0.5;
const MAX_NEARBY_WORDS = 4;

function numberOrNull(value) {
  const validType = typeof value === "number" || (typeof value === "string" && value.trim() !== "");
  const parsed = validType ? Number(value) : NaN;
  return Number.isFinite(parsed) ? parsed : null;
}

function validRange(value) {
  const start = numberOrNull(value?.start);
  const end = numberOrNull(value?.end);
  return start !== null && start >= 0 && end !== null && end > start ? { start, end } : null;
}

function asList(value) {
  return Array.isArray(value) ? value : [];
}

function readWords(transcript) {
  const words = [];
  for (const segment of asList(transcript?.segments)) {
    for (const entry of asList(segment?.words)) {
      const range = validRange(entry);
      const rawText = entry?.word ?? entry?.text;
      const text = typeof rawText === "string" ? rawText.trim() : "";
      if (range && text) words.push({ ...range, text });
    }
  }
  return words;
}

function nearbyWords(time, words) {
  return words
    .filter(word => word.start <= time + WORD_WINDOW_SECONDS && word.end >= time - WORD_WINDOW_SECONDS)
    .map(word => ({
      ...word,
      straddles: word.start < time && time < word.end,
      distance: Math.max(word.start - time, time - word.end, 0),
    }))
    .sort((a, b) => Number(b.straddles) - Number(a.straddles) || a.distance - b.distance || a.start - b.start)
    .slice(0, MAX_NEARBY_WORDS)
    .sort((a, b) => a.start - b.start);
}

function waveformPeak(time, waveform) {
  const data = asList(waveform?.data);
  const bits = numberOrNull(waveform?.bits);
  const channels = numberOrNull(waveform?.channels) ?? 1;
  const sampleRate = numberOrNull(waveform?.sample_rate) ?? 0;
  const samplesPerPixel = numberOrNull(waveform?.samples_per_pixel) ?? 0;
  const pixelsPerSecond = numberOrNull(waveform?.pixels_per_second)
    ?? (samplesPerPixel > 0 ? sampleRate / samplesPerPixel : 0);
  const sampleCount = Math.floor(data.length / 2);
  if (channels !== 1 || (bits !== 8 && bits !== 16) || pixelsPerSecond <= 0 || sampleCount === 0) return null;

  const center = Math.floor(time * pixelsPerSecond);
  const radius = Math.min(16, Math.max(1, Math.round(pixelsPerSecond * 0.05)));
  let peak = null;
  for (let index = Math.max(0, center - radius); index <= Math.min(sampleCount - 1, center + radius); index += 1) {
    const minimum = numberOrNull(data[index * 2]);
    const maximum = numberOrNull(data[index * 2 + 1]);
    if (minimum !== null && maximum !== null) peak = Math.max(peak ?? 0, Math.abs(minimum), Math.abs(maximum));
  }
  return peak === null ? null : Math.min(1, peak / 2 ** (bits - 1));
}

export function collectCutEvidence(payload) {
  const clips = asList(payload?.cuts?.clips)
    .filter(clip => clip?.keep ?? true)
    .map(validRange)
    .filter(clip => clip && Math.round((clip.end - clip.start) * 1000) > 0);

  if (clips.length < 2) return [];
  const words = readWords(payload?.transcript);
  const rawSilences = payload?.silence?.silences;
  const intervals = asList(rawSilences).map(validRange).filter(Boolean);
  const silenceAvailable = Array.isArray(rawSilences)
    && (rawSilences.length === 0 || intervals.length > 0)
    && !["failed", "skipped", "unavailable"].includes(payload.silence.status);

  const sideAt = (time) => ({
    time,
    words: nearbyWords(time, words),
    wordsAvailable: words.length > 0,
    silence: intervals.find(interval => interval.start <= time && time <= interval.end),
    silenceAvailable,
    waveformPeak: waveformPeak(time, payload.waveform),
  });

  const joins = [];
  for (let index = 0; index + 1 < clips.length; index += 1) {
    const leftTime = Number(clips[index].end.toFixed(3));
    const rightTime = Number(clips[index + 1].start.toFixed(3));
    if (leftTime === rightTime) continue;
    joins.push({ left: sideAt(leftTime), right: sideAt(rightTime) });
  }
  return joins;
}

function seconds(time) {
  return `${time.toFixed(3)}s`;
}

function renderWords(side) {
  if (!side.words.length) {
    const key = side.wordsAvailable ? "words.none" : "words.unavailable";
    return `<p class="muted">${escapeHtml(t(`cut_evidence.${key}`))}</p>`;
  }
  const items = side.words.map(word => {
    const text = escapeHtml(word.text);
    const label = word.straddles ? `<mark>${text}</mark> · ${escapeHtml(t("cut_evidence.word.straddles"))}` : text;
    return `<li>${label} <span class="meta">${seconds(word.start)}–${seconds(word.end)}</span></li>`;
  });
  return `<ul class="cut-evidence-words">${items.join("")}</ul>`;
}

function renderSilence(side) {
  if (!side.silenceAvailable) return `<p class="muted">${escapeHtml(t("cut_evidence.silence.unknown"))}</p>`;
  if (!side.silence) return `<p class="muted">${escapeHtml(t("cut_evidence.silence.outside"))}</p>`;
  return `<p>${escapeHtml(t("cut_evidence.silence.inside"))} <span class="meta">${seconds(side.silence.start)}–${seconds(side.silence.end)}</span></p>`;
}

function renderSide(side, key, edge, auditionAvailable, previewSpans) {
  const waveform = side.waveformPeak === null ? ""
    : `<p>${escapeHtml(t("cut_evidence.wave.peak"))} <span class="meta">${Math.round(side.waveformPeak * 100)}%</span></p>`;
  const positions = renderOccurrenceButtons(sourceOccurrences(previewSpans, side.time, edge));
  return `<div class="cut-evidence-side">
    <h4>${escapeHtml(t(key))} <span class="meta">${seconds(side.time)}</span></h4>
    ${renderCutAuditionButton(side.time, edge, auditionAvailable)}
    ${positions ? `<div class="preview-occurrences">${positions}</div>` : ""}
    ${renderWords(side)}${renderSilence(side)}${waveform}
  </div>`;
}

export function renderCutEvidence(payload, { auditionAvailable = false, previewSpans = [], stalePreview = false } = {}) {
  const joins = collectCutEvidence(payload);
  if (!joins.length) return `<p class="empty">${escapeHtml(t("cut_evidence.empty"))}</p>`;
  const notice = stalePreview ? `<p class="muted">${escapeHtml(t("preview_map.stale_cuts"))}</p>` : "";
  return notice + joins.map(({ left, right }, index) => `
    <details class="cut-evidence-item" data-cut-evidence-join="${index + 1}">
      <summary>${escapeHtml(t("cut_evidence.join"))} ${index + 1} · ${seconds(left.time)} → ${seconds(right.time)}</summary>
      <div class="cut-evidence-join">
        ${renderSide(left, "cut_evidence.side.left", "left", auditionAvailable, previewSpans)}
        ${renderSide(right, "cut_evidence.side.right", "right", auditionAvailable, previewSpans)}
      </div>
    </details>`).join("");
}
