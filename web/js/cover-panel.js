import { API } from "./api.js";
import { confirmAction } from "./confirm-dialog.js";
import { renderAiDisclosure } from "./ai-disclosure.js";
import { t } from "./i18n.js";
import { providerErrorMessageKey } from "./provider-errors.js";
import { setButtonLoading, showToast } from "./toast.js";
import { basename, escapeHtml } from "./utils.js";

// The titles typed on this page, by job. They outlast every redraw, but not a reload of the page.
const typedTitles = new Map();

// Once speech was cut out, earlier titles and texts may tell what was said there. The field is then empty until a title is
// typed, and the server chooses a safe one for an empty field.
export function renderCovers(jobName, files, cover, manifest, cuts, transcript, health, speechRemoved = false) {
  const state = cover || { status: "idle", candidates: {}, selected: {} };
  const title = typedTitles.get(jobName) || (speechRemoved ? "" : state.title || defaultCoverTitle(manifest, cuts, transcript));
  const status = state.status || "idle";
  const coverSettings = health?.settings?.covers || {};
  const localProvider = String(coverSettings.provider || "").trim().toLowerCase() === "local";
  const checks = health?.checks || [];
  const keyStatus = coverKeyStatus(health?.settings || {}, checks);
  const missingKey = keyStatus.missing;
  const frameOnly = checks.some((check) => check.name === "cover_frame_fallback" && check.exists === true);
  // Frame covers ignore the style and always make two variants per aspect, so the AI-only Style and Candidates controls are hidden.
  const frameResult = state.generator === "fallback_frame_composite";
  const generateLabel = t(frameOnly ? "cover.generate_frame" : "cover.generate");
  const message = [
    missingKey ? `<div class="notice"><span>${frameOnly ? t("cover.frame_settings") : `${t(keyStatus.messageKey)}${keyStatus.conflict ? "" : ` ${t("cover.key_missing_options")}`}`}</span><a class="button compact-button" href="#/settings">${t("health.fix_in_settings")}</a></div>` : "",
    state.error ? renderCoverProviderError(state) : status === "generating" ? `<div class="notice">${t("cover.generating")}</div>` : ""
  ].join("");
  const candidateHtml = ["9:16", "16:9"].map((aspect) => renderCoverAspect(jobName, files, state, aspect)).join("");
  return `
    <h2>${t(frameOnly || frameResult ? "cover.frame_title" : "cover.title")}</h2>
    <div class="cover-form">
      <div class="field">
        <label for="cover-title">${t("cover.video_title")}</label>
        <input id="cover-title" type="text" value="${escapeHtml(title)}" placeholder="${t(speechRemoved ? "cover.title_placeholder_speech_cut" : "cover.title_placeholder")}" />
      </div>
      <div class="cover-controls">
        ${frameOnly ? "" : `<div class="field compact">
          <label for="cover-style">${t("cover.style")}</label>
          <select id="cover-style">
            ${["short_video", "clean", "cinematic", "gaming"].map((value) => `<option value="${value}" ${state.style === value ? "selected" : ""}>${t(`cover.style_${value}`)}</option>`).join("")}
          </select>
        </div>
        <div class="field compact">
          <label for="cover-count">${t("cover.count")}</label>
          <select id="cover-count">
            <option value="3" ${(state.count || 3) !== 5 ? "selected" : ""}>3</option>
            <option value="5" ${(state.count || 3) === 5 ? "selected" : ""}>5</option>
          </select>
        </div>`}
        <label class="check"><input id="cover-aspect-vertical" type="checkbox" value="9:16" ${(state.aspects || ["9:16", "16:9"]).includes("9:16") ? "checked" : ""} /> ${t("cover.vertical")}</label>
        <label class="check"><input id="cover-aspect-landscape" type="checkbox" value="16:9" ${(state.aspects || ["9:16", "16:9"]).includes("16:9") ? "checked" : ""} /> ${t("cover.landscape")}</label>
        <button class="button primary" id="generate-covers" type="button" ${frameOnly ? 'data-frame-only="true"' : ""} ${status === "generating" || (missingKey && !frameOnly) ? "disabled" : ""}>${status === "generating" ? t("common.loading") : generateLabel}</button>
      </div>
      <p class="muted">${t(frameOnly ? "cover.frame_note" : localProvider ? "cover.usage_note_local" : "cover.usage_note")}</p>
      ${frameOnly ? "" : localProvider ? `<div class="notice ai-disclosure">${t("ai.local_image")}</div>` : renderAiDisclosure("image")}
      <div id="cover-message">${message}</div>
    </div>
    <div class="cover-grid">${candidateHtml || `<div class="empty">${t("cover.no_candidates")}</div>`}</div>
  `;
}

export function coverKeyStatus(settings = {}, checks = []) {
  const covers = settings.covers || {};
  const optional = settings.optional_modules || {};
  const provider = String(covers.provider || "openai").toLowerCase();
  const coverKey = covers.cover_api_key_configured === true;
  const openaiKey = covers.openai_api_key_configured === true || optional.openai_api_key_configured === true;
  const googleKey = covers.google_api_key_configured === true || optional.google_api_key_configured === true;
  if (provider === "local") {
    return {
      missing: false,
      messageKey: ""
    };
  }
  // /health flags COVER_PROVIDER=openrouter on the OpenAI host; the cover route refuses it whatever key is set.
  if ((Array.isArray(checks) ? checks : []).some((check) => check?.name === "cover_endpoint" && check.status === "conflict")) {
    return {
      missing: true,
      conflict: true,
      messageKey: "cover.route_conflict"
    };
  }
  if (provider === "google") {
    return {
      missing: !(googleKey || coverKey),
      messageKey: "cover.key_missing_google"
    };
  }
  // /health reports the backend's routing; OpenRouter (by provider or by COVER_BASE_URL) never uses OPENAI_API_KEY.
  if (provider === "openrouter" || covers.openrouter_route === true) {
    return {
      missing: !coverKey,
      messageKey: "cover.key_missing_openrouter"
    };
  }
  return {
    missing: !(openaiKey || coverKey),
    messageKey: "cover.key_missing_openai"
  };
}

export function renderCoverProviderError(state = {}) {
  const raw = String(state.error || "").trim();
  if (!raw) return "";
  const messageKey = providerErrorMessageKey(raw, state.error_code);
  if (!messageKey) return `<div class="error">${escapeHtml(raw)}</div>`;
  return `
    <div class="error">${t(messageKey)}</div>
    <details class="enhancement-result-details">
      <summary>${t("common.technical_details")}</summary>
      <div class="technical-error">${escapeHtml(raw)}</div>
    </details>
  `;
}

export function bindCoverActions(root, jobName, reload) {
  const handler = async (event) => {
    if (event.target.id === "generate-covers") {
      const frameOnly = event.target.dataset.frameOnly === "true";
      const generateLabel = t(frameOnly ? "cover.generate_frame" : "cover.generate");
      const confirmed = await confirmAction(t(frameOnly ? "cover.confirm_frame" : "cover.confirm_generate"), {
        title: generateLabel,
        confirmLabel: generateLabel,
        cancelLabel: t("common.cancel"),
        tone: "primary",
      });
      if (!confirmed) return;
      const button = event.target;
      setButtonLoading(button, true, t("common.loading"));
      try {
        const options = collectCoverOptions();
        // Speech can have been cut out in another window since this page was drawn.
        if (options.title && !typedTitles.has(jobName) && await speechWasRemoved(jobName)) options.title = "";
        if (frameOnly) options.frame_only = true;
        await API.generateCovers(jobName, options);
        setCoverMessage(t("cover.started"));
        showToast(t("cover.started"), "success");
        await reload();
      } catch (error) {
        setCoverMessage(`${t("cover.failed")}${escapeHtml(error.message)}`, true);
        showToast(`${t("cover.failed")}${error.message}`, "error");
      } finally {
        setButtonLoading(button, false);
      }
      return;
    }
    const selectButton = event.target.closest("[data-select-cover]");
    if (!selectButton) return;
    setButtonLoading(selectButton, true);
    try {
      await API.selectCover(jobName, {
        aspect: selectButton.dataset.aspect,
        candidate: selectButton.dataset.file
      });
      setCoverMessage(t("cover.select_ok"));
      showToast(t("cover.select_ok"), "success");
      await reload();
    } catch (error) {
      setCoverMessage(`${t("cover.select_failed")}${escapeHtml(error.message)}`, true);
      showToast(`${t("cover.select_failed")}${error.message}`, "error");
    } finally {
      setButtonLoading(selectButton, false);
    }
  };
  const rememberTitle = ({ target }) => {
    if (target.id !== "cover-title") return;
    if (target.value.trim()) typedTitles.set(jobName, target.value);
    else typedTitles.delete(jobName);
  };
  root.addEventListener("click", handler);
  root.addEventListener("input", rememberTitle);
  return () => {
    root.removeEventListener("click", handler);
    root.removeEventListener("input", rememberTitle);
  };
}

// Without an answer an empty title is the safe one.
function speechWasRemoved(jobName) {
  return API.getCutsSnapshot(jobName).then((answer) => answer.speech_removed, () => true);
}

function renderCoverAspect(jobName, files, cover, aspect) {
  const candidates = cover?.candidates?.[aspect] || [];
  if (!candidates.length) return "";
  const selected = cover?.selected?.[aspect] || "";
  return `
    <div class="cover-aspect ${aspect === "16:9" ? "landscape" : "vertical"}">
      <div class="cover-aspect-head">
        <h3>${aspect === "9:16" ? t("cover.vertical") : t("cover.landscape")}</h3>
        ${selected ? `<span class="badge done">${t("cover.selected")}: ${escapeHtml(selected)}</span>` : ""}
      </div>
      <div class="cover-candidates">
        ${candidates.map((candidate) => renderCoverCandidate(jobName, files, candidate, aspect, selected)).join("")}
      </div>
    </div>
  `;
}

function renderCoverCandidate(jobName, files, candidate, aspect, selected) {
  const file = candidate.file || "";
  if (!file || !files.has(file)) return "";
  const info = files.get(file);
  const cacheKey = `${info.size_bytes || 0}-${info.modified_at || 0}`;
  const url = API.jobFileUrl(jobName, file, false, cacheKey);
  const downloadUrl = API.jobFileUrl(jobName, file, true, cacheKey);
  const isSelected = selected === file;
  return `
    <article class="cover-card ${isSelected ? "selected" : ""}" data-motion-item data-motion-key="cover:${escapeHtml(file)}">
      <img src="${url}" alt="${escapeHtml(file)}" loading="lazy" />
      <div class="cover-card-actions">
        <button class="button compact-button ${isSelected ? "primary" : ""}" type="button" data-select-cover data-aspect="${aspect}" data-file="${escapeHtml(file)}">${isSelected ? t("cover.selected") : t("cover.select")}</button>
        <a class="button compact-button download-link file-image" download href="${downloadUrl}">${t("common.download")}</a>
      </div>
    </article>
  `;
}

function collectCoverOptions() {
  const aspects = Array.from(document.querySelectorAll("#cover-aspect-vertical, #cover-aspect-landscape"))
    .filter((input) => input.checked)
    .map((input) => input.value);
  return {
    title: document.getElementById("cover-title")?.value?.trim() || "",
    style: document.getElementById("cover-style")?.value || "short_video",
    count: Number(document.getElementById("cover-count")?.value || 3),
    aspects: aspects.length ? aspects : ["9:16", "16:9"]
  };
}

function setCoverMessage(message, isError = false) {
  const box = document.getElementById("cover-message");
  if (!box) return;
  box.innerHTML = `<div class="${isError ? "error" : "notice"}">${message}</div>`;
}

function defaultCoverTitle(manifest, cuts, transcript) {
  const source = manifest?.source_name || "";
  const clipText = (cuts?.clips || []).find((clip) => clip?.transcript_text)?.transcript_text || "";
  const transcriptText = (transcript?.segments || []).find((segment) => segment?.text)?.text || "";
  return basename(source || clipText || transcriptText || "video-cover").replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ").slice(0, 48);
}
