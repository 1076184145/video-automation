// Short dates on Home rows and board cards: they follow the UI language (uiLocale() in web/js/i18n.js), not the
// OS locale, and a missing or unparseable created_at leaves the time out. Run by tests/public/test_job_dates_ui.py,
// or directly: node --test tests/public/test_job_dates.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, dispatchEvent() { return true; } };
globalThis.document = { documentElement: {} };

const i18n = await import("../../web/js/i18n.js");
const { formatShortDate } = await import("../../web/js/utils.js");
const { renderJobCard } = await import("../../web/js/job-card.js");
const { renderBoardForTest } = await import("../../web/js/dashboard.js");

// No trailing Z: parsed as local time, so the rendered hour is 10:00 in every time zone.
const WHEN = "2026-12-01T10:00:00";

function job(name, fields = {}) {
  return {
    job_dir: `D:/jobs/${name}`,
    source_path: `D:/videos/${name}.mp4`,
    status: "needs_review",
    created_at: WHEN,
    updated_at: WHEN,
    files: [],
    ...fields,
  };
}

const boardFor = (fields) => renderBoardForTest([job("edge", { flow_id: "flow-x", flow_stage: 1, ...fields })]);
const rowFor = (fields) => renderJobCard(job("edge", fields));

function inLanguage(language, run) {
  i18n.setLanguage(language);
  try {
    return run();
  } finally {
    i18n.setLanguage("en");
  }
}

test("uiLocale maps the UI language to a BCP 47 tag and setLanguage puts it on <html lang>", () => {
  assert.equal(i18n.uiLocale(), "en");
  inLanguage("zh", () => {
    assert.equal(i18n.uiLocale(), "zh-CN");
    assert.equal(document.documentElement.lang, "zh-CN");
  });
  assert.equal(i18n.uiLocale(), "en");
  assert.equal(document.documentElement.lang, "en");
});

test("formatShortDate gives an empty string for missing or unparseable values", () => {
  for (const value of [undefined, null, "", "   ", "not a date", "2026-13-45T99:99:99", {}, [], Number.NaN]) {
    assert.equal(formatShortDate(value), "", `formatShortDate(${String(value)})`);
    assert.equal(formatShortDate(value, "zh-CN"), "", `formatShortDate(${String(value)}, "zh-CN")`);
  }
});

test("formatShortDate formats in the locale it is given", () => {
  // \s: newer ICU data puts a narrow no-break space before AM/PM.
  assert.match(formatShortDate(WHEN, "en"), /^Dec 1, 10:00\sAM$/);
  assert.equal(formatShortDate(WHEN, "zh-CN"), "12月1日 10:00");
});

test("rows and board cards leave the time out when created_at is missing or unparseable", () => {
  for (const value of [undefined, null, "", "   ", "not a date", {}]) {
    const board = boardFor({ created_at: value });
    const row = rowFor({ created_at: value });
    for (const html of [board, row]) {
      assert.match(html, /edge\.mp4/, "the card still renders");
      assert.doesNotMatch(html, /<time|undefined|Invalid Date|NaN|\[object Object\]|not a date/, `created_at ${String(value)}`);
    }
    assert.match(board, /<span class="home-board-foot"><span class="home-board-line [^"]*">[^<]+<\/span><\/span>/,
      "the board footer keeps just its next-action line");
  }
});

test("rows and board cards show the short date in the UI language", () => {
  for (const [html, cls] of [[boardFor({}), "home-board-time"], [rowFor({}), "job-time"]]) {
    assert.match(html, new RegExp(`<time class="${cls}" datetime="${WHEN}" title="Created: [^"]+">Dec 1, 10:00\\sAM</time>`));
  }
  inLanguage("zh", () => {
    assert.match(boardFor({}), /<time class="home-board-time"[^>]*>12月1日 10:00<\/time>/);
    assert.match(rowFor({}), /<time class="job-time"[^>]*>12月1日 10:00<\/time>/);
  });
});

test("rows and board cards pass the UI locale explicitly, whatever the machine's default locale is", () => {
  const original = Date.prototype.toLocaleString;
  const seen = [];
  Date.prototype.toLocaleString = function (locale, options) {
    if (options?.month === "short") seen.push(locale);
    return original.call(this, locale, options);
  };
  try {
    boardFor({});
    rowFor({});
    inLanguage("zh", () => {
      boardFor({});
      rowFor({});
    });
  } finally {
    Date.prototype.toLocaleString = original;
  }
  assert.deepEqual(seen, ["en", "en", "zh-CN", "zh-CN"]);
});
