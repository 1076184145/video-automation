import { API } from "./api.js";
import { confirmAction } from "./confirm-dialog.js";
import { t } from "./i18n.js";
import { versionWithoutTranscript } from "./job-detail-data.js";
import { clearReviewDraft } from "./review-drafts.js";
import { setButtonLoading, showToast } from "./toast.js";
import { escapeHtml, formatDate } from "./utils.js";

export function renderRevisionHistory(revisions = []) {
  if (!revisions.length) return `<div class="empty">${t("revisions.empty")}</div>`;
  return `
    <div class="revision-list">
      ${revisions.map((revision) => `
        <div class="revision-row" data-motion-item data-motion-key="revision:${escapeHtml(revision.id)}">
          <div>
            <strong>${t("revisions.revision")} ${Number(revision.revision || 0)}</strong>
            <span class="badge optional">${t(`revisions.kind_${revision.kind}`)}</span>
            <p>${escapeHtml(revision.summary || "")} · ${escapeHtml(formatDate(revision.created_at))}</p>
          </div>
          <button class="button compact-button" type="button" data-restore-revision="${escapeHtml(revision.id)}">${t("revisions.restore")}</button>
        </div>
      `).join("")}
    </div>`;
}

// `settleTranscriptDraft` drops the unsaved edit of this window; that of another one stays.
export function bindRevisionHistory(root, jobName, reload, getCutsVersion = () => null, onTranscriptSaved = () => {}, getTranscriptVersion = () => null, settleTranscriptDraft = () => {}) {
  const handler = async (event) => {
    const button = event.target?.closest?.("[data-restore-revision]");
    if (!button) return;
    const expectedCutsVersion = getCutsVersion();
    const expectedTranscriptVersion = getTranscriptVersion();
    const confirmed = await confirmAction(t("revisions.restore_confirm"), {
      title: t("revisions.restore"),
      confirmLabel: t("revisions.restore"),
      cancelLabel: t("common.cancel"),
      tone: "primary",
    });
    if (!confirmed) return;
    setButtonLoading(button, true, t("common.loading"));
    try {
      const revision = await API.getRevision(jobName, button.dataset.restoreRevision);
      if (revision.kind === "transcript") {
        const base = expectedTranscriptVersion || await versionWithoutTranscript(jobName);
        const result = await API.updateTranscript(jobName, revision.payload?.segments || [], base);
        // A restored transcript is a transcript save: a clip draft follows it only once it is saved (not 202).
        if (!result?.pending) {
          try { onTranscriptSaved(result); } catch { /* the transcript itself is restored */ }
        }
      } else if (revision.kind === "cuts") {
        await API.updateCuts(jobName, revision.payload?.clips || [], expectedCutsVersion);
      }
      if (revision.kind === "transcript") settleTranscriptDraft();
      else clearReviewDraft(jobName, revision.kind);
      showToast(t("revisions.restored"), "success");
      await reload();
    } catch (error) {
      const code = error.payload?.error?.code;
      const message = code === "cuts_version_conflict" || code === "cuts_version_required"
        ? t("job.cuts_version_reload_before_restore")
        : code === "transcript_version_conflict" ? t("job.transcript_version_reload_before_restore")
          : code === "transcript_version_required" ? t("job.transcript_version_unknown") : `${t("revisions.restore_failed")} ${error.message}`;
      showToast(message, "error");
    } finally {
      setButtonLoading(button, false);
    }
  };
  root.addEventListener("click", handler);
  return () => root.removeEventListener("click", handler);
}
