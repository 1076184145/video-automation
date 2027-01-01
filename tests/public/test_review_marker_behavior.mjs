// Public pure behavior: execute the actual marker helpers, with no browser or private data.
import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = { getItem: () => "en", setItem() {}, removeItem() {} };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US" } });
globalThis.window = { addEventListener() {}, dispatchEvent() {}, location: { origin: "http://127.0.0.1" } };
globalThis.document = { documentElement: {} };

const { reviewTime, reviewFields, reviewMutation, markerActive } = await import("../../web/js/review-markers.js");

test("review clock is output milliseconds, including hour boundaries", () => {
  assert.equal(reviewTime(3600123), "01:00:00.123");
  assert.equal(reviewTime(-1), "");
  assert.equal(markerActive({start_ms: 1000, end_ms: null}, 1250), true);
  assert.equal(markerActive({start_ms: 1000, end_ms: null}, 1251), false);
  assert.equal(markerActive({start_ms: 1000, end_ms: 2000}, 2000), true);
});

test("points and intervals normalize consistently and invalid input is rejected", () => {
  assert.deepEqual(reviewFields("00:01.5", "1.5", 3000, "visual", "pending", "Example"),
    {start_ms:1500,end_ms:null,category:"visual",status:"pending",comment:"Example"});
  assert.equal(reviewFields("0.5", "2.5", 3000, "subtitle", "fixed", "Example").end_ms, 2500);
  for (const [start,end,comment] of [["00:61","", "Example"], ["2","1","Example"], ["4","","Example"], ["1",""," "]]) {
    assert.throws(() => reviewFields(start,end,3000,"visual","pending",comment));
  }
});

test("writes bind revision and version to the exact displayed video", () => {
  const snapshot = {revision: 7, video_version: "a".repeat(64), video:{name:"review.mp4"}};
  const marker = {start_ms:250, comment:"Synthetic example"};
  assert.deepEqual(reviewMutation(snapshot,"create",marker),
    {video:"review.mp4",expected_revision:7,video_version:"a".repeat(64),action:"create",marker});
});