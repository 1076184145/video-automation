import assert from "node:assert/strict";
import test from "node:test";

globalThis.localStorage = {
  getItem() {
    return "zh";
  },
  setItem() {},
};

Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: { language: "zh-CN", platform: "test" },
});

globalThis.window = {
  addEventListener() {},
};

const { deleteJobErrorMessageForTest, mergeJobSnapshotsForTest, renderDashboardJobsForTest, withoutDeletedJobsForTest } = await import("../web/js/dashboard.js");

const jobs = [
  {
    job_dir: "D:/jobs/done-job",
    source_path: "D:/videos/done.mp4",
    status: "done",
    created_at: "2026-06-01T10:00:00Z",
    updated_at: "2026-06-01T11:00:00Z",
    files: [],
  },
  {
    job_dir: "D:/jobs/review-job",
    source_path: "D:/videos/review.mp4",
    status: "needs_review",
    created_at: "2026-06-02T10:00:00Z",
    updated_at: "2026-06-02T11:00:00Z",
    files: [],
  },
  {
    job_dir: "D:/jobs/failed-job",
    source_path: "D:/videos/failed.mp4",
    status: "failed",
    created_at: "2026-06-03T10:00:00Z",
    updated_at: "2026-06-03T11:00:00Z",
    files: [],
  },
];

test("dashboard defaults to actionable work and collapses completed history", () => {
  const html = renderDashboardJobsForTest(jobs);

  assert.match(html, /class="dashboard-actionable"/);
  assert.match(html, /待你审核/);
  assert.match(html, /review\.mp4/);
  assert.match(html, /failed\.mp4/);
  assert.match(html, /<details class="dashboard-history">/);
  assert.match(html, /done\.mp4/);
});

test("dashboard status filters keep a flat focused result list", () => {
  const html = renderDashboardJobsForTest(jobs, { filter: "done" });

  assert.match(html, /done\.mp4/);
  assert.doesNotMatch(html, /review\.mp4/);
  assert.doesNotMatch(html, /dashboard-history/);
});

test("dashboard cards use creator actions instead of raw pipeline status codes", () => {
  const html = renderDashboardJobsForTest(jobs);

  assert.match(html, /去审核/);
  assert.match(html, /查看并修复/);
  assert.match(html, /查看成片/);
  assert.doesNotMatch(html, /当前阶段/);
  assert.doesNotMatch(html, />needs_review</);
});

test("dashboard renders delete controls for completed and failed jobs", () => {
  const html = renderDashboardJobsForTest(jobs);

  assert.match(html, /data-delete-job="done-job"/);
  assert.doesNotMatch(html, /data-delete-job="review-job"/);
  assert.match(html, /data-delete-job="failed-job"/);
  assert.match(html, /aria-label="删除任务"/);
});

test("deleted jobs stay hidden from stale polling and event snapshots", () => {
  const visible = withoutDeletedJobsForTest(jobs, new Set(["done-job"]));

  assert.deepEqual(visible.map((job) => job.job_dir), ["D:/jobs/review-job", "D:/jobs/failed-job"]);
});

test("delete errors explain locked files and disconnected service in Chinese", () => {
  assert.equal(
    deleteJobErrorMessageForTest({ payload: { code: "job_files_in_use" } }),
    "任务文件仍被后台进程或播放器占用，请关闭预览后重试。",
  );
  assert.equal(
    deleteJobErrorMessageForTest({ message: "Failed to fetch" }),
    "无法连接后台，任务未删除。请确认项目仍在运行后重试。",
  );
});

test("dashboard empty actionable state still exposes completed history", () => {
  const html = renderDashboardJobsForTest([jobs[0]]);

  assert.match(html, /当前没有待处理任务/);
  assert.match(html, /dashboard-history/);
  assert.match(html, /done\.mp4/);
});

test("dashboard groups jobs from the same batch behind one summary", () => {
  const batchedJobs = [
    {
      ...jobs[1],
      job_dir: "D:/jobs/batch-review",
      source_path: "D:/videos/batch-review.mp4",
      batch_id: "batch-20260612-demo",
      batch_index: 1,
      batch_size: 2,
    },
    {
      ...jobs[2],
      job_dir: "D:/jobs/batch-failed",
      source_path: "D:/videos/batch-failed.mp4",
      batch_id: "batch-20260612-demo",
      batch_index: 2,
      batch_size: 2,
    },
  ];

  const html = renderDashboardJobsForTest(batchedJobs);

  assert.match(html, /<details class="dashboard-batch"/);
  assert.match(html, /批量任务/);
  assert.match(html, /2 个视频/);
  assert.match(html, /batch-review\.mp4/);
  assert.match(html, /batch-failed\.mp4/);
});

test("dashboard batch ordering accepts a zero-based first index", () => {
  const html = renderDashboardJobsForTest([
    {
      ...jobs[1],
      job_dir: "D:/jobs/batch-one",
      source_path: "D:/videos/one.mp4",
      batch_id: "batch-zero-based",
      batch_index: 1,
      batch_size: 2,
    },
    {
      ...jobs[2],
      job_dir: "D:/jobs/batch-zero",
      source_path: "D:/videos/zero.mp4",
      batch_id: "batch-zero-based",
      batch_index: 0,
      batch_size: 2,
    },
  ]);

  assert.ok(html.indexOf("zero.mp4") < html.indexOf("one.mp4"));
});

test("dashboard reconciliation preserves newer SSE state over a stale snapshot", () => {
  const current = [{ ...jobs[1], state_version: 9, status: "done" }];
  const stale = [{ ...jobs[1], state_version: 8, status: "processing" }];

  assert.equal(mergeJobSnapshotsForTest(current, stale)[0].status, "done");
  assert.equal(mergeJobSnapshotsForTest(current, [{ ...stale[0], state_version: 0 }])[0].status, "done");
});

test("dashboard reconciliation can retain an SSE-only job while an older poll resolves", () => {
  const current = [jobs[0], { ...jobs[1], state_version: 3 }];
  const merged = mergeJobSnapshotsForTest(current, [jobs[0]], { preserveMissing: true });

  assert.deepEqual(new Set(merged.map((job) => job.job_dir)), new Set([jobs[0].job_dir, jobs[1].job_dir]));
});

test("dashboard leaves singleton batch metadata as a normal job card", () => {
  const html = renderDashboardJobsForTest([
    {
      ...jobs[1],
      batch_id: "batch-single",
      batch_index: 1,
      batch_size: 1,
    },
  ]);

  assert.doesNotMatch(html, /dashboard-batch/);
  assert.match(html, /review\.mp4/);
});

test("review inbox separates processing work and shows project context", () => {
  const html = renderDashboardJobsForTest([
    jobs[1],
    {
      ...jobs[1],
      job_dir: "D:/jobs/processing-job",
      source_path: "D:/videos/processing.mp4",
      status: "transcribing",
      project_id: "project-one",
      stage_progress: 42,
    },
    jobs[0],
  ], {
    projects: [{ id: "project-one", name: "每周直播精选" }],
  });

  assert.match(html, /class="dashboard-processing"/);
  assert.match(html, /processing\.mp4/);
  assert.match(html, /每周直播精选/);
  assert.match(html, /最近完成/);
});

test("first-run empty state says what the product does and starts with import", () => {
  const html = renderDashboardJobsForTest([]);

  assert.match(html, /把本地长录播整理成可审核的短视频/);
  assert.match(html, /不需要 API Key/);
  assert.match(html, /不会修改原视频/);
  const steps = html.slice(html.indexOf("onboarding-steps"), html.indexOf("</div>", html.indexOf("onboarding-steps")));
  assert.ok(steps.indexOf("拖入录播") < steps.indexOf("抖音"), "import comes before choosing a profile");
  assert.ok(!steps.includes('href="#/health"'), "environment repair is no longer step one");
  assert.match(html, /class="onboarding-health-link" href="#\/health"/);
});

test("finished jobs with a final video are surfaced as ready to post while history stays collapsed", () => {
  const finished = (index, files) => ({
    job_dir: `D:/jobs/finished-${index}`,
    source_path: `D:/videos/finished-${index}.mp4`,
    status: "done",
    created_at: `2026-06-0${index}T10:00:00Z`,
    updated_at: `2026-06-0${index}T11:00:00Z`,
    files,
  });
  const withFinal = [{ name: "final.mp4" }];
  const html = renderDashboardJobsForTest([
    finished(1, withFinal), finished(2, withFinal), finished(3, withFinal), finished(4, withFinal), finished(5, []),
  ]);

  const ready = html.slice(html.indexOf('class="dashboard-ready"'), html.indexOf("dashboard-history"));
  assert.match(ready, /可以发布/);
  assert.match(ready, /finished-4\.mp4/);
  assert.match(ready, /finished-2\.mp4/);
  assert.doesNotMatch(ready, /finished-1\.mp4/, "only the three most recent finished videos are surfaced");
  assert.doesNotMatch(ready, /finished-5\.mp4/, "jobs without final.mp4 are not called ready to post");
  assert.match(html, /<details class="dashboard-history">/);
  assert.match(html, /finished-5\.mp4/);
});

test("no ready-to-post section is rendered when no finished job has a final video", () => {
  const html = renderDashboardJobsForTest(jobs);

  assert.doesNotMatch(html, /dashboard-ready/);
});
