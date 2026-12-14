// The GitHub reporting flow of the Report an Issue card. Run by tests/public/test_diagnostics.py, or directly:
// node --test tests/public/test_diagnostics_ui.mjs
import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem() { return "en"; }, setItem() {} };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {} };

const { PREFILL_LIMIT, diagnosticsCard, issueLink, shareOnGitHub } = await import("../../web/js/diagnostics.js");

const URL = "https://github.com/1076184145/video-automation/issues/new?template=bug_report.yml";
const report = (markdown = "## Environment\n- OS: Test") => ({ markdown, github_issue_url: URL, github_issue_field: "diagnostics" });

function recorder({ copyFails = false } = {}) {
  const calls = { copied: [], opened: [] };
  return {
    calls,
    copy: async text => {
      calls.copied.push(text);
      if (copyFails) throw new Error("clipboard blocked");
    },
    open: href => calls.opened.push(href),
  };
}

test("the card offers prefill as an unchecked opt-in with its privacy note", () => {
  const html = diagnosticsCard();
  assert.match(html, /<input type="checkbox" name="prefill">/);
  assert.match(html, /checked name="hide_names"/);
  assert.match(html, /checked name="include_logs"/);
  assert.match(html, /page address/);
});

test("by default the form opens without report data in the address", () => {
  assert.deepEqual(issueLink(URL, "diagnostics", "secret report", false), { href: URL, prefilled: false, reason: "off" });
});

test("prefill fills the form field by id, never the body parameter", () => {
  const link = issueLink(URL, "diagnostics", "## Environment\n- OS: Test & more", true);
  assert.equal(link.prefilled, true);
  assert.ok(link.href.startsWith(`${URL}&diagnostics=`));
  assert.ok(!link.href.includes("body="));
  assert.equal(decodeURIComponent(link.href.slice(`${URL}&diagnostics=`.length)), "## Environment\n- OS: Test & more");
});

test("a report too long to prefill falls back to the bare form address", () => {
  const fits = "x".repeat(PREFILL_LIMIT);
  assert.ok(issueLink(URL, "diagnostics", fits, true).href.length < 2000);
  assert.deepEqual(issueLink(URL, "diagnostics", fits + "x", true), { href: URL, prefilled: false, reason: "too_long" });
  assert.equal(issueLink(URL, "diag nostics", "short", true).prefilled, false);
});

test("an address outside the project's issue form is refused", () => {
  assert.equal(issueLink("https://example.com/issues/new?x=1", "diagnostics", "r", false), null);
  assert.equal(issueLink(undefined, "diagnostics", "r", false), null);
});

test("clipboard-only reporting copies the report and opens the bare form", async () => {
  const { calls, copy, open } = recorder();
  const result = await shareOnGitHub(report(), false, { copy, open });
  assert.deepEqual(calls, { copied: ["## Environment\n- OS: Test"], opened: [URL] });
  assert.deepEqual(result, { key: "report.paste", type: "success" });
});

test("a clipboard failure still opens the form", async () => {
  const { calls, copy, open } = recorder({ copyFails: true });
  const result = await shareOnGitHub(report(), false, { copy, open });
  assert.deepEqual(calls.opened, [URL]);
  assert.deepEqual(result, { key: "report.copy_failed_open", type: "error" });
});

test("prefill opens the filled form, also when copying fails", async () => {
  const { calls, copy, open } = recorder({ copyFails: true });
  const result = await shareOnGitHub(report(), true, { copy, open });
  assert.ok(calls.opened[0].startsWith(`${URL}&diagnostics=`));
  assert.deepEqual(result, { key: "report.prefilled", type: "success" });
});

test("a requested prefill that is too long says so and relies on the clipboard", async () => {
  const { calls, copy, open } = recorder();
  const result = await shareOnGitHub(report("y".repeat(PREFILL_LIMIT + 1)), true, { copy, open });
  assert.deepEqual(calls.opened, [URL]);
  assert.deepEqual(result, { key: "report.prefill_too_long", type: "warning" });
});

test("a bad issue address neither copies nor opens anything", async () => {
  const { calls, copy, open } = recorder();
  await assert.rejects(shareOnGitHub({ ...report(), github_issue_url: "https://example.com/" }, false, { copy, open }));
  assert.deepEqual(calls, { copied: [], opened: [] });
});
