// The code of a page is loaded on its first visit. If the user has gone to another page by then, that page stays as it is.
// Run by tests/public/test_late_page_ui.py, or directly: node --test tests/public/test_late_page.mjs
import assert from "node:assert/strict";
import test from "node:test";

const element = () => ({
  innerHTML: "", textContent: "", childElementCount: 0, className: "", style: {}, dataset: {}, classList: { add() {}, remove() {} },
  setAttribute() {}, appendChild() {}, querySelector: () => null, addEventListener() {},
});
const app = element();
globalThis.localStorage = { getItem: () => "en", setItem() {} };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });
globalThis.window = { addEventListener() {}, scrollTo() {}, matchMedia: () => ({ matches: true, addEventListener() {} }) };
globalThis.requestAnimationFrame = (run) => run();
globalThis.location = { hash: "#/" };
globalThis.document = {
  title: "", documentElement: element(), body: element(), createElement: element,
  getElementById: (id) => (id === "app" ? app : null), querySelector: () => null, querySelectorAll: () => [],
};

const { addRoute, lazyView, renderRoute } = await import("../../web/js/router.js");

/** A page whose code arrives when the test says so. Like the real pages, it says "Loading..." and stops if it was left. */
function latePage(name) {
  const page = { opened: 0, closed: 0 };
  const module = new Promise((resolve, reject) => {
    page.arrive = () => resolve({
      async render(_match, { signal }) {
        page.opened += 1;
        app.innerHTML = "Loading...";
        await Promise.resolve();
        if (!signal.aborted) app.innerHTML = name;
        return () => { page.closed += 1; };
      },
    });
    page.fail = () => reject(new Error(`${name} did not load`));
  });
  addRoute(new RegExp(`^/${name}$`), lazyView(() => module, "render"), "nav.home");
  return page;
}

function open(name) {
  location.hash = `#/${name}`;
  return renderRoute({ type: "hashchange" });
}

const here = latePage("here");
here.arrive();

test("a page that arrives late leaves the next page alone, and opens when the user comes back", async () => {
  const late = latePage("late");
  const left = open("late");
  await open("here");
  late.arrive();
  await left;
  assert.equal(app.innerHTML, "here");
  assert.equal(late.opened, 0);

  await open("late");
  assert.deepEqual([app.innerHTML, late.opened, late.closed], ["late", 1, 0]);
  await open("here");
  assert.deepEqual([app.innerHTML, late.closed], ["here", 1]);
});

test("leaving and coming back before the code arrives opens the page once", async () => {
  const late = latePage("twice");
  const first = open("twice");
  await open("here");
  const second = open("twice");
  late.arrive();
  await Promise.all([first, second]);
  assert.deepEqual([app.innerHTML, late.opened], ["twice", 1]);
});

test("a page that cannot be loaded says so only while the user is on it", async () => {
  const { error } = console;
  console.error = () => {};
  try {
    const gone = latePage("gone");
    const left = open("gone");
    await open("here");
    gone.fail();
    await left;
    assert.equal(app.innerHTML, "here");

    const broken = latePage("broken");
    broken.fail();
    await open("broken");
    assert.ok(app.innerHTML.includes("broken did not load") && app.innerHTML.includes("route-reload"));
  } finally {
    console.error = error;
  }
});
