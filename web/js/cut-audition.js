import { cancelMediaRecovery, isMediaRecovering, prepareMediaElement, sameMediaResource } from "./session-auth.js";
import { t } from "./i18n.js";
import { escapeHtml } from "./utils.js";

const LEFT = "left";
const RIGHT = "right";
const AUDITION_SECONDS = 1.5;

const isTime = (n) => typeof n === "number" && Number.isFinite(n) && n >= 0;
const isSide = (s) => s === LEFT || s === RIGHT;

/** Native button for auditioning one side of a cut. Returns an HTML string. */
export function renderCutAuditionButton(time, side, available) {
  if (!isTime(time) || !isSide(side)) {
    throw new TypeError("renderCutAuditionButton: expected finite time and side left/right");
  }
  const key = side === LEFT ? "cut_audition.left" : "cut_audition.right";
  const label = escapeHtml(String(t(key)));
  return `<button type="button" class="button compact-button" data-cut-audition-side="${side}" data-cut-audition-time="${time}"${available ? "" : " disabled"}>${label}</button>`;
}

/** Point the shared <audio> at an owner-supplied, fixed job-file URL. */
export function syncCutAuditionAudio(audio, url, { expectedDuration, checkDuration } = {}) {
  if (!audio) return;
  const ds = audio.dataset;
  ds.cutAuditionExpectedDuration = isTime(expectedDuration) ? String(expectedDuration) : "";
  ds.cutAuditionCheckDuration = checkDuration ? "1" : "";
  const next = typeof url === "string" ? url : "";
  if (sameMediaResource(audio.getAttribute("src") || "", next)) return;
  audio.dispatchEvent(new Event("cut-audition-sourcechange"));
  audio.pause();
  if (next) {
    audio.setAttribute("src", next);
  } else {
    audio.removeAttribute("src");
    audio.load();
  }
}

/** Bind delegated clicks and media events once; returns cleanup(). */
export function bindCutAudition(root) {
  if (!root) return () => {};

  const audio = root.querySelector("audio[data-cut-audition-audio]");
  const stopBtn = root.querySelector("[data-cut-audition-stop]");
  const status = root.querySelector("[data-cut-audition-status]");
  if (!audio) return () => {};
  const ac = new AbortController();
  const signal = ac.signal;
  let seq = 0;
  let raf = 0;
  let current = null;
  let pendingPreparation = null;

  const say = (key) => { if (status) status.textContent = t(key); };
  const enableStop = (on) => { if (stopBtn) stopBtn.disabled = !on; };

  function cancel() {
    seq += 1;
    pendingPreparation?.abort();
    pendingPreparation = null;
    cancelMediaRecovery(audio);
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    current = null;
  }

  function halt(key) {
    cancel();
    audio.pause();
    enableStop(false);
    if (key) say(key);
  }

  // ready:false = no metadata yet; ok:false = legacy WAV duration mismatch.
  function durationState() {
    if (!Number.isFinite(audio.duration) || audio.duration <= 0) return { ready: false };
    const expected = Number.parseFloat(audio.dataset.cutAuditionExpectedDuration || "");
    if (audio.dataset.cutAuditionCheckDuration === "1"
        && Number.isFinite(expected) && expected > 0) {
      const tol = Math.max(0.5, expected * 0.02);
      if (Math.abs(audio.duration - expected) > tol) return { ready: true, ok: false };
    }
    return { ready: true, ok: true, dur: audio.duration };
  }

  function bounds(side, edge, dur) {
    const start = side === LEFT ? Math.max(0, edge - AUDITION_SECONDS) : edge;
    const end = Math.min(side === LEFT ? edge : edge + AUDITION_SECONDS, dur);
    return (end > start && start <= dur) ? { start, end } : null;
  }

  function checkEnd() {
    if (!current || audio.seeking || isMediaRecovering(audio) || !Number.isFinite(current.end)) return;
    if (audio.ended || audio.currentTime >= current.end) halt("cut_audition.done");
    else if (audio.paused) halt("cut_audition.stopped");
  }

  function tick() {
    if (!current) return;
    checkEnd();
    if (current) raf = requestAnimationFrame(tick);
  }

  function startTicker() {
    if (raf) cancelAnimationFrame(raf);
    raf = requestAnimationFrame(tick);
  }

  function finalize() {
    if (!current || Number.isFinite(current.end)) return;
    const s = durationState();
    if (!s.ready) return;
    if (!s.ok) { halt("cut_audition.mismatch"); return; }
    const b = bounds(current.side, current.edge, s.dur);
    if (!b) { halt("cut_audition.unavailable"); return; }
    current.start = b.start;
    current.end = b.end;
    if (Math.abs(audio.currentTime - b.start) > 0.02) {
      try {
        audio.currentTime = b.start;
      } catch {
        halt("cut_audition.error");
      }
    }
  }

  function announcePlayback() {
    finalize();
    if (!current || !Number.isFinite(current.end)) return;
    say(current.side === LEFT ? "cut_audition.playingLeft" : "cut_audition.playingRight");
    startTicker();
  }

  async function audition(side, edge) {
    cancel();
    const pending = seq;
    const controller = new AbortController();
    pendingPreparation = controller;
    audio.pause();
    enableStop(true);
    say("cut_audition.pending");
    const preparation = prepareMediaElement(audio, { signal: controller.signal });
    const ready = preparation === true ? true : await preparation;
    if (seq !== pending || controller.signal.aborted) return;
    pendingPreparation = null;
    if (!ready) { halt("cut_audition.error"); return; }
    if (!audio.getAttribute("src")) { halt("cut_audition.unavailable"); return; }

    const token = seq;
    current = { token, side, edge, start: NaN, end: NaN };
    enableStop(true);
    say("cut_audition.pending");

    const s = durationState();
    if (s.ready && !s.ok) { halt("cut_audition.mismatch"); return; }
    let start;
    if (s.ready) {
      const b = bounds(side, edge, s.dur);
      if (!b) { halt("cut_audition.unavailable"); return; }
      current.start = b.start;
      current.end = b.end;
      start = b.start;
    } else {
      start = side === LEFT ? Math.max(0, edge - AUDITION_SECONDS) : edge;
      current.start = start;
    }

    root.querySelector("#section-preview video")?.pause();
    try {
      audio.currentTime = start;
      audio.play().then(() => {
        if (current?.token === token) announcePlayback();
      }).catch(() => {
        if (current?.token === token) halt("cut_audition.error");
      });
    } catch {
      halt("cut_audition.error");
    }
  }

  function onClick(ev) {
    const el = ev.target && ev.target.closest ? ev.target : null;
    if (!el) return;
    const stop = el.closest("[data-cut-audition-stop]");
    if (stop && root.contains(stop)) { halt("cut_audition.stopped"); return; }
    const btn = el.closest("button[data-cut-audition-side]");
    if (!btn || !root.contains(btn) || btn.disabled) return;
    const side = btn.dataset.cutAuditionSide;
    const edge = Number(btn.dataset.cutAuditionTime);
    if (isSide(side) && isTime(edge)) audition(side, edge);
  }

  root.addEventListener("click", onClick, { signal });
  audio.addEventListener("loadedmetadata", finalize, { signal });
  audio.addEventListener("timeupdate", checkEnd, { signal });
  audio.addEventListener("ended", () => { if (current) halt("cut_audition.done"); }, { signal });
  audio.addEventListener("error", () => { if (current) halt("cut_audition.error"); }, { signal });
  audio.addEventListener("cut-audition-sourcechange", () => halt(""), { signal });
  root.addEventListener("play", (event) => {
    if ((current || pendingPreparation) && event.target?.matches?.("#section-preview video")) halt("cut_audition.stopped");
  }, { capture: true, signal });

  return () => {
    halt("");
    ac.abort();
    audio.removeAttribute("src");
    audio.load();
  };
}
