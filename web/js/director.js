import { t } from "./i18n.js";
import { icon } from "./icons.js";

// Placeholder for the Recording Director (a guided recording tool that ships separately). The sidebar's Tools
// slot and Home's start card link here; the feature replaces this module and keeps the #/director route.

export function renderDirectorPlaceholder() {
  return `
    <section class="page-head">
      <div>
        <h1 class="page-title">${t("nav.director")} <span class="nav-soon">${t("nav.soon")}</span></h1>
        <p class="page-subtitle">${t("director.subtitle")}</p>
      </div>
    </section>
    <section class="director-slot">
      <div class="director-steps" aria-hidden="true">
        <div><span>1</span>${t("director.step_plan")}</div>
        <div><span>2</span>${t("director.step_record")}</div>
        <div><span>3</span>${t("director.step_hand_off")}</div>
      </div>
      <article class="panel director-card">
        <h2>${icon("director")}${t("director.what_title")}</h2>
        <ul>
          <li>${t("director.what_1")}</li>
          <li>${t("director.what_2")}</li>
          <li>${t("director.what_3")}</li>
        </ul>
        <p class="muted">${t("director.meanwhile")}</p>
        <div class="director-actions">
          <a class="button primary" href="#/new">${t("director.start_stage")}</a>
          <a class="button" href="#/library/capture">${t("director.open_capture")}</a>
        </div>
      </article>
    </section>`;
}

export function renderDirector() {
  document.getElementById("app").innerHTML = renderDirectorPlaceholder();
}
