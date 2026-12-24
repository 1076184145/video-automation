import { API, isAbortError } from "./api.js";
import { t } from "./i18n.js";

// The framing of one vertical video: vertical_mode of its job. "" follows the default (VERTICAL_MODE) and is not sent.
const FRAMINGS = ["", "crop", "blur", "pad"];

export function framingOptionsHtml(selected = "") {
  return FRAMINGS.map((mode) => `<option value="${mode}"${mode === selected ? " selected" : ""}>${t(`framing.${mode || "default"}`)}</option>`).join("");
}

/** Whether the server frames a job as it is told. Older servers and the other backends would ignore the choice. */
export async function supportsJobFraming(signal) {
  try {
    return (await API.getCapabilities({ signal, timeout: 5000, retries: 0 }))?.features?.job_vertical_mode === true;
  } catch (error) {
    if (isAbortError(error, signal)) throw error;
    return false;
  }
}
