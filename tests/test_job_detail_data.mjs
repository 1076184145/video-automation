import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = {
  getItem() {
    return "en";
  },
  setItem() {},
};

Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: { language: "en", platform: "test" },
});

globalThis.window = {
  addEventListener() {},
};

const dataModule = await import("../web/js/job-detail-data.js");
const { isJobEventForName, isTypingTarget, parseEventPayload, shouldApplyLiveJobEvent } = dataModule;

test("parseEventPayload returns parsed data and tolerates malformed events", () => {
  assert.deepEqual(parseEventPayload({ data: '{"status":"done"}' }), { status: "done" });
  assert.deepEqual(parseEventPayload({ data: "{invalid" }), {});
});

test("isTypingTarget recognizes interactive descendants", () => {
  assert.equal(isTypingTarget({ closest: () => ({ tagName: "INPUT" }) }), true);
  assert.equal(isTypingTarget({ closest: () => null }), false);
  assert.equal(isTypingTarget(null), false);
});

test("isJobEventForName matches SSE jobs without relying on page globals", () => {
  assert.equal(isJobEventForName({ job_dir: "D:/jobs/example-job" }, "example-job"), true);
  assert.equal(isJobEventForName({ job_dir: "D:/jobs/other-job" }, "example-job"), false);
  assert.equal(isJobEventForName(null, "example-job"), false);
});

test("stale runtime state ignores legacy SSE snapshots without runtime metadata", () => {
  assert.equal(shouldApplyLiveJobEvent(true), false);
  assert.equal(shouldApplyLiveJobEvent(false), true);
});

test("an idle finished job page reacts to its job turning busy, not to its own finished-job events", () => {
  const { isIdleFinishedJobEvent } = dataModule;
  assert.equal(typeof isIdleFinishedJobEvent, "function", "the job page needs this to keep listening while idle");
  // Idle and finished: a render started elsewhere ("queued", then a stage) must reach the page...
  for (const status of ["queued", "rendering_review", "transcribing", "canceling"]) {
    assert.equal(isIdleFinishedJobEvent("needs_review", false, status), false, status);
    assert.equal(isIdleFinishedJobEvent("done", false, status), false, status);
  }
  // ...while events that still show it finished are left alone, as when the page did not listen.
  assert.equal(isIdleFinishedJobEvent("needs_review", false, "needs_review"), true);
  assert.equal(isIdleFinishedJobEvent("needs_review", false, "done"), true);
  // A busy page, or a queue that still owns the job, keeps handling every event as before.
  assert.equal(isIdleFinishedJobEvent("rendering_review", false, "needs_review"), false);
  assert.equal(isIdleFinishedJobEvent("needs_review", true, "needs_review"), false);
});
