import { API } from "./api.js";
import { language, t } from "./i18n.js";
import { showToast } from "./toast.js";

const ISSUE_PREFIX = "https://github.com/1076184145/video-automation/issues/new?";
// Optional prefill only. Windows hands the address to the browser through the shell, which can cut long
// addresses, so a prefilled report stays well below 2,000 characters; a longer one is copied instead.
export const PREFILL_LIMIT = 1800;

export function diagnosticsCard() {
  return `
    <details class="panel diagnostics" id="diagnostics">
      <summary><strong>${t("report.title")}</strong> <span class="muted">${t("report.subtitle")}</span></summary>
      <p>${t("report.privacy")}</p>
      <div class="report-row">
        <label><input type="checkbox" checked name="hide_names"> ${t("report.hide")}</label>
        <label><input type="checkbox" checked name="include_logs"> ${t("report.logs")}</label>
        <button type="button" class="button" data-refresh>${t("report.refresh")}</button>
      </div>
      <p class="muted" role="status"></p>
      <textarea readonly spellcheck="false" rows="12" aria-label="${t("report.preview")}"></textarea>
      <label class="report-prefill">
        <input type="checkbox" name="prefill">
        <span>${t("report.prefill")}<small class="muted">${t("report.prefill_note")}</small></span>
      </label>
      <div class="report-row">
        ${["github", "copy", "save", "folder"].map(action =>
          `<button type="button" class="button${action === "github" ? " primary" : ""}" data-action="${action}" disabled>${t("report." + action)}</button>`
        ).join("")}
      </div>
      <div data-support hidden>
        <span></span> <button type="button" class="button" data-action="email">${t("report.email")}</button>
      </div>
    </details>`;
}

// The address that opens the GitHub form. Without prefill it is the bare template address, so no report
// data travels in it; with prefill the report fills the form field named by its id, never `body`.
export function issueLink(url, field, markdown, prefill) {
  if (typeof url !== "string" || !url.startsWith(ISSUE_PREFIX)) return null;
  if (!prefill) return { href: url, prefilled: false, reason: "off" };
  const encoded = encodeURIComponent(String(markdown ?? ""));
  if (!/^[A-Za-z0-9_-]+$/.test(String(field ?? "")) || encoded.length > PREFILL_LIMIT) {
    return { href: url, prefilled: false, reason: "too_long" };
  }
  return { href: `${url}&${field}=${encoded}`, prefilled: true, reason: "" };
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return;
  } catch {}
  const active = document.activeElement;
  const field = document.createElement("textarea");
  field.readOnly = true;
  field.value = text;
  field.style.position = "fixed";
  field.style.opacity = "0";
  document.body.append(field);
  try {
    field.select();
    if (!document.execCommand("copy")) throw new Error("copy");
  } finally {
    field.remove();
    active?.focus?.();
  }
}

// Copies the report, then opens the form even when copying failed. Returns the toast to show.
export async function shareOnGitHub(report, prefill, { copy = copyText, open } = {}) {
  const link = issueLink(report?.github_issue_url, report?.github_issue_field, report?.markdown, prefill);
  if (!link) throw new Error("issue url");
  let copied = true;
  try {
    await copy(report.markdown);
  } catch {
    copied = false;
  }
  (open || (href => window.open(href, "_blank", "noopener,noreferrer")))(link.href);
  if (link.prefilled) return { key: "report.prefilled", type: "success" };
  if (!copied) return { key: "report.copy_failed_open", type: "error" };
  if (link.reason === "too_long") return { key: "report.prefill_too_long", type: "warning" };
  return { key: "report.paste", type: "success" };
}

function downloadReport(text) {
  const now = new Date();
  const digits = (...values) => values.map(v => String(v).padStart(2, "0")).join("");
  const date = digits(now.getFullYear(), now.getMonth() + 1, now.getDate());
  const time = digits(now.getHours(), now.getMinutes(), now.getSeconds());
  const link = document.createElement("a");
  link.download = `video-automation-feedback-${date}-${time}.txt`;
  link.href = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

const FAILURES = {
  github: "report.github_failed",
  copy: "report.copy_failed",
  email: "report.copy_failed",
  save: "report.save_failed",
  folder: "report.folder_failed",
};

export function bindDiagnostics(card) {
  const preview = card.querySelector("textarea");
  const status = card.querySelector('[role="status"]');
  const support = card.querySelector("[data-support]");
  const buttons = card.querySelectorAll("[data-action]");
  const prefill = card.querySelector("[name=prefill]");
  let data;
  let controller;

  async function refresh() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    data = null;
    preview.value = "";
    support.hidden = true;
    status.textContent = t("common.loading");
    buttons.forEach(button => { button.disabled = true; });
    try {
      const result = await API.getDiagnostics(
        card.querySelector("[name=hide_names]").checked,
        card.querySelector("[name=include_logs]").checked, language(), signal,
      );
      if (signal.aborted || !card.isConnected) return;
      if (typeof result?.markdown !== "string") throw new Error("diagnostics");
      data = result;
      preview.value = data.markdown;
      status.textContent = data.truncated ? t("report.truncated") : "";
      support.hidden = !data.support_email;
      support.querySelector("span").textContent = data.support_email || "";
      buttons.forEach(button => {
        button.disabled = button.dataset.action === "folder" && !data.log_dir_exists;
      });
    } catch {
      if (!signal.aborted) status.textContent = t("report.unavailable");
    }
  }

  card.addEventListener("toggle", () => {
    if (card.open && !data) refresh();
  });
  // Only the two report options change the report; the prefill choice applies when GitHub opens.
  card.addEventListener("change", event => {
    if (event.target?.name === "hide_names" || event.target?.name === "include_logs") refresh();
  });
  card.querySelector("[data-refresh]").addEventListener("click", refresh);
  for (const button of buttons) {
    button.addEventListener("click", async () => {
      if (!data) return;
      const action = button.dataset.action;
      try {
        if (action === "folder") return await API.openLogs();
        if (action === "save") return downloadReport(data.markdown);
        if (action === "github") {
          const result = await shareOnGitHub(data, prefill.checked);
          return showToast(t(result.key), result.type);
        }
        await copyText(action === "email" ? data.support_email : data.markdown);
        showToast(t("report.copied"), "success");
      } catch {
        showToast(t(FAILURES[action] || "report.copy_failed"), "error");
      }
    });
  }
}
