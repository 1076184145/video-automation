// Browser screen capture for the new-job source step. The finished clip stays
// in this module's memory until the caller explicitly consumes it; nothing is
// uploaded here. Designed for Chromium/Edge on Windows (secure localhost), but
// it only relies on the standard getDisplayMedia / MediaRecorder APIs.

export const SCREEN_RECORDING_LIMITS = Object.freeze({
  maxDurationMs: 5 * 60 * 1000,
  maxBytes: 256 * 1024 * 1024,
  chunkMs: 1000,
  tickMs: 1000,
});

// Prefer codec pairs that produce a broadly usable WebM. The caller uploads
// the result as a .webm source through the existing uploadRecordings path.
const WEBM_MIME_TYPES = [
  "video/webm;codecs=vp8,opus",
  "video/webm;codecs=vp9,opus",
  "video/webm;codecs=vp8",
  "video/webm;codecs=vp9",
  "video/webm",
];

function pickWebmMimeType() {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") return "";
  return WEBM_MIME_TYPES.find((type) => MediaRecorder.isTypeSupported(type)) || "";
}

/**
 * Create one screen-recording session. `start()` must be called directly from
 * a user click so getDisplayMedia keeps its user activation. All callbacks are
 * routed through `dispose()` so a view that has been left cannot receive them.
 */
export function createScreenRecorder(callbacks = {}) {
  let onPhase = typeof callbacks.onPhase === "function" ? callbacks.onPhase : () => {};
  let onProgress = typeof callbacks.onProgress === "function" ? callbacks.onProgress : () => {};
  let onReady = typeof callbacks.onReady === "function" ? callbacks.onReady : () => {};
  let onError = typeof callbacks.onError === "function" ? callbacks.onError : () => {};

  const noop = () => {};
  let phase = "idle";
  let stream = null;
  let videoTrack = null;
  let recorder = null;
  let mimeType = "";
  let chunks = [];
  let totalBytes = 0;
  let startedAt = 0;
  let timer = null;
  let stopRequested = false;
  let discardRequested = false;
  let disposed = false;
  let blob = null;
  let stopReason = "manual";
  let lastError = null;

  function emit(nextPhase, detail) {
    if (disposed) return;
    phase = nextPhase;
    onPhase(nextPhase, detail);
  }

  function fail(code, error) {
    if (disposed) return;
    lastError = error || null;
    onError(code, error, lastError);
  }

  function clearTimer() {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  }

  function detachTrackListener() {
    if (!videoTrack) return;
    try { videoTrack.removeEventListener("ended", handleTrackEnded); } catch { /* already gone */ }
    videoTrack = null;
  }

  function stopAllTracks(media) {
    if (!media) return;
    for (const track of media.getTracks()) {
      try { track.stop(); } catch { /* already stopped */ }
    }
  }

  function resetRecorderHandlers() {
    if (!recorder) return;
    recorder.ondataavailable = noop;
    recorder.onstop = noop;
    recorder.onerror = noop;
  }

  function handleTrackEnded() {
    // The browser's own "Stop sharing" control ends the display track.
    stop("source_ended");
  }

  function handleData(event) {
    const data = event?.data;
    if (!data || !data.size) return;
    chunks.push(data);
    totalBytes += data.size;
  }

  function checkLimits() {
    if (disposed || phase !== "recording") return;
    const elapsed = Date.now() - startedAt;
    if (elapsed >= SCREEN_RECORDING_LIMITS.maxDurationMs) {
      stop("duration_cap");
      return;
    }
    if (totalBytes >= SCREEN_RECORDING_LIMITS.maxBytes) {
      stop("size_cap");
      return;
    }
    onProgress(elapsed, totalBytes);
  }

  function finalize() {
    if (disposed) return;
    clearTimer();
    detachTrackListener();
    stopAllTracks(stream);
    resetRecorderHandlers();
    recorder = null;
    stream = null;

    const captured = chunks;
    const reason = stopReason;
    chunks = [];
    totalBytes = 0;
    stopReason = "manual";

    if (!discardRequested && captured.length) {
      blob = new Blob(captured, { type: mimeType || "video/webm" });
      mimeType = "";
      emit("ready", { reason, size: blob.size });
      onReady(blob, { size: blob.size, reason });
    } else {
      mimeType = "";
      emit("idle", { reason });
      if (!discardRequested && !captured.length) fail("empty", new Error("No recording data was captured"));
    }
    discardRequested = false;
  }

  function stop(reason = "manual") {
    if (disposed) return;
    if (phase === "requesting") {
      stopRequested = true;
      stopReason = reason;
      return;
    }
    if (phase !== "recording" || !recorder || recorder.state === "inactive") return;
    stopReason = reason;
    emit("stopping", { reason });
    try {
      recorder.stop();
    } catch {
      finalize();
    }
  }

  async function start() {
    if (disposed || phase !== "idle") return false;
    emit("requesting");
    const mediaDevices = globalThis.navigator?.mediaDevices;
    if (!mediaDevices?.getDisplayMedia || typeof MediaRecorder === "undefined") {
      fail("unsupported", new Error("Screen recording is not supported in this browser"));
      emit("idle");
      return false;
    }

    let displayStream;
    try {
      // No await before this call: getDisplayMedia needs the click activation.
      // audio:true asks for display audio; the picker decides what is shared.
      displayStream = await mediaDevices.getDisplayMedia({
        video: { frameRate: { ideal: 30, max: 30 } },
        audio: true,
      });
    } catch (error) {
      // Denied or cancelled: no tracks exist and no recorded data is lost.
      const code = error?.name === "NotAllowedError" ? "denied"
        : error?.name === "AbortError" ? "cancelled"
          : error?.name === "NotFoundError" ? "unavailable" : "failed";
      fail(code, error);
      emit("idle");
      return false;
    }

    if (disposed || stopRequested) {
      stopAllTracks(displayStream);
      stopRequested = false;
      discardRequested = false;
      emit("idle");
      return false;
    }

    const selectedType = pickWebmMimeType();
    const video = displayStream.getVideoTracks()[0] || null;
    if (!selectedType || !video) {
      stopAllTracks(displayStream);
      fail("unsupported", new Error("No supported WebM video recorder is available"));
      emit("idle");
      return false;
    }
    if (!displayStream.getAudioTracks().length) onError("no_display_audio", null);

    stream = displayStream;
    videoTrack = video;
    mimeType = selectedType;
    try {
      recorder = new MediaRecorder(stream, { mimeType: selectedType });
    } catch (error) {
      stopAllTracks(stream);
      stream = null;
      videoTrack = null;
      mimeType = "";
      fail("unsupported", error);
      emit("idle");
      return false;
    }
    recorder.ondataavailable = handleData;
    recorder.onerror = (event) => {
      fail("failed", event?.error || new Error("MediaRecorder failed"));
      stop("failed");
    };
    recorder.onstop = finalize;
    videoTrack.addEventListener("ended", handleTrackEnded);

    try {
      recorder.start(SCREEN_RECORDING_LIMITS.chunkMs);
    } catch (error) {
      detachTrackListener();
      resetRecorderHandlers();
      stopAllTracks(stream);
      stream = null;
      recorder = null;
      mimeType = "";
      fail("failed", error);
      emit("idle");
      return false;
    }
    startedAt = Date.now();
    chunks = [];
    totalBytes = 0;
    timer = setInterval(checkLimits, SCREEN_RECORDING_LIMITS.tickMs);
    emit("recording");
    return true;
  }

  function consume() {
    const result = blob;
    blob = null;
    if (result && phase === "ready") emit("idle");
    return result;
  }

  function discard() {
    if (disposed) return;
    if (phase === "requesting") {
      stopRequested = true;
      discardRequested = true;
      return;
    }
    if (phase === "recording" || phase === "stopping") {
      discardRequested = true;
      stop("discard");
      return;
    }
    blob = null;
    chunks = [];
    totalBytes = 0;
    stopRequested = false;
    emit("idle");
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    clearTimer();
    detachTrackListener();
    if (recorder) {
      resetRecorderHandlers();
      if (recorder.state !== "inactive") {
        try { recorder.stop(); } catch { /* ignore */ }
      }
    }
    stopAllTracks(stream);
    stopRequested = false;
    discardRequested = false;
    recorder = null;
    stream = null;
    chunks = [];
    blob = null;
    totalBytes = 0;
    mimeType = "";
    onPhase = noop;
    onProgress = noop;
    onReady = noop;
    onError = noop;
  }

  return { start, stop, getBlob: () => blob, consume, discard, dispose };
}
