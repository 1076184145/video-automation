import { API } from "./api.js";
import { approvalErrorMessage, approveJob, clipTimes, qualityCheckMessage } from "./approval.js";
import { confirmAction } from "./confirm-dialog.js";
import { errorHintHtml } from "./error-hints.js";
import { cpuRetryOverride, failedStage, flowRerunOptions } from "./flow.js";
import { t } from "./i18n.js";
import { setButtonLoading, showToast } from "./toast.js";
import { STAGES, escapeHtml, formatTime } from "./utils.js";
export function renderSourceWarning(corrupt) {
  const errorCount = Number(corrupt?.error_count || 0);
  if (!corrupt || corrupt.status === "skipped" || (corrupt.status === "ok" && errorCount < 1)) return "";
  const time = corrupt.first_error_at_seconds != null && Number.isFinite(Number(corrupt.first_error_at_seconds))
    ? formatTime(Number(corrupt.first_error_at_seconds))
    : t("job.corrupt_unknown_time");
  const errors = Array.isArray(corrupt.errors) ? corrupt.errors.slice(0, 3) : [];
  const errorHtml = errors.length
    ? `
      <details class="source-warning-details">
        <summary>${t("job.corrupt_technical_details")}</summary>
        <ul>${errors.map((line) => `<li>${escapeHtml(line)}</li>`).join("")}</ul>
      </details>`
    : "";
  const title = corrupt.status === "corrupt"
    ? t("job.corrupt_title")
    : errorCount > 0
      ? t("job.corrupt_timestamp_title")
      : t("job.corrupt_scan_issue");
  const countHtml = errorCount > 0
    ? `<p>${t("job.corrupt_warning_count").replace("{count}", escapeHtml(String(errorCount)))}</p>`
    : "";
  return `
    <section class="notice warning source-warning">
      <div>
        <strong>${title}</strong>
        ${countHtml}
        <p>${t("job.corrupt_message").replace("{time}", escapeHtml(time))}</p>
        ${errorHtml}
      </div>
    </section>
  `;
}

export function renderJobActions() {
  return `
    <section class="panel job-actions">
      <div class="field compact">
        <label for="rerun-stage">${t("job.rerun_stage")}</label>
        <select id="rerun-stage">
          ${STAGES.map((stage) => `<option value="${stage}">${t(`stage.${stage}`)}</option>`).join("")}
        </select>
      </div>
      <button class="button" id="rerun-stage-button" type="button">${t("job.rerun")}</button>
      <button class="button danger" id="delete-job" type="button">${t("job.delete_job")}</button>
      <p class="muted job-actions-note">${t("job.rerun_note")}</p>
      <div id="job-action-message"></div>
    </section>
  `;
}

export function bindJobActions(root, jobName, reload) {
  const handler = async (e) => {
    const adviceButton = e.target?.closest?.("[data-error-action]");
    if (adviceButton) {
      await runErrorAdviceAction(adviceButton, jobName, reload);
      return;
    }
    if (e.target.id === "cancel-job") {
      const button = e.target;
      const confirmed = await confirmAction(t("job.cancel_job_confirm"), {
        title: t("job.cancel_job"),
        confirmLabel: t("job.cancel_job"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed) return;
      setButtonLoading(button, true, t("common.loading"));
      try {
        await API.cancelJob(jobName);
        showToast(t("job.cancel_job_success"), "success");
        await reload();
      } catch (error) {
        setActionMessage(`${t("job.cancel_job_failed")} ${escapeHtml(error.message)}`, true);
        showToast(`${t("job.cancel_job_failed")} ${error.message}`, "error");
      } finally {
        setButtonLoading(button, false);
      }
    } else if (e.target.id === "rerun-stage-button") {
      const button = e.target;
      const stage = document.getElementById("rerun-stage")?.value;
      if (!stage) return;
      const confirmed = await confirmAction(`${t("job.rerun_confirm")} ${t(`stage.${stage}`)}`, {
        title: t("job.rerun_stage"),
        confirmLabel: t("job.rerun"),
        cancelLabel: t("common.cancel"),
        tone: "primary",
      });
      if (!confirmed) return;
      setButtonLoading(button, true, t("common.loading"));
      try {
        await API.rerunStage(jobName, stage);
        setActionMessage(t("job.rerun_started"));
        showToast(t("job.rerun_started"), "success");
        await reload();
      } catch (error) {
        setActionMessage(`${t("job.rerun_failed")}${escapeHtml(error.message)}`, true);
        showToast(`${t("job.rerun_failed")}${error.message}`, "error");
      } finally {
        setButtonLoading(button, false);
      }
    } else if (["delete-job", "delete-stale-job"].includes(e.target.id)) {
      const confirmed = await confirmAction(t("job.delete_job_confirm"), {
        title: t("job.delete_job"),
        confirmLabel: t("common.delete"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed) return;
      try {
        await API.deleteJob(jobName);
        location.hash = "#/";
      } catch (error) {
        setActionMessage(`${t("dashboard.delete_completed_failed")} ${escapeHtml(error.message)}`, true);
      }
    }
  };
  root.addEventListener("click", handler);
  return () => root.removeEventListener("click", handler);
}

/** Why the last command of a job (a package, segments, an export, a translated video) failed. It leaves the job as it
 * was, so nothing else on its page says so. A failed run says it with the job's own error. */
export function renderFailedTask(job) {
  const queue = job?.runtime?.queue;
  if (job?.error || queue?.status !== "failed" || !queue.command || !queue.error) return "";
  return `<div class="error failed-task" role="alert"><strong>${t("job.task_failed")}</strong>${errorHintHtml(queue.error)}</div>`;
}

export function renderJobError(job) {
  const advice = job.error_advice;
  if (!advice || typeof advice !== "object") return `<div class="error">${errorHintHtml(job.error)}</div>`;
  // The server writes its advice in Chinese; some of it is here in both languages.
  const own = (part) => {
    const key = `error_advice.${advice.code}.${part}`;
    const text = t(key);
    return text === key ? "" : text;
  };
  const steps = own("steps") ? own("steps").split("\n") : Array.isArray(advice.next_steps) ? advice.next_steps : [];
  const actions = Array.isArray(advice.actions) ? advice.actions : [];
  const raw = advice.raw_error || job.error || "";
  return `
    <div class="error error-advice-card">
      <div class="error-advice-head">
        <strong>${escapeHtml(own("title") || advice.title || t("error_hint.title"))}</strong>
        <span>${escapeHtml(advice.code || "error")}</span>
      </div>
      <p>${escapeHtml(own("summary") || advice.summary || t("error_hint.generic"))}</p>
      ${steps.length ? `
        <div class="error-advice-section">
          <b>${t("error_advice.next_steps")}</b>
          <ol>${steps.map((step) => `<li>${escapeHtml(step)}</li>`).join("")}</ol>
        </div>` : ""}
      ${actions.length ? `
        <div class="error-advice-actions">
          ${actions.map((action) => renderErrorAdviceAction(action, job, own(`action.${action.type}`) || own("action"))).join("")}
        </div>` : ""}
      ${raw ? `<details class="error-advice-raw"><summary>${t("error_advice.raw")}</summary><pre>${escapeHtml(raw)}</pre></details>` : ""}
    </div>`;
}

function renderErrorAdviceAction(action, job, ownLabel = "") {
  if (!action || typeof action !== "object") return "";
  const cpu = Boolean(cpuRetryOverride(action));
  // The CPU retry reruns the stage that failed, as "Rerun this stage" does (render_final only when the job does
  // not say), with the same per-flow options; only the encoder differs, and only for this job.
  const encoded = encodeURIComponent(JSON.stringify(cpu
    ? { ...action, stage: failedStage(job, action.stage || "render_final"), rerun_options: flowRerunOptions(job) }
    : action));
  // The CPU retry is a known per-job action: label it in the UI language instead of the server's text.
  const label = cpu ? t("stage.cpu_retry") : (ownLabel || action.label || t("common.retry"));
  return `<button class="button" type="button" data-error-action="${encoded}">${escapeHtml(label)}</button>`;
}

async function runErrorAdviceAction(button, jobName, reload) {
  let action = {};
  try {
    action = JSON.parse(decodeURIComponent(button.dataset.errorAction || "{}"));
  } catch {
    setActionMessage(t("error_advice.invalid_action"), true);
    return;
  }
  // A CPU-encoder retry is a per-job override on this rerun only. Older servers still send it as a global
  // settings patch; it is applied per job here too, so the global encoder never changes.
  const jobOverrides = cpuRetryOverride(action);
  if (jobOverrides) {
    setButtonLoading(button, true, t("common.loading"));
    try {
      const rerunOptions = action.rerun_options && typeof action.rerun_options === "object" && !Array.isArray(action.rerun_options)
        ? action.rerun_options
        : {};
      await API.rerunStage(jobName, action.stage || "render_final", { ...rerunOptions, ...jobOverrides });
      setActionMessage(t("error_advice.cpu_retry_started"));
      showToast(t("error_advice.cpu_retry_started"), "success");
      await reload();
    } catch (error) {
      setActionMessage(`${t("error_advice.action_failed")} ${escapeHtml(error.message || String(error))}`, true);
      showToast(`${t("error_advice.action_failed")} ${error.message || String(error)}`, "error");
    } finally {
      setButtonLoading(button, false);
    }
    return;
  }
  // Any other settings patch changes the defaults for every later video: say so and ask first.
  const env = action.type === "settings_patch_and_rerun" && action.env && typeof action.env === "object" ? action.env : null;
  if (env && Object.keys(env).length) {
    const confirmed = await confirmAction(
      `${t("defaults.save_confirm")}\n${Object.entries(env).map(([key, value]) => `${key} = ${value}`).join("\n")}`,
      {
        title: t("defaults.save_title"),
        confirmLabel: t("defaults.save"),
        cancelLabel: t("common.cancel"),
        tone: "primary",
      },
    );
    if (!confirmed) return;
  }
  setButtonLoading(button, true, t("common.loading"));
  try {
    if (action.type === "settings_patch_and_rerun") {
      if (env) {
        await API.updateSettings({ env });
      }
      if (action.stage) {
        await API.rerunStage(jobName, action.stage);
      }
      setActionMessage(t("error_advice.settings_rerun_started"));
      showToast(t("error_advice.settings_rerun_started"), "success");
      await reload();
      return;
    }
    if (action.type === "rerun_stage" && action.stage) {
      await API.rerunStage(jobName, action.stage);
      setActionMessage(t("job.rerun_started"));
      showToast(t("job.rerun_started"), "success");
      await reload();
      return;
    }
    if (action.type === "skip_transcribe") {
      await API.rerunStage(jobName, action.stage || "detect_silence");
      setActionMessage(t("error_advice.skip_transcribe_started"));
      showToast(t("error_advice.skip_transcribe_started"), "success");
      await reload();
      return;
    }
    if (action.target) {
      location.hash = action.target;
      return;
    }
    setActionMessage(t("error_advice.unsupported_action"), true);
  } catch (error) {
    setActionMessage(`${t("error_advice.action_failed")} ${escapeHtml(error.message || String(error))}`, true);
    showToast(`${t("error_advice.action_failed")} ${error.message || String(error)}`, "error");
  } finally {
    setButtonLoading(button, false);
  }
}

export function bindDownloadActions(root) {
  const handler = async (event) => {
    const button = event.target?.closest?.("[data-copy-path]");
    if (!button) return;
    const original = button.textContent;
    button.disabled = true;
    try {
      await copyText(button.dataset.copyPath || "");
      button.textContent = t("common.copied");
      setTimeout(() => {
        button.textContent = original || t("common.copy");
        button.disabled = false;
      }, 1500);
    } catch (error) {
      button.disabled = false;
      setActionMessage(`${t("common.copy_path_failed")} ${escapeHtml(error.message)}`, true);
    }
  };
  root.addEventListener("click", handler);
  return () => root.removeEventListener("click", handler);
}

export async function copyText(text) {
  if (!text) return;
  if (navigator.clipboard?.writeText && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  try {
    document.execCommand("copy");
  } finally {
    textarea.remove();
  }
}

function setActionMessage(message, isError = false) {
  const box = document.getElementById("job-action-message");
  if (!box) return;
  box.innerHTML = `<div class="${isError ? "error" : "notice"}">${message}</div>`;
}

export function renderQualityGate(quality) {
  if (!quality || typeof quality !== "object") return "";
  const blocking = Array.isArray(quality.blocking) ? quality.blocking : [];
  const advisory = Array.isArray(quality.advisory) ? quality.advisory : [];
  if (!blocking.length && !advisory.length) {
    return `<div class="quality-gate passed" role="status"><strong>${t("quality.passed")}</strong></div>`;
  }
  const item = (entry) => {
    const context = [
      entry.expected && `${t("quality.expected")}: ${entry.expected}`,
      entry.actual && `${t("quality.actual")}: ${entry.actual}`,
      Array.isArray(entry.clips) && entry.clips.length && `${t("quality.clips")}: ${clipTimes(entry.clips)}`,
    ].filter(Boolean).join(" · ");
    const message = qualityCheckMessage(entry);
    return `<li data-motion-item data-motion-key="quality:${escapeHtml(entry.code || message)}"><strong>${escapeHtml(message)}</strong>${context ? `<span>${escapeHtml(context)}</span>` : ""}</li>`;
  };
  return `
    <div class="quality-gate ${blocking.length ? "blocked" : "advisory"}" ${blocking.length ? 'role="alert"' : 'role="status"'}>
      <strong>${blocking.length ? t("quality.blocked") : t("quality.advisory")}</strong>
      ${blocking.length ? `<ul>${blocking.map(item).join("")}</ul>` : ""}
      ${advisory.length ? `<p>${t("quality.advisory")}</p><ul>${advisory.map(item).join("")}</ul>` : ""}
    </div>`;
}

export function renderReviewActions(quality) {
  return `
    <section class="panel review-actions">
      <div>
        <h2>${t("status.review")}</h2>
        <p class="page-subtitle">${t("job.approve_note")}</p>
        ${renderQualityGate(quality)}
        <div id="approve-error"></div>
      </div>
    </section>
  `;
}

// Approve sits in its own bar outside the review panel: the panel's overflow clipping would stop a
// sticky child, and the bar stays pinned to the top while the creator scrolls the review workspace.
export function renderReviewBar() {
  return `
    <div class="review-action-bar">
      <span>${t("status.review")}</span>
      <button class="button primary" id="approve-job" type="button">${t("job.approve")}</button>
    </div>
  `;
}

export function bindReviewActions(root, jobName, reload) {
  const handler = async (e) => {
    if (e.target.id === "approve-job") {
      const button = e.target;
      setButtonLoading(button, true, t("common.loading"));
      try {
        if (!(await approveJob(jobName))) {
          setButtonLoading(button, false);
          return;
        }
        showToast(t("job.approve"), "success");
        await reload();
      } catch (error) {
        const box = document.getElementById("approve-error");
        const message = approvalErrorMessage(error);
        if (box) box.innerHTML = `<div class="error">${t("job.approve_failed")}${escapeHtml(message)}</div>`;
        showToast(`${t("job.approve_failed")}${message}`, "error");
        setButtonLoading(button, false);
      }
    }
  };
  root.addEventListener("click", handler);
  return () => root.removeEventListener("click", handler);
}
