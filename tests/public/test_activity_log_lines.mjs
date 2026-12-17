// Job log lines in the activity dock's Log panel. Run by tests/public/test_activity_log_ui.py, or directly:
// node --test tests/public/test_activity_log_lines.mjs
import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem() { return "en"; }, setItem() {} };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {} };

const { renderLogLines } = await import("../../web/js/activity-bar.js");

test("job log lines split timestamp and level and tint by severity", () => {
  const html = renderLogLines([
    "2026-10-29 11:40:09,380 [INFO] Probe finished",
    "2026-10-29 11:40:10,001 [WARNING] Low audio level",
    "2026-10-29 11:40:11,500 [ERROR] Render failed",
  ].join("\n"));

  assert.match(html, /<span class="log-line is-info"><span class="log-ts">2026-10-29 11:40:09,380<\/span>/);
  assert.match(html, /class="log-line is-warning"/);
  assert.match(html, /class="log-line is-error"/);
  assert.match(html, /<span class="log-lvl">ERROR<\/span>/);
});

test("job log continuation lines keep the previous level and text is escaped", () => {
  const html = renderLogLines([
    "2026-10-29 11:40:11,500 [ERROR] <script>alert(1)</script>",
    "Traceback (most recent call last):",
    "  File \"render.py\", line 3 & more",
  ].join("\n"));

  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(html, /&amp; more/);
  assert.equal(html.match(/class="log-line is-error"/g)?.length, 3, "the traceback lines stay tinted as errors");
});

test("lines without a timestamp before any level render as plain info lines", () => {
  const html = renderLogLines("plain text line");

  assert.match(html, /<span class="log-line is-info">plain text line<\/span>/);
  assert.doesNotMatch(html, /log-ts/);
});
