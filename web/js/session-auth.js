// The admin token is a per-server capability, never a cookie or query parameter.
// Browser launch passes it in a fragment, which is removed before normal app startup.
const SESSION_KEY = "videoAutomationSessionToken";
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{43,128}$/;
let bearer = "";
let eventToken = "";
let mediaExpiresAt = 0;
let refreshTimer = null;
let refreshPromise = null;
let recoveryPrompt = null;
let promptOpen = false;
let generation = 0;
let serverClock = null;
let visibleRefreshPromise = null;

function monotonicMs() {
  return globalThis.performance?.now?.() ?? Date.now();
}
function serverMilliseconds() {
  return serverClock ? serverClock.time + Math.max(0, monotonicMs() - serverClock.tick) : Date.now();
}
function responseClock(payload) {
  const time = Number(payload?.server_time) * 1000;
  return Number.isFinite(time) && time > 0 ? {time, tick: monotonicMs()} : null;
}
function adoptServerClock(sample) {
  // Concurrent file responses can arrive out of order. Never revive an
  // expired lease by moving the authenticated clock estimate backwards.
  if (sample && (!serverClock || sample.time >= serverMilliseconds())) serverClock = sample;
}
const fileTokens = new Map();
const fileRequests = new Map();
const mediaRetries = new WeakMap();
const recoveryPending = new WeakMap();
const FILE_MAP_LIMIT = 6000;
const tokenListeners = new Set();
const REFRESH_LEAD_MS = 10 * 60 * 1000;

export function validSessionToken(value) {
  return typeof value === "string" && TOKEN_PATTERN.test(value);
}

function readSavedToken() {
  try {
    const value = globalThis.sessionStorage.getItem(SESSION_KEY);
    return validSessionToken(value) ? value : "";
  } catch {
    return "";
  }
}

function saveToken(value) {
  try {
    if (value) globalThis.sessionStorage.setItem(SESSION_KEY, value);
    else globalThis.sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // A WebView may not allow storage. A verified session still works in memory.
  }
}

export function forgetSession() {
  const changed = Boolean(eventToken);
  bearer = "";
  eventToken = "";
  generation++;
  fileTokens.clear();
  fileRequests.clear();
  serverClock = null;
  visibleRefreshPromise = null;
  mediaExpiresAt = 0;
  clearTimeout(refreshTimer);
  refreshTimer = null;
  saveToken("");
  if (changed) notifyTokenChange();
}

export function parseLaunchFragment(hash) {
  if (typeof hash !== "string" || !/^#(?:auth|launch)=/.test(hash)) return null;
  const fields = new URLSearchParams(hash.slice(1));
  const isLaunch = hash.startsWith("#launch=");
  const tokens = fields.getAll(isLaunch ? "launch" : "auth");
  const next = fields.getAll("next");
  // Only the SPA root and its hash are valid navigation targets. Do not interpret
  // a user-supplied next as an absolute URL, host, filesystem path, or second fragment.
  const cleanRoute = next.length === 1 && /^\/#\/(?!\/)[^\u0000-\u001f\u007f#]*$/.test(next[0])
    ? next[0] : "/#/";
  const token = tokens.length === 1 && validSessionToken(tokens[0]) ? tokens[0] : "";
  return isLaunch ? { token, cleanRoute, oneTime: true } : { token, cleanRoute };
}

function removeLaunchFragment() {
  const launch = parseLaunchFragment(globalThis.location?.hash);
  if (!launch) return { token: readSavedToken() };
  // A new desktop launch supersedes a stale session from a previous server.
  forgetSession();
  try {
    globalThis.history.replaceState(null, "", launch.cleanRoute);
  } catch {
    // replaceState is normally available in pywebview and browsers. If not, store
    // the candidate for one clean reload; it is still verified before any API use.
    saveToken(secureBrowserOrigin() && !launch.oneTime ? launch.token : "");
    globalThis.location.replace(launch.cleanRoute);
    return { token: "" };
  }
  return launch;
}

export function secureBrowserOrigin() {
  try {
    const origin = new URL(globalThis.location.origin);
    return origin.protocol === "https:" || (origin.protocol === "http:" && (
      origin.hostname === "localhost" || origin.hostname === "[::1]" || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(origin.hostname)
    ));
  } catch { return false; }
}

export function sameOriginRequest(url) {
  try {
    const current = globalThis.location;
    if (!current || !current.origin || current.origin === "null") return false;
    const target = new URL(url, current.href);
    return target.origin === current.origin && !target.username && !target.password;
  } catch {
    return false;
  }
}

export function sessionAuthorization(url) {
  return bearer && secureBrowserOrigin() && sameOriginRequest(url) ? `Bearer ${bearer}` : "";
}

// A stale admin session requires authentication again, not a reload that
// could discard an unsaved transcript or clip edit. Leave existing views in
// place and block interaction with a modal reconnect form.
export function handleSessionUnauthorized(url, usedAuthorization) {
  if (promptOpen || !usedAuthorization || usedAuthorization !== sessionAuthorization(url)) return;
  forgetSession();
  if (recoveryPrompt) {
    promptOpen = true;
    void recoveryPrompt().finally(() => { promptOpen = false; });
  }
}
export async function sessionFetch(url, options = {}) {
  const authorization = sessionAuthorization(url);
  if (!authorization) {
    if (recoveryPrompt && sameOriginRequest(url)) {
      throw Object.assign(new Error("Local session authentication required"), { status: 401 });
    }
    // Every API call today is relative. If a future caller sends an absolute URL,
    // do not add or forward a caller-supplied session Authorization across origins.
    if ((bearer || recoveryPrompt) && !sameOriginRequest(url)) {
      const headers = new Headers(options.headers);
      headers.delete("Authorization");
      return fetch(url, { ...options, headers, credentials: "omit", redirect: "error", referrerPolicy: "no-referrer" });
    }
    return fetch(url, options);
  }
  const headers = new Headers(options.headers);
  headers.set("Authorization", authorization);
  const response = await fetch(url, {
    ...options, headers, credentials: "omit", redirect: "error", referrerPolicy: "no-referrer",
  });
  if (response.status === 401) handleSessionUnauthorized(url, authorization);
  return response;
}

// Comparing logical media identity must not include rotating read credentials.
export function sameMediaResource(previous, next) {
  if (previous === next) return true;
  if (!previous || !next) return false;
  try {
    const base = globalThis.location?.href || "http://localhost/";
    const a = new URL(previous, base);
    const b = new URL(next, base);
    a.searchParams.delete("media_token");
    b.searchParams.delete("media_token");
    return a.href === b.href;
  } catch { return false; }
}

function waitForMediaMetadata(element, source, signal, replace = false) {
  if (typeof element.addEventListener !== "function") {
    if (replace) element.setAttribute("src", source);
    return true;
  }
  if (!replace && element.readyState >= 1) return true;
  return new Promise(resolve => {
    let settled = false;
    const finish = ok => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      element.removeEventListener("loadedmetadata", loaded);
      element.removeEventListener("error", failed);
      signal?.removeEventListener("abort", cancelled);
      resolve(ok);
    };
    const loaded = () => finish(!signal?.aborted && element.isConnected && element.getAttribute("src") === source);
    const failed = () => finish(false);
    const cancelled = () => finish(false);
    const timeout = setTimeout(failed, 8000);
    element.addEventListener("loadedmetadata", loaded);
    element.addEventListener("error", failed);
    signal?.addEventListener("abort", cancelled, { once: true });
    if (signal?.aborted) { cancelled(); return; }
    if (replace) element.setAttribute("src", source);
    if (element.tagName === "AUDIO") element.preload = "metadata";
    if (replace || element.networkState !== 2) element.load?.();
  });
}

export function prepareMediaElement(element, { signal } = {}) {
  const previous = element.getAttribute("src");
  const target = readFileUrl(previous);
  if (!target || !bearer) return true;
  if (signal?.aborted) return false;
  const expiry = Number((target.url.searchParams.get("media_token") || "").split("_")[0]) * 1000;
  if (expiry > serverMilliseconds() + 1000) {
    // A second audition can supersede a previous one while its new source is
    // still loading. Do not use stale duration metadata in that case.
    return element.tagName === "AUDIO" ? waitForMediaMetadata(element, previous, signal) : true;
  }
  return requestFileToken(target.job, target.file).then(fresh => {
    if (!fresh || signal?.aborted || !element.isConnected || element.getAttribute("src") !== previous) return false;
    const renewed = renewedMediaUrl(previous);
    return renewed ? waitForMediaMetadata(element, renewed, signal, true) : false;
  });
}

export function isMediaRecovering(element) {
  return recoveryPending.has(element);
}
export function cancelMediaRecovery(element) {
  recoveryPending.delete(element);
}

function fileKey(job, file) {
  return JSON.stringify([job, file]);
}

function rememberFileToken(job, file, token, expiresAt) {
  const expires = Number(expiresAt) * 1000;
  if (typeof job !== "string" || !job || typeof file !== "string" || !file || !validSessionToken(token)
      || token === bearer || token === eventToken || !Number.isFinite(expires) || expires <= serverMilliseconds()) return false;
  const key = fileKey(job, file);
  const current = fileTokens.get(key);
  if (current && current.expires > expires) return false;
  fileTokens.delete(key);
  fileTokens.set(key, { token, expires });
  while (fileTokens.size > FILE_MAP_LIMIT) fileTokens.delete(fileTokens.keys().next().value);
  return true;
}

function fileToken(job, file) {
  const key = fileKey(job, file);
  const value = fileTokens.get(key);
  if (value && value.expires <= serverMilliseconds()) {
    fileTokens.delete(key);
    return null;
  }
  return value || null;
}

// Only authenticated job-shaped API responses contain per-file credentials.
// SSE messages and arbitrary job file JSON are deliberately not registered.
export function registerJobFileTokens(payload) {
  if (!bearer) return;
  const jobs = Array.isArray(payload) ? payload : [payload, payload?.job, ...(Array.isArray(payload?.jobs) ? payload.jobs : [])];
  let changed = false;
  for (const job of jobs) {
    if (typeof job?.job_dir !== "string" || !Array.isArray(job.files)) continue;
    const name = job.job_dir.split(/[\\/]/).pop();
    for (const file of job.files) {
      if (rememberFileToken(name, file?.name, file?.access_token, file?.access_expires_at)) changed = true;
      if (file && typeof file === "object") {
        // Capability fields are transport metadata, not job UI data. Keep them
        // out of serialized reports, debug displays and callback payloads.
        delete file.access_token;
        delete file.access_expires_at;
      }
    }
  }
  // Unrelated publish attempt rows do not have job files. The authenticated
  // list may instead include these exact package capabilities for native links.
  if (Array.isArray(payload?.file_access)) {
    for (const grant of payload.file_access) {
      if (grant?.file === "publish_package.json" && rememberFileToken(grant.job, grant.file, grant.access_token, grant.access_expires_at)) changed = true;
    }
    delete payload.file_access;
  }
  if (changed) updateMediaLinks();
}

export function addFileToken(params, job, file) {
  const value = fileToken(job, file);
  if (value) params.set("media_token", value.token);
  return params;
}

function readFileUrl(raw) {
  if (!raw || !sameOriginRequest(raw)) return null;
  const url = new URL(raw, globalThis.location.href);
  const match = /^\/jobs\/([^/]+)\/files\/(.+)$/.exec(url.pathname);
  if (!match) return null;
  try {
    return { url, job: decodeURIComponent(match[1]), file: decodeURIComponent(match[2]) };
  } catch { return null; }
}

export function requestFileToken(job, file, { force = false } = {}) {
  const current = fileToken(job, file);
  if (!force && current && current.expires - serverMilliseconds() > REFRESH_LEAD_MS) return Promise.resolve(current);
  if (!bearer) return Promise.resolve(null);
  const key = fileKey(job, file);
  if (fileRequests.has(key)) return fileRequests.get(key);
  const started = generation;
  const query = new URLSearchParams({ job, file });
  const pending = (async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await sessionFetch(`/auth/file?${query}`, { cache: "no-store", signal: controller.signal });
      if (!response.ok || started !== generation) return null;
      const payload = await response.json();
      if (started !== generation) return null;
      const sampled = responseClock(payload);
      adoptServerClock(sampled);
      if (!rememberFileToken(job, file, payload?.media_token, payload?.media_expires_at)) return fileToken(job, file);
      return fileToken(job, file);
    } catch { return null; }
    finally { clearTimeout(timeout); }
  })().finally(() => { if (fileRequests.get(key) === pending) fileRequests.delete(key); });
  fileRequests.set(key, pending);
  return pending;
}

export function onSessionTokensChanged(listener) {
  tokenListeners.add(listener);
  return () => tokenListeners.delete(listener);
}

function notifyTokenChange() {
  // Callers only learn whether a token is available. No secret enters an event,
  // error message or logging path.
  for (const listener of [...tokenListeners]) {
    try { listener(Boolean(eventToken)); } catch { /* a view must not stop rotation */ }
  }
}

function scheduleRefresh(delay = Math.max(1000, mediaExpiresAt - serverMilliseconds() - REFRESH_LEAD_MS)) {
  clearTimeout(refreshTimer);
  if (!bearer || !recoveryPrompt) return;
  refreshTimer = setTimeout(() => { void refreshMediaTokens(); }, delay);
  refreshTimer?.unref?.();
}

async function exchangeSession(candidate) {
  if (!secureBrowserOrigin()) return {};
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch("/auth/session", {
      headers: { Authorization: `Bearer ${candidate}` },
      signal: controller.signal, credentials: "omit", redirect: "error", cache: "no-store", referrerPolicy: "no-referrer",
    });
    if (!response.ok) return { unauthorized: response.status === 401 };
    const payload = await response.json();
    const expires = Number(payload?.media_expires_at) * 1000;
    const sampled = responseClock(payload);
    if (!validSessionToken(payload?.event_token) || payload.event_token === candidate
        || !Number.isFinite(expires) || expires <= (sampled?.time ?? serverMilliseconds())) return {};
    return { events: payload.event_token, expires, sampled };
  } catch {
    // Never show network error text, headers or response data that may contain credentials.
    return {};
  } finally {
    clearTimeout(timeout);
  }
}

function acceptTokens(candidate, result) {
  const changed = eventToken !== result.events;
  bearer = candidate;
  adoptServerClock(result.sampled);
  eventToken = result.events;
  mediaExpiresAt = result.expires;
  saveToken(candidate);
  if (changed) notifyTokenChange();
  updateMediaLinks();
  void refreshVisibleFiles();
  scheduleRefresh();
}

export async function verifySession(candidate) {
  if (!validSessionToken(candidate)) return false;
  const started = generation;
  const result = await exchangeSession(candidate);
  if (!result.events || started !== generation) return false;
  acceptTokens(candidate, result);
  return true;
}

export function refreshMediaTokens(force = false) {
  if (!bearer) return Promise.resolve(false);
  if (!force && mediaExpiresAt - serverMilliseconds() > REFRESH_LEAD_MS) return Promise.resolve(true);
  if (refreshPromise) return refreshPromise;
  const candidate = bearer;
  refreshPromise = (async () => {
    const result = await exchangeSession(candidate);
    if (bearer !== candidate) return false;
    if (result.unauthorized) handleSessionUnauthorized("/auth/session", `Bearer ${candidate}`);
    else if (result.events) {
      acceptTokens(candidate, result);
      return true;
    } else scheduleRefresh(30000);
    return false;
  })().finally(() => { refreshPromise = null; });
  return refreshPromise;
}

export function renewedMediaUrl(raw) {
  const target = readFileUrl(raw);
  if (!target) return null;
  const { job, file, url } = target;
  const value = fileToken(job, file);
  if (!value || url.searchParams.get("media_token") === value.token) return null;
  url.searchParams.set("media_token", value.token);
  return url.pathname + url.search + url.hash;
}

function updateMediaLinks() {
  // No eager replacement of playing media: update links and failed images only.
  for (const link of globalThis.document?.querySelectorAll?.('a[href*="/jobs/"][href*="/files/"]') || []) {
    const next = renewedMediaUrl(link.getAttribute("href"));
    if (next) link.setAttribute("href", next);
  }
}

export function refreshVisibleFiles() {
  if (!bearer) return Promise.resolve();
  if (visibleRefreshPromise) return visibleRefreshPromise;
  const started = generation;
  const pending = (async () => {
    const targets = new Map();
    for (const element of globalThis.document?.querySelectorAll?.('a[href*="/jobs/"][href*="/files/"],img[src*="/jobs/"],video[src*="/jobs/"],audio[src*="/jobs/"]') || []) {
      const href = element.tagName === "A" ? "href" : "src";
      const target = readFileUrl(element.getAttribute(href));
      if (!target) continue;
      const current = fileToken(target.job, target.file);
      if (!current || current.expires - serverMilliseconds() <= REFRESH_LEAD_MS) targets.set(fileKey(target.job, target.file), target);
      if (targets.size >= FILE_MAP_LIMIT) break;
    }
    const items = [...targets.values()];
    for (let index = 0; index < items.length && bearer && started === generation; index += 6) {
      await Promise.all(items.slice(index, index + 6).map(({job, file}) => requestFileToken(job, file)));
    }
    if (started === generation) updateMediaLinks();
  })().finally(() => { if (visibleRefreshPromise === pending) visibleRefreshPromise = null; });
  visibleRefreshPromise = pending;
  return pending;
}

// Prepare exact-file links when they enter the DOM and when the owner focuses
// or hovers one. Native context-menu/middle-button actions don't dispatch click.
async function prefetchMediaLink(event) {
  const link = event.target?.closest?.("a[href]");
  const previous = link?.getAttribute("href");
  const path = readFileUrl(previous);
  if (!path || !bearer) return;
  const token = await requestFileToken(path.job, path.file);
  if (!token || !link.isConnected || link.getAttribute("href") !== previous) return;
  const renewed = renewedMediaUrl(previous);
  if (renewed) link.setAttribute("href", renewed);
}

async function guardMediaLink(event) {
  const link = event.target?.closest?.("a[href]");
  const current = link?.getAttribute("href");
  const target = readFileUrl(current);
  if (!target) return;
  const value = fileToken(target.job, target.file);
  if (value && value.expires - serverMilliseconds() > 1000) {
    const next = renewedMediaUrl(current);
    if (next) link.setAttribute("href", next);
    return;
  }
  // A tokenless link can be rendered by an SSE update. Resolve only this exact
  // file before following it; don't put an admin token in the address.
  event.preventDefault();
  event.stopImmediatePropagation();
  const received = await requestFileToken(target.job, target.file, { force: true });
  if (!received || received.expires - serverMilliseconds() <= 1000 || !link.isConnected) return;
  const later = link.getAttribute("href");
  const resolved = readFileUrl(later);
  if (!resolved || resolved.job !== target.job || resolved.file !== target.file) return;
  const next = renewedMediaUrl(later);
  if (next) link.setAttribute("href", next);
  else if (resolved.url.searchParams.get("media_token") !== received.token) return;
  link.click();
}

async function retryExpiredMedia(event) {
  const target = event.target;
  if (!["IMG", "VIDEO", "AUDIO"].includes(target?.tagName)) return;
  const previous = target.getAttribute("src");
  const path = readFileUrl(previous);
  if (!path || mediaRetries.get(target) === previous || !bearer) return;
  const expiry = Number((path.url.searchParams.get("media_token") || "").split("_")[0]) * 1000;
  // Only an actually expired/missing capability warrants swallowing a media error.
  if (expiry > serverMilliseconds() + 1000) return;
  event.stopImmediatePropagation();
  const time = target.currentTime;
  const playing = !target.paused && !target.ended;
  mediaRetries.set(target, previous);
  const recovery = {};
  recoveryPending.set(target, recovery);
  const current = fileToken(path.job, path.file);
  if (!current || path.url.searchParams.get("media_token") === current.token) {
    await requestFileToken(path.job, path.file, { force: true });
  }
  if (recoveryPending.get(target) !== recovery) return;
  if (target.getAttribute("src") !== previous || !target.isConnected) { recoveryPending.delete(target); return; }
  const next = renewedMediaUrl(previous);
  if (!next) {
    recoveryPending.delete(target);
    target.dispatchEvent(new Event("error")); // terminal failure delivered once
    return;
  }
  mediaRetries.set(target, next);
  if (target.tagName !== "IMG") {
    target.addEventListener("loadedmetadata", () => {
      if (recoveryPending.get(target) !== recovery) return;
      recoveryPending.delete(target);
      if (target.getAttribute("src") !== next) return;
      mediaRetries.delete(target);
      if (Number.isFinite(time)) target.currentTime = Math.min(time, target.duration || time);
      if (playing) void target.play().catch(() => {});
    }, { once: true });
  } else target.addEventListener("load", () => { recoveryPending.delete(target); mediaRetries.delete(target); }, { once: true });
  target.addEventListener("error", () => { if (recoveryPending.get(target) === recovery) recoveryPending.delete(target); }, { once: true });
  target.setAttribute("src", next);
}

// Native HTML media and EventSource cannot set Authorization. SSE gets a
// different read-only capability than downloads. A new token reconnects each
// active stream while retaining its listeners and requested last event ID.
export function openSessionEvents() {
  if (!eventToken && !recoveryPrompt) return new EventSource("/events"); // pure UI unit tests
  let source = null;
  let lastId = 0;
  const listeners = new Map();
  function track(event) {
    const id = Number(event.lastEventId);
    if (Number.isSafeInteger(id) && id > lastId) lastId = id;
  }
  function reconnect(available) {
    source?.close();
    source = null;
    if (!available) return;
    const query = new URLSearchParams({ media_token: eventToken });
    if (lastId) query.set("last_id", String(lastId));
    source = new EventSource(`/events?${query}`);
    // A reconnect hello carries the new snapshot ID before replaying missed
    // events. Do not jump over the replay if the stream drops a second time.
    source.addEventListener("hello", event => { if (!lastId) track(event); });
    for (const [type, callbacks] of listeners) for (const wrapper of callbacks.values()) {
      source.addEventListener(type, wrapper);
    }
  }
  const unsubscribe = onSessionTokensChanged(reconnect);
  reconnect(Boolean(eventToken));
  return {
    addEventListener(type, callback) {
      const callbacks = listeners.get(type) || new Map();
      if (callbacks.has(callback)) return;
      const wrapper = (event) => { if (type !== "hello" || !lastId) track(event); callback(event); };
      callbacks.set(callback, wrapper);
      listeners.set(type, callbacks);
      source?.addEventListener(type, wrapper);
    },
    removeEventListener(type, callback) {
      const callbacks = listeners.get(type);
      const wrapper = callbacks?.get(callback);
      if (!wrapper) return;
      source?.removeEventListener(type, wrapper);
      callbacks.delete(callback);
      if (!callbacks.size) listeners.delete(type);
    },
    close() {
      unsubscribe();
      source?.close();
      source = null;
      listeners.clear();
    },
  };
}

function promptForSession(language, failed, { overlay = false, insecure = false } = {}) {
  const zh = language === "zh";
  const app = document.getElementById("app");
  if (insecure) {
    const notice = document.createElement("p");
    notice.className = "error";
    notice.setAttribute("role", "alert");
    notice.textContent = zh
      ? "非本地 HTTP 连接不安全。请使用配置了 HTTPS 的反向代理，或在本机打开桌面应用。"
      : "Remote HTTP is not secure. Open this service through an HTTPS reverse proxy, or use the desktop app locally.";
    app.replaceChildren(notice);
    return new Promise(() => {}); // no credential entry or app requests on insecure remote HTTP
  }
  let mount = app;
  if (overlay) {
    mount = document.createElement("dialog");
    mount.addEventListener("cancel", event => event.preventDefault());
    document.body.append(mount);
  } else app.replaceChildren();
  const form = document.createElement("form");
  form.className = "empty";
  // Do not include a named form control: even if script stops before submission,
  // a password must never become a request URL or form-encoded POST body.
  form.method = "post";
  const title = document.createElement("h2");
  title.textContent = zh ? "连接本地 Video Automation" : "Connect to local Video Automation";
  const explanation = document.createElement("p");
  explanation.textContent = zh
    ? "请重新从桌面应用或启动终端提供的链接打开此页面，或输入当前服务的会话令牌。"
    : "Open the session link from the desktop app or startup terminal again, or enter the current service's session token.";
  const label = document.createElement("label");
  label.textContent = zh ? "会话令牌" : "Session token";
  label.htmlFor = "session-token-entry";
  const input = document.createElement("input");
  input.id = label.htmlFor;
  input.type = "password";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.maxLength = 128;
  input.required = true;
  const button = document.createElement("button");
  button.type = "submit";
  button.className = "button primary";
  button.textContent = zh ? "连接" : "Connect";
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  const invalid = zh ? "连接失败：令牌不正确、已过期或服务不可用。" : "Connection failed: token invalid, expired, or service unavailable.";
  status.textContent = failed ? invalid : "";
  form.append(title, explanation, label, input, button, status);
  mount.append(form);
  if (overlay) {
    if (typeof mount.showModal === "function") mount.showModal();
    else {
      // Older system WebViews may lack showModal; retain the app DOM and
      // provide the same reconnect panel without navigating away.
      mount.setAttribute("open", "");
      mount.setAttribute("aria-modal", "true");
      mount.style.cssText = "position:fixed;inset:0;z-index:2147483647;display:grid;place-content:center;background:var(--surface);margin:0;width:100%;height:100%";
    }
  }
  input.focus();
  return new Promise((resolve) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (button.disabled) return;
      const candidate = input.value.trim();
      input.value = "";
      button.disabled = true;
      status.textContent = zh ? "正在连接…" : "Connecting…";
      if (await verifySession(candidate)) {
        if (overlay) mount.remove();
        else form.remove();
        resolve();
      } else {
        forgetSession();
        status.textContent = invalid;
        button.disabled = false;
        input.focus();
      }
    });
  });
}

// Await this before installing routes, jobs polling, event streams or media.
export async function initializeSession(language = "en", prompt = promptForSession) {
  const launch = removeLaunchFragment();
  let candidate = launch.token;
  if (!secureBrowserOrigin()) {
    forgetSession();
    await prompt(language, false, { insecure: true });
    return;
  }
  if (launch.oneTime && candidate) {
    try {
      const response = await fetch("/auth/launch", { method: "POST", headers: { Authorization: `Launch ${candidate}` }, credentials: "omit", redirect: "error", cache: "no-store", referrerPolicy: "no-referrer" });
      candidate = response.ok ? (await response.json()).session_token : "";
    } catch { candidate = ""; }
  }
  if (!candidate || !await verifySession(candidate)) {
    forgetSession();
    await prompt(language, Boolean(candidate));
  }
  recoveryPrompt = () => prompt(language, true, { overlay: true });
  // A tab suspended during system sleep may miss its timer. Refresh before the
  // next user interaction, without resetting the route or any unsaved edits.
  globalThis.document?.addEventListener?.("visibilitychange", () => {
    if (document.visibilityState === "visible") { void refreshMediaTokens(); void refreshVisibleFiles(); }
  });
  globalThis.window?.addEventListener?.("focus", () => { void refreshMediaTokens(); void refreshVisibleFiles(); });
  globalThis.document?.addEventListener?.("error", retryExpiredMedia, true);
  globalThis.document?.addEventListener?.("click", guardMediaLink, true);
  globalThis.document?.addEventListener?.("pointerover", prefetchMediaLink, true);
  globalThis.document?.addEventListener?.("pointerdown", prefetchMediaLink, true);
  globalThis.document?.addEventListener?.("focusin", prefetchMediaLink, true);

  scheduleRefresh();
}
