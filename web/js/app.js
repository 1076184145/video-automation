import { API } from "./api.js";
import { initializeSession } from "./session-auth.js";
import { installActivityBar } from "./activity-bar.js";
import { language, setLanguage, t, tCount } from "./i18n.js";
import { addRoute, lazyView, startRouter } from "./router.js";
import { icon } from "./icons.js";
import { installBrowserNotifications } from "./notifications.js";
import { installMotionSystem } from "./motion.js";
import { installOfflineBanner } from "./offline-banner.js";
import { installShortcutHelp } from "./shortcut-help.js";
import { applyTheme, nextThemePreference, savedThemePreference, saveThemePreference, watchSystemTheme } from "./theme.js";
import { showToast } from "./toast.js";
import { escapeHtml } from "./utils.js";

// Application shell: the top bar (Home · New · Library · Settings), the tools slot, section tabs for
// Library and Settings, the health pill, language/theme switching, the persistent activity bar and route
// registration. Page logic lives in the lazily imported view modules.

const navItems = [
  ["#/", "nav.home", "home", (hash) => hash === "#/" || hash === "" || hash.startsWith("#/jobs/")],
  ["#/new", "nav.new", "new", (hash) => hash.startsWith("#/new")],
  ["#/library", "nav.library", "library", (hash) => /^#\/(library|projects|publish)(\/|$|\?)/.test(hash)],
  ["#/settings", "nav.settings", "settings", (hash) => /^#\/(settings|health)(\/|$|\?)/.test(hash)],
];

// Extension slot for tools that ship later. Recording Director is reserved here: its route renders a
// placeholder (director.js) until the feature itself replaces that module. Each entry:
// [href, label key, icon, { soon }].
const toolItems = [
  ["#/director", "nav.director", "director", { soon: true }],
];

const sectionTabs = {
  library: [
    ["#/library/videos", "library.tab_videos", ["#/library", "#/library/videos"]],
    ["#/library/projects", "library.tab_projects", ["#/projects", "#/library/projects"]],
    ["#/library/publish", "library.tab_publish", ["#/publish", "#/library/publish"]],
    ["#/library/capture", "library.tab_capture", ["#/library/capture"]],
    ["#/library/ai", "library.tab_ai", ["#/library/ai"]],
  ],
  settings: [
    ["#/settings/rough", "settings.tab_rough", ["#/settings", "#/settings/rough"]],
    ["#/settings/finish", "settings.tab_finish", ["#/settings/finish"]],
    ["#/settings/ai", "settings.tab_ai", ["#/settings/ai"]],
    ["#/settings/system", "settings.tab_system", ["#/settings/system"]],
    ["#/settings/health", "settings.tab_health", ["#/settings/health", "#/health"]],
  ],
};

let needsYouCount = 0;
let healthState = null;

function currentHash() {
  return (location.hash || "#/").split("?")[0];
}

function renderNav() {
  const hash = currentHash();
  const nav = document.getElementById("nav");
  nav.innerHTML = navItems.map(([href, key, iconName, isActive]) => {
    const activeClass = isActive(hash) ? "active" : "";
    const badge = href === "#/" && needsYouCount > 0
      ? `<span class="nav-badge" aria-label="${escapeHtml(t("nav.needs_you_count").replace("{count}", String(needsYouCount)))}">${needsYouCount}</span>`
      : "";
    return `<a class="nav-link ${activeClass}" href="${href}" title="${t(key)}" aria-label="${t(key)}"${activeClass ? ' aria-current="page"' : ""}>${icon(iconName)}<span class="nav-label">${t(key)}</span>${badge}</a>`;
  }).join("");
  const tools = document.getElementById("nav-tools");
  if (tools) {
    tools.innerHTML = toolItems.length ? `
      <div class="nav-tools-label">${t("nav.tools")}</div>
      ${toolItems.map(([href, key, iconName, options = {}]) => `
        <a class="nav-link nav-slot ${hash === href ? "active" : ""} ${options.soon ? "is-soon" : ""}" href="${href}" title="${t(key)}${options.soon ? ` · ${t("nav.soon")}` : ""}" aria-label="${t(key)}${options.soon ? ` (${t("nav.soon")})` : ""}">${icon(iconName)}<span class="nav-label">${t(key)}</span>${options.soon ? `<span class="nav-soon">${t("nav.soon")}</span>` : ""}</a>`).join("")}` : "";
  }
  renderHealthPill();
  renderSectionTabs(hash);
  const switcher = document.getElementById("language-switch");
  const themeTitle = `${t("theme.toggle")} · ${themeModeLabel()}`;
  switcher.innerHTML = `
    <button class="theme-button" type="button" data-theme-toggle title="${themeTitle}" aria-label="${themeTitle}">${icon(themeIcon())}</button>
    <div class="lang-group" role="group" aria-label="Language / 语言">
      <button class="lang-button ${language() === "zh" ? "active" : ""}" type="button" data-lang="zh" lang="zh-CN" aria-pressed="${language() === "zh"}">中</button>
      <button class="lang-button ${language() === "en" ? "active" : ""}" type="button" data-lang="en" lang="en" aria-pressed="${language() === "en"}">EN</button>
    </div>
  `;
  switcher.querySelector("[data-theme-toggle]")?.addEventListener("click", toggleTheme);
  switcher.querySelectorAll("[data-lang]").forEach((button) => {
    button.addEventListener("click", () => setLanguage(button.dataset.lang));
  });
}

function renderSectionTabs(hash) {
  const target = document.getElementById("section-tabs");
  if (!target) return;
  const section = /^#\/(library|projects|publish)(\/|$)/.test(hash)
    ? "library"
    : /^#\/(settings|health)(\/|$)/.test(hash) ? "settings" : "";
  const tabs = sectionTabs[section];
  target.hidden = !tabs;
  document.body.classList.toggle("has-section-tabs", Boolean(tabs));
  if (!tabs) {
    target.innerHTML = "";
    return;
  }
  target.setAttribute("aria-label", t(section === "library" ? "nav.library" : "nav.settings"));
  target.innerHTML = `
    <div class="section-tabs-inner">
      <p class="section-title">${t(section === "library" ? "nav.library" : "nav.settings")}</p>
      <div class="section-tab-row">
        ${tabs.map(([href, key, aliases]) => {
          const isActive = aliases.includes(hash);
          return `<a class="section-tab ${isActive ? "active" : ""}" href="${href}"${isActive ? ' aria-current="page"' : ""}>${t(key)}</a>`;
        }).join("")}
      </div>
    </div>`;
}

function renderHealthPill() {
  const pill = document.getElementById("health-pill");
  if (!pill) return;
  if (!healthState) {
    pill.hidden = true;
    return;
  }
  const { tone, count } = healthState;
  const label = tone === "ok" ? t("health.pill_ready") : tCount("health.pill_issues", count);
  pill.hidden = false;
  pill.className = `health-pill ${tone}`;
  pill.title = label;
  pill.setAttribute("aria-label", `${t("nav.health")}: ${label}`);
  // The count only shows when the label is hidden (below 1280px, see style.css), so issues still stand out there.
  const issues = tone === "ok" ? "" : `<span class="health-count" aria-hidden="true">${count > 99 ? "99+" : String(count)}</span>`;
  pill.innerHTML = `<span class="health-dot" aria-hidden="true"></span>${issues}<span class="nav-label">${escapeHtml(label)}</span>`;
}

async function loadHealthPill() {
  try {
    const health = await API.getHealth({ timeout: 4000, retries: 0 });
    const missing = (health.checks || []).filter((check) => !check.exists && !check.optional).length;
    const warnings = Array.isArray(health.warnings) ? health.warnings.length : 0;
    healthState = missing
      ? { tone: "bad", count: missing }
      : warnings ? { tone: "warn", count: warnings } : { tone: "ok", count: 0 };
  } catch {
    healthState = null;
  }
  renderHealthPill();
}

function themeIcon() {
  return { system: "monitor", light: "sun", dark: "moon" }[savedThemePreference()] || "monitor";
}

function themeModeLabel() {
  return t(`theme.mode_${savedThemePreference()}`);
}

function toggleTheme() {
  saveThemePreference(nextThemePreference(savedThemePreference()));
  renderNav();
  showToast(`${t("theme.changed")}${themeModeLabel()}`, "success");
}

function redirectTo(target) {
  return () => {
    location.replace(target);
  };
}

applyTheme();
await initializeSession(language());

window.addEventListener("hashchange", renderNav);
window.addEventListener("va:route-hash-sync", renderNav);
window.addEventListener("languagechange", renderNav);
window.addEventListener("va:needs-you", (event) => {
  const count = Math.max(0, Number(event.detail?.count) || 0);
  if (count === needsYouCount) return;
  needsYouCount = count;
  renderNav();
});

addRoute(/^\/$/, lazyView(() => import("./dashboard.js"), "renderDashboard"), "nav.home");
addRoute(/^\/new(?:\?.*)?$/, lazyView(() => import("./new-job.js"), "renderNewJob"), "nav.new");
addRoute(/^\/jobs\/([^/?]+)(?:\/([123]))?$/, lazyView(() => import("./job-detail.js?v=20261207-1"), "renderJobDetail"), (match) => decodeURIComponent(match[1] || ""));
addRoute(/^\/library\/?$/, redirectTo("#/library/videos"), "nav.library");
addRoute(/^\/library\/videos$/, lazyView(() => import("./dashboard.js"), "renderVideoLibrary"), "library.tab_videos");
addRoute(/^\/(?:library\/)?projects$/, lazyView(() => import("./projects.js"), "renderProjects"), "nav.projects");
addRoute(/^\/(?:library\/)?publish$/, lazyView(() => import("./publish-center.js"), "renderPublishCenterPage"), "nav.publish");
addRoute(/^\/library\/capture$/, lazyView(() => import("./library.js"), "renderCaptureLibrary"), "library.tab_capture");
addRoute(/^\/library\/ai$/, lazyView(() => import("./library.js"), "renderAiLibrary"), "library.tab_ai");
addRoute(/^\/settings(?:\/(rough|finish|ai|system))?$/, lazyView(() => import("./settings.js"), "renderSettings"), "nav.settings");
addRoute(/^\/settings\/health$/, lazyView(() => import("./health.js"), "renderHealth"), "nav.health");
addRoute(/^\/health$/, lazyView(() => import("./health.js"), "renderHealth"), "nav.health");
addRoute(/^\/director$/, lazyView(() => import("./director.js"), "renderDirector"), "nav.director");

watchSystemTheme(renderNav);
installMotionSystem();
renderNav();
installActivityBar(document.getElementById("activity-bar"));
startRouter();
installShortcutHelp();
installOfflineBanner(document.getElementById("offline-banner"));
installBrowserNotifications();
loadHealthPill();
setInterval(() => {
  if (document.visibilityState === "visible") loadHealthPill();
}, 120000);
