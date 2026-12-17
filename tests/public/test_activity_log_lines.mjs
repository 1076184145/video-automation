// The activity dock's Log panel: job log line rendering and the job.log tail state (GET /jobs/<job>/log polling).
// Run by tests/public/test_activity_log_ui.py, or directly: node --test tests/public/test_activity_log_lines.mjs
import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem() { return "en"; }, setItem() {} };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {} };

const { applyLogChunk, logTailRequest, parseLogTailHeaders, renderLogLines } = await import("../../web/js/activity-bar.js");
const { API } = await import("../../web/js/api.js");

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

// ---------- job.log tail ----------

const encoder = new TextEncoder();
const freshLog = () => ({ loaded: false, offset: 0, size: 0, text: "", decoder: null });
const chunk = (start, size, reset, text) => ({ start, size, reset, bytes: encoder.encode(text) });

test("the first tail read asks for the last bytes and drops a partial first line", () => {
  const log = freshLog();
  assert.deepEqual(logTailRequest(log, 1000), { offset: null, tail: 1000 });
  applyLogChunk(log, chunk(5000, 5017, true, "tial line\nline 2\n"));
  assert.equal(log.text, "line 2\n");
  assert.equal(log.offset, 5017);
  assert.deepEqual(logTailRequest(log, 1000), { offset: 5017, tail: 1000 });
});

test("an empty log is loaded and empty, and the next poll asks from byte 0", () => {
  const log = freshLog();
  applyLogChunk(log, chunk(0, 0, true, ""));
  assert.equal(log.loaded, true);
  assert.equal(log.text, "");
  assert.deepEqual(logTailRequest(log, 1000), { offset: 0, tail: 1000 });
  applyLogChunk(log, chunk(0, 6, false, "first\n"));
  assert.equal(log.text, "first\n");
});

test("an unchanged log keeps its text and offset", () => {
  const log = freshLog();
  applyLogChunk(log, chunk(0, 6, true, "first\n"));
  for (let i = 0; i < 3; i += 1) applyLogChunk(log, chunk(6, 6, false, ""));
  assert.equal(log.text, "first\n");
  assert.equal(log.offset, 6);
});

test("appended bytes are added, and a character split across polls decodes once", () => {
  const log = freshLog();
  applyLogChunk(log, chunk(0, 6, true, "first\n"));
  const bytes = encoder.encode("第二行\n");
  applyLogChunk(log, { start: 6, size: 8, reset: false, bytes: bytes.slice(0, 2) });
  applyLogChunk(log, { start: 8, size: 6 + bytes.length, reset: false, bytes: bytes.slice(2) });
  assert.equal(log.text, "first\n第二行\n");
  assert.equal(log.offset, 6 + bytes.length);
});

test("a tail that starts inside a Chinese character drops the partial line without a replacement character", () => {
  const full = encoder.encode("2026-12-17 10:00:00,000 [INFO] 转写进度：第 1 段\n2026-12-17 10:00:01,000 [INFO] 转写进度：第 2 段\n");
  const cut = full.indexOf(0xe8) + 1; // one byte into "转": the slice starts on continuation bytes
  assert.ok(full[cut] >= 0x80 && full[cut] <= 0xbf);
  const log = applyLogChunk(freshLog(), { start: 100 + cut, size: 100 + full.length, reset: true, bytes: full.slice(cut) });
  assert.equal(log.text, "2026-12-17 10:00:01,000 [INFO] 转写进度：第 2 段\n");
  assert.ok(!log.text.includes("\uFFFD"));
  assert.equal(log.offset, 100 + full.length);
});

test("a tail inside one long line shows nothing until that line ends, then only whole lines", () => {
  const bytes = encoder.encode("日志".repeat(10));
  const log = applyLogChunk(freshLog(), { start: 7, size: 7 + bytes.length - 1, reset: true, bytes: bytes.slice(1) });
  assert.equal(log.text, "");
  applyLogChunk(log, chunk(log.offset, log.offset + 8, false, "结束\n下一"));
  assert.equal(log.text, "下一");
  assert.ok(!log.text.includes("\uFFFD"));
});

test("a first read that ends mid-character finishes the character on the next poll", () => {
  const bytes = encoder.encode("first\n第二行\n");
  const log = applyLogChunk(freshLog(), { start: 0, size: 7, reset: true, bytes: bytes.slice(0, 7) });
  assert.equal(log.text, "first\n");
  applyLogChunk(log, { start: 7, size: bytes.length, reset: false, bytes: bytes.slice(7) });
  assert.equal(log.text, "first\n第二行\n");
  assert.ok(!log.text.includes("\uFFFD"));
});

test("a reset after truncation or rotation replaces the text", () => {
  const log = freshLog();
  applyLogChunk(log, chunk(0, 12, true, "old 1\nold 2\n"));
  applyLogChunk(log, chunk(0, 8, true, "new log\n"));
  assert.equal(log.text, "new log\n");
  assert.equal(log.offset, 8);
  assert.equal(log.size, 8);
});

test("tail headers: start, size and reset, and a missing start reads as a reset from 0", () => {
  const headers = (values) => ({ get: (name) => values[name] ?? null });
  assert.deepEqual(parseLogTailHeaders(headers({ "X-Log-Start": "10", "X-Log-Size": "25", "X-Log-Reset": "0" })),
    { start: 10, size: 25, reset: false });
  assert.deepEqual(parseLogTailHeaders(headers({ "X-Log-Start": "0", "X-Log-Size": "8", "X-Log-Reset": "1" })),
    { start: 0, size: 8, reset: true });
  assert.deepEqual(parseLogTailHeaders(headers({})), { start: 0, size: null, reset: true });
  assert.deepEqual(parseLogTailHeaders(headers({ "X-Log-Start": "-3", "X-Log-Size": "x" })), { start: 0, size: null, reset: true });
});

test("the tail URL asks the log endpoint, never a Range on /files/", () => {
  assert.equal(API.jobLogUrl("job a/b", { offset: null, tail: 65536 }), "/jobs/job%20a%2Fb/log?tail=65536");
  assert.equal(API.jobLogUrl("job", { offset: 0, tail: 65536 }), "/jobs/job/log?offset=0&tail=65536");
  assert.equal(API.jobLogUrl("job"), "/jobs/job/log");
});
