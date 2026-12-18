import { t } from "./i18n.js";

// Offline banner: while the browser reports no network (the window `offline` event), a status line under the top
// bar says so. That event is about the network, not about the API, which runs on this computer and may well still
// answer, so the text must not call the local service unreachable. It follows the UI language, also while showing.

/**
 * Drive the banner element (#offline-banner in index.html). Returns the render function, for tests.
 * `win` and `nav` default to the page's window and navigator.
 */
export function installOfflineBanner(banner, { win = window, nav = navigator } = {}) {
  if (!banner) return () => {};
  let offline = nav.onLine === false;
  const render = () => {
    banner.hidden = !offline;
    banner.textContent = offline ? t("app.offline_banner") : "";
  };
  win.addEventListener("offline", () => {
    offline = true;
    render();
  });
  win.addEventListener("online", () => {
    offline = false;
    render();
  });
  win.addEventListener("languagechange", render);
  render();
  return render;
}
