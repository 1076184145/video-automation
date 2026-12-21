// Approving a job, shared by the review page and the stage path. Very short clips without confirmed speech wait for
// a person; the dialog asks once about exactly those clips and approves the video as it is, with no edit or new render.
import { API } from "./api.js";
import { confirmAction } from "./confirm-dialog.js";
import { localizedErrorMessage, t } from "./i18n.js";
import { formatTime } from "./utils.js";

const blockingChecks = (error) => {
  const blocking = error?.payload?.error?.details?.blocking;
  return Array.isArray(blocking) ? blocking : [];
};

export function qualityCheckMessage(check) {
  const key = check?.code ? `quality.check.${check.code}` : "";
  const localized = key ? t(key) : "";
  return localized && localized !== key ? localized : check?.message || check?.code || "";
}

// Short clips need more than whole seconds to be found on the timeline.
const tenths = (seconds) => {
  const value = Math.round(Math.max(0, Number(seconds) || 0) * 10);
  return `${formatTime(Math.floor(value / 10))}.${value % 10}`;
};

export function clipTimes(clips) {
  return (Array.isArray(clips) ? clips : [])
    .map((clip) => `${tenths(clip.start)}–${tenths(clip.end)}`)
    .join(t("quality.clip_separator"));
}

// True when the job was approved, false when the person decided not to.
export async function approveJob(name) {
  try {
    await API.approveJob(name);
    return true;
  } catch (error) {
    const checks = blockingChecks(error);
    const [check] = checks;
    if (checks.length !== 1 || check.code !== "short_clips_unconfirmed" || !check.confirm_token) throw error;
    const confirmed = await confirmAction(t("job.approve_short_confirm").replace("{clips}", clipTimes(check.clips)), {
      title: t("job.approve_short_title"),
      confirmLabel: t("job.approve"),
      cancelLabel: t("common.cancel"),
      tone: "primary",
    });
    if (!confirmed) return false;
    await API.approveJob(name, { confirm_short_clips: check.confirm_token });
    return true;
  }
}

// What stopped the approval, in the interface language.
export function approvalErrorMessage(error) {
  const reasons = blockingChecks(error).map(qualityCheckMessage).filter(Boolean);
  return [localizedErrorMessage(error), ...reasons].filter(Boolean).join(" ");
}
