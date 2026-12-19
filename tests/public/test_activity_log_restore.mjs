// The activity dock restored open on its Log tab (a page reload): it renders before the queue and the job list
// arrive, and must start tailing a job once they do instead of staying on "Pick a video to see its log". Whatever
// order the answers arrive in, it settles on the running job, else the open page's, else the newest; it never
// overrides the user's choice, and afterwards no refresh switches the job. A log rotated while it is shown starts over.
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

// The dock's 2 s polls (queue and log) fire only when a test calls tick(), so every polling loop can be counted.
const POLL_MS = 2000;
const polls = new Set();
const real = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
globalThis.setTimeout = (callback, ms, ...args) => {
  if (ms !== POLL_MS) return real.setTimeout(callback, ms, ...args);
  const poll = { callback };
  polls.add(poll);
  return poll;
};
globalThis.clearTimeout = (timer) => { if (!polls.delete(timer)) real.clearTimeout(timer); };

const { t } = await import("../../web/js/i18n.js");
const { installActivityBar } = await import("../../web/js/activity-bar.js");

const RUNNING = "20261217-0950-podcast";
const PAGE_JOB = "20261217-0800-tutorial";
const logLine = (text) => `2026-12-17 10:00:00,000 [INFO] ${text}\n`;

/** Like the DOM, setting innerHTML or textContent replaces what the other one set. */
function element() {
  let html = "";
  let text = "";
  return {
    ...eventTarget(),
    hidden: false,
    dataset: {},
    scrollTop: 0,
    scrollHeight: 0,
    get innerHTML() { return html; },
    set innerHTML(value) { html = String(value); text = ""; },
    get textContent() { return text; },
    set textContent(value) { text = String(value); html = ""; },
  };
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
 * fetch for one dock. The first queue answer waits for `gates.queue`, the job list for `gates.jobs`, and a job's log
 * answers for `server.hold[job]` when a test sets one. `server.queue` and `server.jobs` are read when the answer is
 * sent; FAIL answers 500. A job's log is one line naming the job until a test changes `server.logs[job]` (text or
 * bytes); `server.files[job]` names the file, and a rotation changes both. Log requests are answered like the real
 * endpoint does (video_automation/api_routes_base.py, tested by tests/public/test_job_log_tail.py).
 */
const FAIL = Symbol("HTTP 500");
function serve({ queue = [], jobs = [] }) {
  const gates = { queue: gate(), jobs: gate() };
  const requests = [];
  const answered = [];
  const server = { gates, requests, answered, queue, jobs, logs: {}, files: {}, hold: {} };
  const json = (body) => (body === FAIL
    ? new Response('{"error": "boom"}', { status: 500 })
    : new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }));
  globalThis.fetch = async (url) => {
    url = String(url);
    requests.push(url);
    if (url.startsWith("/api/v1/queue")) {
      await gates.queue.promise;
      answered.push(url);
      return json(server.queue === FAIL ? FAIL : { paused: false, items: server.queue });
    }
    if (url === "/jobs") {
      await gates.jobs.promise;
      answered.push(url);
      return json(server.jobs);
    }
    const log = /^\/jobs\/([^/]+)\/log\?(.*)$/.exec(url);
    if (log) {
      const content = server.logs[log[1]] ?? logLine(`tail of ${log[1]}`);
      const bytes = typeof content === "string" ? new TextEncoder().encode(content) : content;
      const file = server.files[log[1]] ?? `${log[1]}.1`;
      const params = new URLSearchParams(log[2]);
      const asked = params.get("offset");
      const reset = asked === null || Number(asked) > bytes.length || (params.has("log_id") && params.get("log_id") !== file);
      const start = reset ? 0 : Number(asked);
      await server.hold[log[1]]?.promise;
      return new Response(bytes.slice(start), {
        status: 200,
        headers: { "X-Log-Id": file, "X-Log-Start": String(start), "X-Log-Size": String(bytes.length), "X-Log-Reset": reset ? "1" : "0" },
      });
    }
    return new Response("{}", { status: 404 });
  };
  server.openAll = () => [...Object.values(gates), ...Object.values(server.hold)].forEach((item) => item.open());
  server.logRequests = (job) => requests.filter((url) => url.startsWith(`/jobs/${job}/log`));
  return server;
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
  return {
    dispose,
    text: () => log.querySelector("[data-log-text]"),
    select: () => log.querySelector("[data-log-job]"),
    choose: (job) => log.dispatchEvent({ type: "change", target: { value: job, matches: (selector) => selector === "[data-log-job]" } }),
  };
}

/** Everything in flight that no gate holds lands within this (fakes answer at once). */
const settle = () => new Promise((resolve) => setTimeout(resolve, 25));

const hello = (jobs) => sources.at(-1).dispatchEvent({ type: "hello", data: JSON.stringify({ jobs }) });

/** Fire the polls that are due, let their answers land, and return the log requests they made. */
async function tick(server) {
  const before = server.requests.length;
  const due = [...polls];
  polls.clear();
  due.forEach((poll) => poll.callback());
  await settle();
  return server.requests.slice(before).filter((url) => url.includes("/log?"));
}

/** The select, the visible text and the only polling loop are all on `name`. */
async function assertTailing(server, dock, name, label = "") {
  assert.equal(dock.select().value, name, `${label}: selected job`);
  assert.equal((dock.text().innerHTML.match(/tail of [\w-]+/g) || []).join(), `tail of ${name}`, `${label}: visible log`);
  const requests = await tick(server);
  assert.equal(requests.length, 1, `${label}: one log request per poll, got ${requests}`);
  assert.ok(requests[0].startsWith(`/jobs/${name}/log?offset=`), `${label}: the poll continues ${name}, got ${requests}`);
}

/** Teardown: release every held answer and let it land (fakes answer at once) before the dock stops its timers. */
async function close(server, dock) {
  server.openAll();
  await settle();
  dock.dispose();
  polls.clear();
  location.hash = "#/";
}

/** Answer the first queue poll and let the dock apply it, so what follows cannot ride on the queue's sync. */
async function answerQueue(server) {
  server.gates.queue.open();
  await until(() => server.answered.some((url) => url.startsWith("/api/v1/queue")), "the dock never asked for the queue");
  await settle();
}

async function answerJobs(server) {
  server.gates.jobs.open();
  await until(() => server.answered.includes("/jobs"), "the dock never asked for the job list");
  await settle();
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
const entry = (name, status, id = 1) => ({ id, job_name: name, status });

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
    await until(() => dock.text().innerHTML.includes("tail of"), "the log lines never rendered");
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
    await until(() => dock.text().innerHTML.includes("tail of"), "the log lines never rendered");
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

test("the running job wins when the job list arrives before the queue", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS, queue: [{ id: 1, job_name: RUNNING, status: "running" }] });
  const dock = install();
  try {
    server.gates.jobs.open();
    await until(() => dock.select().options.some((option) => option.value === "newer"), "the job list never reached the select");
    await answerQueue(server);
    await until(() => dock.select().options.some((option) => option.value === RUNNING), "the queue never reached the select");
    assert.equal(dock.select().value, RUNNING, "the running job is selected");
    assert.ok(server.logRequests(RUNNING).length > 0, "the running job's log is requested");
  } finally {
    await close(server, dock);
  }
});

const ORDERS = [["queue", "jobs"], ["jobs", "queue"], ["hello", "queue", "jobs"], ["hello", "jobs", "queue"], ["queue", "hello", "jobs"]];
for (const { name, queue = [], hash = "#/", expected } of [
  { name: "a running entry beats the newest job", queue: [entry("older", "pending"), entry(RUNNING, "running", 2)], expected: RUNNING },
  { name: "a running entry beats the open job page", queue: [entry(RUNNING, "running")], hash: `#/jobs/${PAGE_JOB}/1`, expected: RUNNING },
  { name: "the open job page beats a waiting entry and the newest job", queue: [entry("older", "pending")], hash: `#/jobs/${PAGE_JOB}/1`, expected: PAGE_JOB },
  { name: "the open job page beats the newest job", hash: `#/jobs/${PAGE_JOB}/1`, expected: PAGE_JOB },
  { name: "the newest job beats a waiting entry", queue: [entry("older", "pending")], expected: "newer" },
  { name: "the newest job is the fallback", expected: "newer" },
]) {
  test(`${name}, in every order of answers, and refreshes keep it`, async () => {
    for (const order of ORDERS) {
      const label = order.join(" > ");
      restoreLogTab(hash);
      const server = serve({ jobs: JOBS, queue });
      const dock = install();
      const deliver = { queue: () => answerQueue(server), jobs: () => answerJobs(server), hello: () => { hello(JOBS); return settle(); } };
      try {
        for (const source of order) await deliver[source]();
        await assertTailing(server, dock, expected, label);

        server.queue = [entry("older", "running", 3)];
        await tick(server);
        hello([...JOBS, job("newest", "2026-12-17T11:00:00")]);
        location.hash = "#/jobs/older/1";
        window.dispatchEvent({ type: "hashchange" });
        await settle();
        assert.ok(dock.select().options.some((option) => option.value === "newest"), `${label}: the refresh reached the dock`);
        await assertTailing(server, dock, expected, `${label}, refreshed`);
      } finally {
        await close(server, dock);
      }
    }
  });
}

for (const { name, choose, chosen } of [
  { name: "picked in the dropdown", chosen: "older", choose: (dock) => dock.choose("older") },
  { name: "opened from another screen", chosen: "older", choose: () => window.dispatchEvent({ type: "va:show-log", detail: { job: "older" } }) },
  { name: "opened by its log button, though the dock already showed it", chosen: "newer", choose: () => document.dispatchEvent({
    type: "click", preventDefault() {}, target: { closest: (selector) => (selector === "[data-open-log]" ? { dataset: { openLog: "newer" } } : null) },
  }) },
]) {
  test(`a log ${name} before the queue arrives stays open`, async () => {
    restoreLogTab(`#/jobs/${PAGE_JOB}/1`);
    if (chosen === "newer") location.hash = "#/";
    const server = serve({ jobs: JOBS, queue: [entry(RUNNING, "running")] });
    const dock = install();
    try {
      await answerJobs(server);
      choose(dock);
      await settle();
      await answerQueue(server);
      assert.ok(dock.select().options.some((option) => option.value === RUNNING), "the queue reached the dock");
      hello(JOBS);
      await assertTailing(server, dock, chosen);
      assert.equal(server.logRequests(RUNNING).length, 0, "the running job's log is never read");
    } finally {
      await close(server, dock);
    }
  });
}

test("a log opened before anything arrives stays open", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS, queue: [entry(RUNNING, "running")] });
  const dock = install();
  try {
    window.dispatchEvent({ type: "va:show-log", detail: { job: "older" } });
    await answerQueue(server);
    await answerJobs(server);
    await assertTailing(server, dock, "older");
  } finally {
    await close(server, dock);
  }
});

test("until the queue answers, the dock follows the job page being opened", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS });
  const dock = install();
  const open = async (hash) => {
    location.hash = hash;
    window.dispatchEvent({ type: "hashchange" });
    await settle();
  };
  try {
    await answerJobs(server);
    await assertTailing(server, dock, "newer", "Home");
    await open("#/jobs/older/1");
    await assertTailing(server, dock, "older", "first job page");
    await open(`#/jobs/${PAGE_JOB}/1`);
    await assertTailing(server, dock, PAGE_JOB, "second job page");
    await open("#/");
    await assertTailing(server, dock, PAGE_JOB, "back on Home");
    await answerQueue(server);
    await open("#/jobs/older/1");
    await assertTailing(server, dock, PAGE_JOB, "after the queue answered");
  } finally {
    await close(server, dock);
  }
});

test("a delayed queue does not hold the newest job's log back", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS });
  const dock = install();
  try {
    await answerJobs(server);
    assert.ok(!server.answered.some((url) => url.startsWith("/api/v1/queue")), "the queue is still outstanding");
    await assertTailing(server, dock, "newer");
  } finally {
    await close(server, dock);
  }
});

for (const order of [["queue", "jobs"], ["jobs", "queue"]]) {
  test(`a failed queue request (${order.join(" > ")}) shows the newest job until the queue answers`, async () => {
    restoreLogTab();
    const server = serve({ jobs: JOBS, queue: FAIL });
    const dock = install();
    try {
      for (const source of order) await (source === "queue" ? answerQueue(server) : answerJobs(server));
      await assertTailing(server, dock, "newer", "queue failed");
      hello([...JOBS, job("newest", "2026-12-17T11:00:00")]);
      await settle();
      await assertTailing(server, dock, "newer", "queue still failing, jobs refreshed");

      server.queue = [entry(RUNNING, "running")];
      await tick(server);
      await assertTailing(server, dock, RUNNING, "first queue answer");
    } finally {
      await close(server, dock);
    }
  });
}

for (const jobs of [[], FAIL]) {
  test(`a waiting entry is the last resort: the job list ${jobs === FAIL ? "failed" : "is empty"}`, async () => {
    restoreLogTab();
    const server = serve({ jobs, queue: [entry("older", "pending")] });
    const dock = install();
    try {
      await answerQueue(server);
      assert.equal(server.logRequests("older").length, 0, "the job list may still have something better");
      assert.equal(dock.text().textContent, t("activity.log_pick"));
      assert.equal(dock.select().value, "", "no job is shown as selected while none is tailed");
      await answerJobs(server);
      await assertTailing(server, dock, "older");
    } finally {
      await close(server, dock);
    }
  });
}

test("the provisional job's late answer neither shows nor keeps polling", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS, queue: [entry(RUNNING, "running")] });
  server.hold.newer = gate();
  const dock = install();
  try {
    await answerJobs(server);
    assert.equal(server.logRequests("newer").length, 1, "the newest job's log is being read");
    await answerQueue(server);
    await assertTailing(server, dock, RUNNING, "before the late answer");
    server.hold.newer.open();
    await settle();
    await assertTailing(server, dock, RUNNING, "after the late answer");
    assert.equal(server.logRequests("newer").length, 1);
  } finally {
    await close(server, dock);
  }
});

/** The visible log, one entry per line (for lines without a timestamp). */
const shownLines = (dock) => [...dock.text().innerHTML.matchAll(/<span class="log-line is-info">([^<]*)<\/span>/g)].map((match) => match[1]);

/** A dock that tails the job `newer`, whose log so far is `content`. */
async function tailing(content) {
  restoreLogTab();
  const server = serve({ jobs: JOBS });
  server.logs.newer = content;
  const dock = install();
  await answerQueue(server);
  await answerJobs(server);
  return { server, dock };
}

function rotate(server, content) {
  server.files.newer = "newer.2";
  server.logs.newer = content;
}

for (const { name, content, lines } of [
  { name: "as large as the old one", content: "new log\n", lines: ["new log"] },
  { name: "larger than the old one", content: "new log\nnext\n", lines: ["new log", "next"] },
  { name: "smaller than the old one", content: "new\n", lines: ["new"] },
  { name: "that is still empty", content: "", lines: [] },
]) {
  test(`a rotated log ${name} replaces the shown text, and later lines show once`, async () => {
    const { server, dock } = await tailing("old log\n");
    try {
      assert.deepEqual(shownLines(dock), ["old log"]);
      rotate(server, content);
      const requests = await tick(server);
      assert.deepEqual(shownLines(dock), lines, "the new log");
      assert.deepEqual(requests, ["/jobs/newer/log?offset=8&log_id=newer.1&tail=65536"]);
      if (!lines.length) assert.equal(dock.text().textContent, t("activity.log_empty"));

      assert.deepEqual(await tick(server), [`/jobs/newer/log?offset=${content.length}&log_id=newer.2&tail=65536`]);
      assert.deepEqual(shownLines(dock), lines, "unchanged");
      server.logs.newer += "后来的行\n";
      for (const poll of ["appended", "unchanged again"]) {
        assert.equal((await tick(server)).length, 1, `${poll}: one polling loop`);
        assert.deepEqual(shownLines(dock), [...lines, "后来的行"], poll);
      }
    } finally {
      await close(server, dock);
    }
  });
}

test("a rotation in the middle of a character leaves nothing of the old log", async () => {
  const { server, dock } = await tailing(new TextEncoder().encode("旧日志\n旧").slice(0, -1));
  try {
    assert.deepEqual(shownLines(dock), ["旧日志"]);
    rotate(server, "新日志\n第二行\n");
    await tick(server);
    assert.deepEqual(shownLines(dock), ["新日志", "第二行"]);
  } finally {
    await close(server, dock);
  }
});

test("each job is polled with its own file, also when the log rotates during a switch", async () => {
  const { server, dock } = await tailing("old log\n");
  try {
    server.hold.newer = gate();
    assert.equal((await tick(server)).length, 1);
    dock.choose("older");
    await settle();
    rotate(server, "new log\n");
    server.hold.newer.open();
    await settle();
    await assertTailing(server, dock, "older", "after the first job's late answer");
    assert.match(server.logRequests("older").at(-1), /&log_id=older\.1&/);

    dock.choose("newer");
    await settle();
    assert.equal(server.logRequests("newer").at(-1), "/jobs/newer/log?tail=65536", "a job chosen again is read afresh");
    assert.deepEqual(shownLines(dock), ["new log"]);
    assert.deepEqual(await tick(server), ["/jobs/newer/log?offset=8&log_id=newer.2&tail=65536"]);
  } finally {
    await close(server, dock);
  }
});

test("a language switch while a rotation is being read shows the new log once", async () => {
  const { server, dock } = await tailing("old log\n");
  try {
    server.hold.newer = gate();
    await tick(server); // reads the old file; its answer arrives after the switch
    rotate(server, "new log\nnext\n");
    window.dispatchEvent({ type: "languagechange" });
    server.hold.newer.open();
    await settle();
    assert.deepEqual(shownLines(dock), ["new log", "next"]);
    assert.deepEqual(await tick(server), ["/jobs/newer/log?offset=13&log_id=newer.2&tail=65536"], "one loop, on the new file");
    assert.deepEqual(shownLines(dock), ["new log", "next"]);
  } finally {
    await close(server, dock);
  }
});

test("a render while a poll is in flight neither repeats its lines nor starts a second polling loop", async () => {
  restoreLogTab();
  const server = serve({ jobs: JOBS });
  const dock = install();
  try {
    await answerQueue(server);
    await answerJobs(server);
    await assertTailing(server, dock, "newer");
    server.logs.newer = logLine("tail of newer") + logLine("appended 中文");
    server.hold.newer = gate();
    await tick(server);
    window.dispatchEvent({ type: "languagechange" });
    window.dispatchEvent({ type: "languagechange" });
    server.hold.newer.open();
    await settle();
    assert.equal(dock.text().innerHTML.match(/appended 中文/g)?.length, 1, "the new line shows once");
    await assertTailing(server, dock, "newer");
  } finally {
    await close(server, dock);
  }
});
