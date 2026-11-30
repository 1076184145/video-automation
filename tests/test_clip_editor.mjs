import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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

const { bindClipHorizontalScroll, collectEditedClipsForTest, renderClips } = await import("../web/js/clip-editor.js");

test("renderClips creates editable rows and applies feedback state", () => {
  const html = renderClips(
    {
      clips: [
        {
          start: 0,
          end: 6.5,
          duration: 6.5,
          keep: true,
          reason: "before silence",
          transcript_text: "字幕 <x>",
          final_score: 45.9,
        },
      ],
    },
    { items: [{ clip_key: "0.000-6.500", action: "accepted" }] },
  );

  assert.match(html, /class="table clip-editor"/);
  assert.match(html, /data-clip-horizontal-scroll/);
  assert.match(html, /data-clip-editor-scroll/);
  assert.match(html, /data-clip-key="0\.000-6\.500"/);
  assert.match(html, /active accepted/);
  assert.match(html, /字幕 &lt;x&gt;/);
});

test("narrow clip editor wraps controls and avoids a sticky action overlay", () => {
  const css = readFileSync(new URL("../web/css/style.css", import.meta.url), "utf8");
  assert.match(css, /\.clip-toolbar\s*\{[^}]*flex-wrap:\s*wrap/s);
  assert.match(css, /container:\s*clip-editor\s*\/\s*inline-size/);
  assert.match(css, /@container\s+clip-editor\s*\(min-width:\s*760px\)/);
  assert.match(css, /\.clip-editor-horizontal-scroll\s*\{[^}]*overflow-x:\s*auto/s);
});

test("top horizontal scrollbar mirrors the clip table and removes listeners", () => {
  const listeners = new Map();
  const element = (selector) => ({
    scrollLeft: 0,
    matches(candidate) { return candidate === selector; },
  });
  const rail = element("[data-clip-horizontal-scroll]");
  const editor = element("[data-clip-editor-scroll]");
  const root = {
    addEventListener(type, listener) { listeners.set(type, listener); },
    removeEventListener(type, listener) {
      if (listeners.get(type) === listener) listeners.delete(type);
    },
    querySelector(selector) {
      return selector === "[data-clip-horizontal-scroll]" ? rail : editor;
    },
  };

  const dispose = bindClipHorizontalScroll(root);
  rail.scrollLeft = 320;
  listeners.get("scroll")({ target: rail });
  assert.equal(editor.scrollLeft, 320);
  editor.scrollLeft = 140;
  listeners.get("scroll")({ target: editor });
  assert.equal(rail.scrollLeft, 140);

  dispose();
  assert.equal(listeners.size, 0);
});

test("collectEditedClips returns backend-ready clips with subtitle overrides", () => {
  const row = {
    querySelector(selector) {
      const elements = {
        '[data-field="start"]': { value: "1.5" },
        '[data-field="end"]': { value: "4" },
        '[data-field="keep"]': { checked: false },
        '[data-field="reason"]': { value: "trimmed" },
        '[data-field="content"]': {
          value: " edited subtitle ",
          dataset: { original: "original subtitle", subtitleOverride: "0" },
        },
      };
      return elements[selector] || null;
    },
  };
  const root = {
    querySelectorAll() {
      return [row];
    },
  };

  assert.deepEqual(collectEditedClipsForTest(root), [
    {
      start: 1.5,
      end: 4,
      keep: false,
      reason: "trimmed",
      transcript_text: "edited subtitle",
      subtitle_text: "edited subtitle",
      subtitle_override: true,
    },
  ]);
});

test("clip toolbar groups edit and selection actions and keeps Save cuts last", () => {
  const html = renderClips({ clips: [{ start: 0, end: 5, keep: true }] }, []);
  // The damaged-range form has its own .clip-toolbar first; the clip actions toolbar is the last one.
  const toolbar = html.slice(html.lastIndexOf('<div class="clip-toolbar">'));

  assert.equal((toolbar.match(/class="clip-toolbar-group" role="group" aria-label="[^"]+"/g) || []).length, 2);
  const order = ["add-clip", "undo-clips", "redo-clips", "clear-clip-selection", "batch-keep-clips", "batch-drop-clips", "batch-delete-clips", "save-cuts"]
    .map((id) => toolbar.indexOf(`id="${id}"`));
  assert.ok(order.every((position, index) => position > 0 && (index === 0 || position > order[index - 1])), "same buttons, same order");
  assert.match(toolbar, /class="button primary clip-toolbar-save" id="save-cuts"/);
  assert.match(toolbar, /class="button compact-button" id="add-clip"/);
});

test("wide review layout keeps the timeline under the preview and gives the clip editor full width", () => {
  const css = readFileSync(new URL("../web/css/style.css", import.meta.url), "utf8");
  const wide = css.slice(css.indexOf("@media (min-width: 1101px)"));

  assert.match(wide, /#job-workspace-review > \.timeline-wrap\s*\{\s*grid-column:\s*1;\s*grid-row:\s*2;/);
  assert.match(wide, /#job-workspace-review > \.detail-grid\.resizable\s*\{\s*display:\s*contents;/);
  assert.match(wide, /#job-workspace-review > \.detail-grid > #clip-workspace\s*\{\s*grid-column:\s*1 \/ -1;/);
});
