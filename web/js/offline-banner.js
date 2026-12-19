import { t } from "./i18n.js";

// Offline banner: while the browser reports no network (the window `offline` event), a status line under the top
// bar says so. That event is about the network, not about the API, which runs on this computer and may well still
// answer, so the text must not call the local service unreachable. It follows the UI language, also while showing.
// The banner is a row of the page, not an overlay. What else sticks to the top of the window has to make room for
// it, so its height, however many lines it takes, is published as --offline-banner-height (see style.css).

/**
 * Drive the banner element (#offline-banner in index.html). Returns the render function, for tests.
 * `win`, `nav` and `root` default to the page's window, navigator and root element.
 */
export function installOfflineBanner(banner, { win = window, nav = navigator, root = document.documentElement } = {}) {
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
  if (typeof globalThis.ResizeObserver === "function") {
    // Called before the next paint when the banner shows, hides (height 0) or wraps differently.
    new globalThis.ResizeObserver(() => {
      root.style.setProperty("--offline-banner-height", `${banner.getBoundingClientRect().height}px`);
    }).observe(banner);
  }
  render();
  return render;
}
