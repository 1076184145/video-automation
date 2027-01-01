import { API, requestJson } from "./api.js";
import { t } from "./i18n.js";
import { requestFileToken } from "./session-auth.js";
import { parseClipTime } from "./clip-time.js";

const categories = ["subtitle", "visual", "voiceover", "music", "pacing", "other"];
const statuses = ["pending", "fixed", "keep"];
export const reviewVideos = new Set(["final.mp4", "review.mp4", "web_preview.mp4"]);
const label = key => t("review_markers." + key);
export function reviewTime(ms) {
  if (!Number.isSafeInteger(ms) || ms < 0) return "";
  const hours = Math.floor(ms / 3600000);
  const minutes = Math.floor(ms / 60000) % 60;
  const seconds = Math.floor(ms / 1000) % 60;
  return [hours, minutes, seconds].map(v => String(v).padStart(2, "0")).join(":") + "." + String(ms % 1000).padStart(3, "0");
}
export function markerActive(marker, ms) {
  return marker.end_ms == null ? Math.abs(ms - marker.start_ms) <= 250 : ms >= marker.start_ms && ms <= marker.end_ms;
}
export function reviewFields(start, end, duration, category, status, comment) {
  const parse = value => Math.round(parseClipTime(value) * 1000);
  const start_ms = parse(start);
  const end_ms = String(end).trim() ? parse(end) : null;
  if (!Number.isSafeInteger(start_ms) || start_ms < 0 || start_ms > duration ||
      (end_ms !== null && (!Number.isSafeInteger(end_ms) || end_ms <= start_ms || end_ms > duration))) throw new Error(label("bad_time"));
  if (!String(comment).trim()) throw new Error(label("empty_comment"));
  if (!categories.includes(category) || !statuses.includes(status)) throw new Error(label("invalid"));
  return {start_ms, end_ms, category, status, comment};
}
export function reviewMutation(snapshot, action, marker) {
  return {video: snapshot.video.name, expected_revision: snapshot.revision, video_version: snapshot.video_version, action, marker};
}
const apiPath = job => "/jobs/" + encodeURIComponent(job) + "/review-markers";
function post(job, body, suffix = "") {
  return requestJson(apiPath(job) + suffix, {method: "POST", body: JSON.stringify(body), headers: {"Content-Type": "application/json"}, timeout: 120000, retries: 0});
}
function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function button(text, action, className = "button compact-button") {
  const node = element("button", className, text);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function field(container, title, control) {
  const wrapper = element("label", "review-marker-field");
  wrapper.append(element("span", "", title), control);
  container.append(wrapper);
}
function choices(values, selected) {
  const select = element("select");
  for (const value of values) {
    const option = element("option", "", label(value));
    option.value = value;
    select.append(option);
  }
  select.value = selected;
  return select;
}
async function clipboard(text) {
  if (navigator.clipboard?.writeText && window.isSecureContext) return navigator.clipboard.writeText(text);
  const input = element("textarea");
  input.value = text;
  document.querySelector(".review-marker-dialog").append(input);
  input.select();
  const success = document.execCommand("copy");
  input.remove();
  if (!success) throw new Error(label("copy_failed"));
}

/** One owner-only, local review workspace. Never writes cuts, transcript, or render state.
 * The modal is outside the app's live-replaced sections; original source timeline is left intact. */
export function createReviewMarkerController(app, defaultJob) {
  let dialog = null;
  let video = null;
  let job = defaultJob;
  let snapshot = null;
  let editor = null;
  let busy = false;
  let blocked = false;
  let activeRun = 0;
  let priorFocus = null;
  let wantedVideo = "";
  let controls = null;
  let rangeStart = null;
  let exportBox = null;
  let list = null;
  let track = null;
  let clock = null;
  let message = null;
  let formHost = null;
  let selectedId = "";
  let playhead = null;
  let refresh = null;
  let frameObserver = null;
  let frameQueue = [];
  let framesInFlight = 0;
  function resetFrames() {
    frameObserver?.disconnect();
    frameObserver = null;
    frameQueue = [];
  }
  function pumpFrames() {
    while (framesInFlight < 4 && frameQueue.length) {
      const {img, path, owner, revision, run} = frameQueue.shift();
      if (run !== activeRun || !img.isConnected) continue;
      framesInFlight++;
      requestFileToken(owner, path).then(token => {
        if (token && run === activeRun && img.isConnected) img.src = API.jobFileUrl(owner, path, false, revision);
      }).catch(() => {}).finally(() => {framesInFlight--; pumpFrames();});
    }
  }
  function observeFrame(img, path) {
    const entry = {img, path, owner: job, revision: snapshot.revision, run: activeRun};
    if (!globalThis.IntersectionObserver) {
      frameQueue.push(entry);
      pumpFrames();
      return;
    }
    if (!frameObserver) frameObserver = new IntersectionObserver(entries => {
      for (const observed of entries) {
        if (!observed.isIntersecting) continue;
        const target = observed.target;
        frameObserver?.unobserve(target);
        if (target.reviewFrameEntry) frameQueue.push(target.reviewFrameEntry);
      }
      pumpFrames();
    }, {root: dialog, rootMargin: "300px"});
    img.reviewFrameEntry = entry;
    frameObserver.observe(img);
  }
  const dirty = () => Boolean(editor || rangeStart !== null || busy);
  const enabled = () => Boolean(snapshot && !snapshot.video_changed && !blocked && !busy && video?.readyState >= 1 && !video.error);
  const currentMs = () => Math.max(0, Math.min(snapshot?.video.duration_ms ?? 0, Math.round(video.currentTime * 1000)));
  function notify(text) { if (message) message.textContent = text; }
  function updateControls() {
    if (!controls) return;
    for (const item of dialog.querySelectorAll("[data-marker-mutation]")) item.disabled = !enabled() || Boolean(editor) || (rangeStart !== null && item !== controls.querySelector("[data-marker-range]"));
    for (const item of dialog.querySelectorAll("[data-marker-jump]")) item.disabled = blocked || Boolean(snapshot?.video_changed);
    if (editor) {
      for (const item of editor.form.querySelectorAll("button,input,textarea,select")) item.disabled = busy;
      editor.save.disabled = !enabled();
    }
    for (const item of formHost.querySelectorAll("[data-marker-archive]")) item.disabled = busy || blocked;
    refresh.disabled = busy;
  }
  function dispose() {
    activeRun++;
    resetFrames();
    video?.pause();
    if (video) { video.removeAttribute("src"); video.load(); }
    dialog?.remove();
    dialog = video = snapshot = editor = rangeStart = controls = formHost = message = list = track = clock = playhead = refresh = exportBox = null;
    busy = blocked = false;
    if (priorFocus?.isConnected) priorFocus.focus({preventScroll: true});
    else app.querySelector("[data-review-marker-entry], [data-review-final]")?.focus({preventScroll: true});
    priorFocus = null;
  }
  function close() {
    if (busy) return;
    if (dirty() && !window.confirm(label("discard"))) return;
    dispose();
  }
  function seek(ms, pause = true) {
    if (!video || !snapshot || snapshot.video_changed || blocked || video.readyState < 1 || video.error) return;
    if (pause) video.pause();
    video.currentTime = Math.min(video.duration, Math.max(0, ms / 1000));
    syncClock();
  }
  function syncClock() {
    if (!video || !snapshot || !clock) return;
    const ms = currentMs();
    clock.textContent = reviewTime(ms) + " / " + reviewTime(snapshot.video.duration_ms);
    if (playhead) playhead.style.left = Math.min(100, ms / Math.max(1, snapshot.video.duration_ms) * 100) + "%";
    for (const node of list.querySelectorAll("[data-marker-index]")) {
      const marker = snapshot.markers[Number(node.dataset.markerIndex)];
      if (marker) node.classList.toggle("review-marker-active", !snapshot.video_changed && (markerActive(marker, ms) || marker.id === selectedId));
    }
  }
  function renderList() {
    if (!snapshot || !list) return;
    resetFrames();
    list.replaceChildren();
    track.replaceChildren();
    playhead = element("span", "review-marker-playhead");
    track.append(playhead);
    const sorted = snapshot.markers.map((marker, index) => ({marker, index})).sort((a,b) => a.marker.start_ms - b.marker.start_ms || a.index - b.index);
    if (!sorted.length) list.append(element("p", "muted", label("empty")));
    const duration = Math.max(1, snapshot.video.duration_ms);
    for (const {marker, index} of sorted) {
      const title = reviewTime(marker.start_ms) + (marker.end_ms == null ? "" : " – " + reviewTime(marker.end_ms));
      const jump = () => { selectedId = marker.id; seek(marker.start_ms); };
      const mark = button(title, jump, "review-marker-tick");
      mark.textContent = "";
      mark.title = title + " · " + label(marker.category) + " · " + marker.comment;
      mark.setAttribute("aria-label", title + " " + label(marker.category));
      mark.style.left = Math.min(100, marker.start_ms / duration * 100) + "%";
      mark.style.top = (index % 3) * 12 + 3 + "px";
      if (marker.end_ms != null) {
        mark.classList.add("review-marker-span");
        mark.style.width = Math.max(0, (marker.end_ms - marker.start_ms) / duration * 100) + "%";
      }
      mark.dataset.markerJump = "1";
      mark.disabled = Boolean(snapshot.video_changed || blocked);
      track.append(mark);
      const row = element("article", "review-marker-row");
      row.dataset.markerIndex = String(index);
      const text = element("div", "review-marker-copy");
      const head = element("div", "review-marker-row-title");
      const select = button(title, jump);
      select.dataset.markerJump = "1";
      select.disabled = Boolean(snapshot.video_changed || blocked);
      head.append(select, element("b", "", label(marker.category)), element("span", "badge", label(marker.status)));
      text.append(head, element("p", "review-marker-comment", marker.comment));
      const actions = element("div", "review-marker-actions");
      const changeStatus = choices(statuses, marker.status);
      changeStatus.setAttribute("aria-label", label("status"));
      changeStatus.dataset.markerMutation = "1";
      changeStatus.addEventListener("change", () => mutate("update", {id: marker.id, status: changeStatus.value}));
      actions.append(changeStatus);
      const edit = button(label("edit"), () => editMarker(marker));
      const remove = button(label("delete"), () => {
        if (window.confirm(label("delete_confirm"))) mutate("delete", {id: marker.id});
      });
      for (const b of [edit, remove]) { b.dataset.markerMutation = "1"; actions.append(b); }
      if (marker.screenshot?.status === "failed") {
        const retry = button(label("retry_frame"), () => mutate("update", {id: marker.id, retry_screenshot: true}));
        retry.dataset.markerMutation = "1";
        actions.append(element("span", "muted", label("frame_failed")), retry);
      }
      text.append(actions);
      row.append(text);
      list.append(row);
      // Each image uses its own capability, not a guessed URL or session bearer.
      if (marker.screenshot?.status === "ready" && typeof marker.screenshot.path === "string") {
        const img = element("img", "review-marker-frame");
        img.alt = label("screenshot") + " " + title;
        img.loading = "lazy";
        row.prepend(img);
        observeFrame(img, marker.screenshot.path);
      }
    }
    updateControls();
    syncClock();
  }
  function cancelEdit() {
    editor = null;
    rangeStart = null;
    formHost.replaceChildren();
    updateControls();
  }
  function editMarker(marker = null, start = currentMs(), end = null) {
    if (!enabled() || editor) return;
    video.pause();
    rangeStart = null;
    const form = element("form", "review-marker-form");
    const timing = element("div", "review-marker-timing");
    const startInput = element("input");
    startInput.value = reviewTime(marker?.start_ms ?? start);
    const endInput = element("input");
    endInput.value = reviewTime(marker ? marker.end_ms : end);
    field(timing, label("start"), startInput);
    field(timing, label("end"), endInput);
    const setEnd = button(label("set_end"), () => { endInput.value = reviewTime(currentMs()); });
    timing.append(setEnd);
    const category = choices(categories, marker?.category || "other");
    const status = choices(statuses, marker?.status || "pending");
    field(timing, label("category"), category);
    field(timing, label("status"), status);
    const notes = element("textarea");
    notes.rows = 3;
    notes.required = true;
    notes.maxLength = 2000;
    notes.value = marker?.comment || "";
    form.append(timing);
    field(form, label("comment"), notes);
    const actions = element("div", "review-marker-actions");
    const save = element("button", "button primary", label("save") + " (Ctrl+Enter)");
    save.type = "submit";
    actions.append(button(label("cancel"), cancelEdit), save);
    form.append(actions);
    editor = {form, notes, save};
    form.addEventListener("submit", e => {
      e.preventDefault();
      if (!enabled()) return;
      try {
        const fields = reviewFields(startInput.value, endInput.value, snapshot.video.duration_ms, category.value, status.value, notes.value);
        mutate(marker ? "update" : "create", marker ? {...fields, id: marker.id} : fields, true);
      } catch (error) { notify(error.message); }
    });
    formHost.replaceChildren(form);
    notes.focus();
    updateControls();
  }
  function range() {
    if (!enabled() || editor) return;
    if (rangeStart === null) {
      rangeStart = currentMs();
      notify(label("range_start") + " " + reviewTime(rangeStart));
      updateControls();
    } else {
      const end = currentMs();
      if (end <= rangeStart) { notify(label("bad_time")); return; }
      editMarker(null, rangeStart, end);
    }
  }
  function clearExport() { exportBox?.replaceChildren(); }
  async function loadSnapshot({discard = false} = {}) {
    if (busy) return;
    if (discard && dirty() && !window.confirm(label("discard"))) return;
    const run = activeRun;
    busy = true;
    updateControls();
    try {
      const next = await requestJson(apiPath(job) + "?" + new URLSearchParams({video: wantedVideo}));
      if (run !== activeRun) return;
      if (next.video.name !== wantedVideo || next.time_basis !== "output") throw new Error(label("invalid"));
      cancelEdit();
      snapshot = next;
      blocked = false;
      clearExport();
      const token = await requestFileToken(job, wantedVideo);
      if (run !== activeRun) return;
      if (!token) throw new Error(label("file_unavailable"));
      const identity = next.video_changed ? next.current_video_version : next.video_version;
      const url = API.jobFileUrl(job, wantedVideo, false, identity);
      if (video.getAttribute("src") !== url) { video.pause(); video.src = url; }
      notify(next.video_changed ? label("video_changed") : "");
      renderList();
      if (next.video_changed) {
        const archive = button(label("archive"), async () => {
          if (!window.confirm(label("archive_confirm"))) return;
          await mutate("archive", null);
        });
        archive.dataset.markerArchive = "1";
        formHost.append(archive);
      }
    } catch (error) {
      if (run === activeRun) { blocked = true; notify(error.message || label("invalid")); }
    } finally { if (run === activeRun) { busy = false; updateControls(); } }
  }
  async function mutate(action, marker, closeEditor = false) {
    if (busy || !snapshot || (action !== "archive" && (!enabled() || (editor && !closeEditor) || rangeStart !== null))) return;
    const run = activeRun;
    busy = true;
    updateControls();
    try {
      const body = reviewMutation(snapshot, action, marker);
      if (action === "archive") body.current_video_version = snapshot.current_video_version;
      const next = await post(job, body);
      if (run !== activeRun) return;
      snapshot = next;
      if (closeEditor || action === "archive") cancelEdit();
      clearExport();
      notify(label("saved"));
      renderList();
    } catch (error) {
      if (run !== activeRun) return;
      // A missing response may mean the save succeeded. Never blindly reissue a create.
      if ((error.status === 409 && ["review_revision_conflict", "review_video_changed"].includes(error.payload?.error?.code)) || !error.status || error.status >= 500) {
        blocked = true;
        notify(label("conflict") + " " + (error.message || ""));
      } else notify(error.message || label("invalid"));
    } finally { if (run === activeRun) {busy = false; updateControls();} }
  }
  async function exportList() {
    if (!enabled() || editor || rangeStart !== null) return;
    const run = activeRun;
    busy = true;
    updateControls();
    try {
      const result = await post(job, {video: wantedVideo, expected_revision: snapshot.revision, video_version: snapshot.video_version}, "/export");
      if (run !== activeRun) return;
      clearExport();
      for (const kind of ["markdown", "json"]) {
        const path = result[kind + "_path"];
        const absolute = result[kind + "_absolute_path"];
        if (typeof path !== "string" || !path) continue;
        const token = await requestFileToken(job, path);
        if (run !== activeRun) return;
        if (token) {
          const link = element("a", "button compact-button", label("download_" + kind));
          link.href = API.jobFileUrl(job, path, true);
          link.download = "";
          exportBox.append(link);
        }
        if (typeof absolute === "string" && absolute) exportBox.append(button(label("copy_" + kind), async () => {
          try {await clipboard(absolute); notify(label("copied"));} catch (error) {notify(error.message);}
        }));
        if (!token) notify(label("file_unavailable"));
      }
    } catch (error) {
      if (run === activeRun) {
        if (error.status === 409 && ["review_revision_conflict", "review_video_changed"].includes(error.payload?.error?.code)) blocked = true;
        notify((blocked ? label("conflict") + " " : "") + (error.message || ""));
      }
    } finally { if (run === activeRun) {busy = false; updateControls();} }
  }
  function open(targetJob, filename, origin) {
    if (dialog || !reviewVideos.has(filename)) return;
    job = targetJob || defaultJob;
    wantedVideo = filename;
    priorFocus = origin || document.activeElement;
    app.querySelectorAll("video,audio").forEach(media => media.pause());
    dialog = element("dialog", "review-marker-dialog");
    dialog.setAttribute("aria-label", label("title"));
    const header = element("header", "review-marker-header");
    header.append(element("h2", "", label("title") + " · " + filename), button(label("exit"), close));
    video = element("video", "review-marker-video");
    video.controls = true;
    video.preload = "metadata";
    video.playsInline = true;
    video.setAttribute("aria-label", filename);
    for (const name of ["timeupdate", "seeked", "loadedmetadata", "error"]) video.addEventListener(name, () => {syncClock(); updateControls();});
    track = element("div", "review-marker-track");
    track.setAttribute("aria-label", label("output_time"));
    track.addEventListener("click", e => {
      if (e.target !== track || !snapshot) return;
      const bounds = track.getBoundingClientRect();
      seek((e.clientX - bounds.left) / bounds.width * snapshot.video.duration_ms);
    });
    clock = element("span", "review-marker-clock");
    controls = element("div", "review-marker-actions");
    for (const [title, fn] of [[label("add") + " (M)", () => editMarker()], [label("range"), range], [label("export"), exportList]]) {
      const b = button(title, fn);
      b.dataset.markerMutation = "1";
      if (fn === range) b.dataset.markerRange = "1";
      controls.append(b);
    }
    refresh = button(label("reload"), () => loadSnapshot({discard: true}));
    controls.append(refresh);
    message = element("p", "review-marker-message", label("loading"));
    message.setAttribute("role", "status");
    formHost = element("div");
    list = element("div", "review-marker-list");
    exportBox = element("div", "review-marker-actions");
    dialog.append(header, video, element("p", "muted", label("output_time")), track, clock, controls, message, formHost, exportBox, list);
    dialog.addEventListener("cancel", e => {e.preventDefault(); close();});
    document.body.append(dialog);
    dialog.showModal();
    video.tabIndex = 0;
    video.focus({preventScroll: true});
    loadSnapshot();
  }
  function handleKeydown(event) {
    if (!dialog) return false;
    if (event.defaultPrevented) return true;
    if (event.isComposing) return true;
    const key = event.key.toLowerCase();
    const typing = event.target?.closest?.("input,textarea,select,[contenteditable]");
    // Native text undo and normal editing shortcuts must never reach the clip editor.
    if (event.ctrlKey || event.metaKey) {
      if (key === "enter" && editor && enabled()) {event.preventDefault(); editor.form.requestSubmit();}
      return true;
    }
    if (key === "escape") {
      event.preventDefault();
      if (!busy && (editor || rangeStart !== null)) cancelEdit();
      else close();
      return true;
    }
    if (typing || event.altKey || event.repeat) return true;
    if (key === "m") {event.preventDefault(); editMarker();}
    else if (event.code === "Space" && !event.target?.closest?.("button,a")) {
      event.preventDefault(); if (video.paused) video.play().catch(() => {}); else video.pause();
    } else if (key === "arrowleft" || key === "arrowright") {
      event.preventDefault(); seek(currentMs() + (key === "arrowleft" ? -5000 : 5000), false);
    }
    return true;
  }
  function bindEntry(target, targetJob, file, final = false) {
    if (!target) return;
    target.querySelectorAll("[data-review-marker-entry]").forEach(node => node.remove());
    if (!reviewVideos.has(file)) return;
    const entry = button(label(final ? "enter" : "title"), () => open(targetJob, file, entry));
    entry.dataset.reviewMarkerEntry = "1";
    target.append(entry);
  }
  return {open, bindEntry, active: () => Boolean(dialog), dirty, handleKeydown, dispose};
}
