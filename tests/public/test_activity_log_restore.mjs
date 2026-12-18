// The activity dock restored open on its Log tab (a page reload): it renders before the queue and the job list
// arrive, and must start tailing a job once they do instead of staying on "Pick a video to see its log".
// Drives installActivityBar with a minimal fake DOM, fetch and EventSource. Run by
// tests/public/test_activity_log_restore_ui.py, or directly: node --test tests/public/test_activity_log_restore.mjs
import assert from "node:assert/strict";
import test from "node:test";

const storage = new Map([["videoAutomationLanguage", "en"]]);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, String(value)); },
  removeItem(key) { storage.delete(key); },
};
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { language: "en-US", platform: "test" } });

function eventTarget() {
  const listeners = new Map();
  return {
    addEventListener(type, listener) { listeners.set(type, [...(listeners.get(type) || []), listener]); },
    removeEventListener(type, listener) { listeners.set(type, (listeners.get(type) || []).filter((item) => item !== listener)); },
    dispatchEvent(event) { (listeners.get(event.type) || []).forEach((listener) => listener(event)); return true; },
  };
}

const sources = [];
globalThis.window = eventTarget();
globalThis.document = { ...eventTarget(), documentElement: {}, visibilityState: "visible", body: { classList: { toggle() {} } } };
globalThis.location = { hash: "#/" };
globalThis.EventSource = class {
  constructor() { Object.assign(this, eventTarget()); sources.push(this); }
  close() {}
};

const { t } = await import("../../web/js/i18n.js");
const { installActivityBar } = await import("../../web/js/activity-bar.js");

const RUNNING = "20261217-0950-podcast";
const PAGE_JOB = "20261217-0800-tutorial";
const LOG_LINE = "2026-12-17 10:00:00,000 [INFO] tail line\n";

function element() {
  return { ...eventTarget(), hidden: false, innerHTML: "", textContent: "", dataset: {}, scrollTop: 0, scrollHeight: 0 };
}

function selectElement(inner) {
  return {
    innerHTML: inner,
    get options() {
      return [...this.innerHTML.matchAll(/<option value="([^"]*)"\s*(selected)?/g)].map((match) => ({ value: match[1], selected: Boolean(match[2]) }));
    },
    get value() {
      const options = this.options;
      return (options.find((option) => option.selected) || options[0] || { value: "" }).value;
    },
  };
}

/** The Log panel mount: like the DOM, setting innerHTML replaces the select, the text and the meta elements. */
function logMount() {
  let html = "";
  let children = new Map();
  return {
    ...element(),
    get innerHTML() { return html; },
    set innerHTML(value) {
      html = String(value);
      children = new Map();
      const select = /<select data-log-job[^>]*>([\s\S]*?)<\/select>/.exec(html);
      if (select) children.set("[data-log-job]", selectElement(select[1]));
      if (html.includes("data-log-text")) children.set("[data-log-text]", element());
      if (html.includes("data-log-meta")) children.set("[data-log-meta]", element());
    },
    querySelector(selector) { return children.get(selector) || null; },
  };
}

function gate() {
  let open;
  const promise = new Promise((resolve) => { open = resolve; });
  return { promise, open };
}

/**
 * fetch for one dock. The first queue answer waits for `gates.queue`, later queue polls for `gates.later` (held
 * until cleanup, so they cannot pick a job in the meantime), the job list for `gates.jobs`; every job.log answers
 * one line.
 */
function serve({ queue = [], jobs = [] }) {
  const gates = { queue: gate(), later: gate(), jobs: gate() };
  const requests = [];
  const answered = [];
  let queueAnswers = 0;
  globalThis.fetch = async (url) => {
    url = String(url);
    requests.push(url);
    const json = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    if (url.startsWith("/api/v1/queue")) {
      await (queueAnswers++ === 0 ? gates.queue : gates.later).promise;
      answered.push(url);
      return json({ paused: false, items: queue });
    }
    if (url === "/jobs") {
      await gates.jobs.promise;
      return json(jobs);
    }
    if (/^\/jobs\/[^/]+\/log/.test(url)) {
      const size = String(new TextEncoder().encode(LOG_LINE).length);
      return new Response(LOG_LINE, { status: 200, headers: { "X-Log-Start": "0", "X-Log-Size": size, "X-Log-Reset": "1" } });
    }
    return new Response("{}", { status: 404 });
  };
  const openAll = () => Object.values(gates).forEach((item) => item.open());
  return { gates, openAll, requests, answered, logRequests: (job) => requests.filter((url) => url.startsWith(`/jobs/${job}/log`)) };
}

function install() {
  const mounts = {
    "[data-activity-strip]": element(),
    "[data-activity-panel]": element(),
    "[data-activity-queue]": element(),
    "[data-activity-log]": logMount(),
  };
  const dispose = installActivityBar({ innerHTML: "", querySelector: (selector) => mounts[selector] || null });
  const log = mounts["[data-activity-log]"];
  return { dispose, text: () => log.querySelector("[data-log-text]"), select: () => log.querySelector("[data-log-job]") };
}

/** Teardown: release every held answer and let it land (fakes answer at once) before the dock stops its timers. */
async function close(server, dock) {
  server.openAll();
  await new Promise((resolve) => setTimeout(resolve, 100));
  dock.dispose();
}

/** Answer the first queue poll and let the dock apply it, so what follows cannot ride on the queue's sync. */
async function answerQueue(server) {
  server.gates.queue.open();
  await until(() => server.answered.length > 0, "the dock never asked for the queue");
  await new Promise((resolve) => setTimeout(resolve, 50));
}

async function until(check, message, timeout = 5000) {
  const deadline = Date.now() + timeout;
  while (!check()) {
    if (Date.now() > deadline) assert.fail(message);
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

const job = (name, updatedAt) => ({ job_dir: `D:/jobs/${name}`, source_path: `D:/videos/${name}.mp4`, status: "done", updated_at: updatedAt });
const JOBS = [job("older", "2026-12-16T10:00:00"), job("newer", "2026-12-17T09:00:00")];

function restoreLogTab(hash = "#/") {
  storage.set("videoAutomationActivityBar", JSON.stringify({ expanded: true, tab: "log" }));
  location.hash = hash;
}

test("a Log tab restored open starts tailing the running job once the queue loads", async () => {
  restoreLogTab();
  const server = serve({ queue: [{ id: 1, job_name: RUNNING, status: "running" }] });
  const dock = install();
  try {
    assert.equal(dock.text().textContent, t("activity.log_pick"), "nothing to tail before the queue arrives");
    server.gates.queue.open();
    await until(() => server.logRequests(RUNNING).length > 0, "the dock never polled the running job's log");
    await until(() => dock.text().innerHTML.includes("tail line"), "the log lines never rendered");
    assert.equal(dock.select().value, RUNNING);
    assert.ok(dock.select().options.find((option) => option.value === RUNNING)?.selected, "the select marks the tailed job");
  } finally {
    await close(server, dock);
  }
});

test("with an empty queue a restored Log tab tails the newest job once the job list loads", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS });
  const dock = install();
  try {
    await answerQueue(server);
    assert.ok(server.requests.includes("/jobs"), "the dock never asked for the job list");
    assert.equal(dock.text().textContent, t("activity.log_pick"), "an empty queue leaves nothing to tail yet");
    server.gates.jobs.open();
    await until(() => server.logRequests("newer").length > 0, "the job list arrived but the dock never polled the newest job's log");
    await until(() => dock.text().innerHTML.includes("tail line"), "the log lines never rendered");
    assert.equal(server.logRequests("older").length, 0);
  } finally {
    await close(server, dock);
  }
});

test("a restored Log tab also picks a job from the event stream's hello", async () => {
  restoreLogTab();
  const server = serve({});
  const dock = install();
  try {
    await answerQueue(server);
    assert.equal(dock.text().textContent, t("activity.log_pick"));
    sources.at(-1).dispatchEvent({ type: "hello", data: JSON.stringify({ jobs: JOBS }) });
    await until(() => server.logRequests("newer").length > 0, "hello delivered jobs but the dock never polled a log");
  } finally {
    await close(server, dock);
  }
});

test("a job chosen before the queue loads stays chosen", async () => {
  restoreLogTab(`#/jobs/${PAGE_JOB}/1`);
  const server = serve({ queue: [{ id: 1, job_name: RUNNING, status: "running" }] });
  const dock = install();
  try {
    await until(() => server.logRequests(PAGE_JOB).length > 0, "the page's job was not tailed");
    server.gates.queue.open();
    server.gates.jobs.open();
    await until(() => dock.select().options.some((option) => option.value === RUNNING), "the queue's job never reached the select");
    assert.equal(server.logRequests(RUNNING).length, 0, "loading the queue must not switch away from the chosen job");
    assert.equal(dock.select().value, PAGE_JOB);
  } finally {
    await close(server, dock);
    location.hash = "#/";
  }
});
