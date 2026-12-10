"""Which steps a run executes, in what order, and how a stage cleans up after itself."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pipeline_support import PROCESS_OPTIONS, assert_job_log_released, read_json

from video_automation import pipeline_executor
from video_automation.pipeline_context import PipelineContext
from video_automation.task_queue import QueueControlRequested

DEFAULT_RUN = [
    "probe_media",
    "generate_thumbnail",
    "extract_audio_outputs",
    "generate_waveform",
    "transcribe_audio",
    "generate_cuts",
    "refine_clip_boundaries",
    "generate_ass_subtitles",
    "generate_clipped_ass_subtitles",
    "generate_render_preview",
    "generate_platform_export_plan",
    "generate_bgm_mix_plan",
    "generate_webhook_plan",
]


def heartbeat_threads_alive() -> list[str]:
    return [thread.name for thread in threading.enumerate() if "(heartbeat)" in thread.name and thread.is_alive()]


# --- stage selection -----------------------------------------------------------------------------


def test_default_run_executes_the_planning_chain_in_order(make_job, run_job, fake_media):
    job = make_job()

    run_job(job)

    assert fake_media.calls == DEFAULT_RUN
    assert job.status == "needs_review"
    timings = read_json(job.job_dir / "stage_timings.json")
    assert timings["status"] == "complete"
    executed = [stage["stage"] for stage in timings["stages"] if stage["status"] == "complete"]
    assert executed == [
        "probe", "detect_corruption", "extract_audio", "transcribe",
        "plan_cuts", "refine_cuts", "style_subtitles", "plan_render",
    ]


def test_exact_rerun_runs_only_the_selected_stage(make_job, run_job, fake_media):
    job = make_job()

    run_job(
        job,
        force=True,
        selected_stages=["render_final"],
        expand_selected_dependencies=False,
        completion_status="needs_review",
    )

    assert fake_media.calls == ["render_final_video"]
    assert job.status == "needs_review"


def test_expanded_selection_adds_dependencies_but_respects_disabled_flags(make_job, run_job, fake_media):
    job = make_job()

    run_job(job, selected_stages=["plan_cuts"])

    # The selection dependencies of plan_cuts; the integrity scan is not one of them, so
    # extract_audio extracts the audio itself.
    assert fake_media.calls == [
        "probe_media", "generate_thumbnail", "extract_audio_outputs", "generate_waveform",
        "transcribe_audio", "generate_cuts",
    ]
    assert "integrity_output_path" not in fake_media.kwargs["extract_audio_outputs"]


def test_review_only_rerun_refreshes_the_web_preview_itself(make_job, run_job, fake_media):
    # render_review_stage reads stage_selection, which process_job assigns after defining the stage.
    run_job(make_job(), selected_stages=["render_review"], expand_selected_dependencies=False)

    assert fake_media.calls == ["render_review_video"]
    assert fake_media.kwargs["render_review_video"]["refresh_web_preview"] is True


def test_full_review_render_leaves_the_web_preview_to_its_own_stage(make_job, run_job, fake_media):
    job = make_job()

    run_job(job, render_review_enabled=True)

    assert fake_media.kwargs["render_review_video"]["refresh_web_preview"] is False
    assert fake_media.calls[-2:] == ["render_review_video", "render_web_preview"]
    assert fake_media.kwargs["render_web_preview"]["source_path"] == job.job_dir / "review.mp4"


def test_final_render_feeds_the_web_preview_and_finishes_done(make_job, run_job, fake_media):
    job = make_job()
    # Make the final render slow: a web preview that did not wait for it would start meanwhile,
    # since stages without a dependency between them run in parallel.
    final_done = threading.Event()
    preview_saw_final_done: list[bool] = []

    def slow_final_render(*args, **kwargs):
        time.sleep(0.2)
        final_done.set()

    fake_media.hooks["render_final_video"] = slow_final_render
    fake_media.hooks["render_web_preview"] = lambda *args, **kwargs: preview_saw_final_done.append(final_done.is_set())

    run_job(job, render_review_enabled=True, render_final_enabled=True)

    assert preview_saw_final_done == [True], "the web preview must wait for the final render"
    assert fake_media.calls[-3:] == ["render_review_video", "render_final_video", "render_web_preview"]
    assert fake_media.kwargs["render_web_preview"]["source_path"] == job.job_dir / "final.mp4"
    assert job.status == "done"


# --- shared context flags -----------------------------------------------------------------------


@pytest.mark.parametrize("scan_enabled", [True, False])
def test_audio_is_extracted_once_whichever_stage_prepares_it(settings, make_job, fake_media, scan_enabled):
    job = make_job()

    pipeline_executor.process_job(
        replace(settings, source_integrity_scan_enabled=scan_enabled),
        job,
        **{**_options(), "skip_transcribe": True},
    )

    assert fake_media.calls.count("extract_audio_outputs") == 1
    by_scan = "integrity_output_path" in fake_media.kwargs["extract_audio_outputs"]
    assert by_scan is scan_enabled


@pytest.mark.parametrize(
    ("freeze", "scenes", "expected_paths"),
    [
        (True, True, ("freeze.json", "scene.json")),
        (True, False, ("freeze.json", None)),
        (False, True, (None, "scene.json")),
    ],
)
def test_visual_events_are_detected_once(make_job, run_job, fake_media, freeze, scenes, expected_paths):
    captured: list[tuple] = []
    fake_media.hooks["detect_visual_events"] = lambda *args, **kwargs: captured.append(args)
    job = make_job()

    run_job(job, detect_freeze_enabled=freeze, detect_scenes_enabled=scenes)

    assert len(captured) == 1
    freeze_path, scene_path = captured[0][3], captured[0][4]
    assert (freeze_path.name if freeze_path else None, scene_path.name if scene_path else None) == expected_paths


# --- unattended mode ----------------------------------------------------------------------------


class FakeHighlights:
    instances: list[FakeHighlights] = []

    def __init__(self, settings, job_dir, source_path, *, force=False, control_callback=None):
        self.calls: list[str] = []
        FakeHighlights.instances.append(self)

    def evaluate(self):
        self.calls.append("evaluate")

    def plan(self):
        self.calls.append("plan")

    def render(self, *, progress_callback, resource_wait_callback, resource_acquired_callback):
        self.calls.append("render")
        return {"status": "done"}


@pytest.fixture
def unattended(settings, monkeypatch):
    FakeHighlights.instances = []
    monkeypatch.setattr(pipeline_executor, "UnattendedHighlights", FakeHighlights)
    return replace(settings, unattended_highlights_enabled=True)


def test_unattended_mode_runs_its_inputs_then_the_highlight_stages(unattended, make_job, fake_media):
    job = make_job()

    pipeline_executor.process_job(unattended, job, **_options())

    assert fake_media.calls[:4] == ["probe_media", "generate_thumbnail", "extract_audio_outputs", "generate_waveform"]
    # transcribe and detect_silence share one parallel batch, so their relative order is not fixed.
    assert sorted(fake_media.calls[4:]) == ["detect_silence", "transcribe_audio"]
    assert "generate_cuts" not in fake_media.calls
    assert FakeHighlights.instances[-1].calls == ["evaluate", "plan", "render"]
    assert job.status == "done"


@pytest.mark.parametrize(
    ("unattended_on", "overrides", "message"),
    [
        (True, {"skip_transcribe": True}, "Unattended highlights require transcription"),
        (False, {"selected_stages": ["plan_highlights"]}, "Enable unattended_highlights explicitly"),
        (True, {"selected_stages": ["plan_cuts"]}, "cannot be mixed with legacy cut/render stages"),
    ],
)
def test_unattended_mode_rejects_incompatible_options(
    settings, unattended, make_job, fake_media, unattended_on, overrides, message
):
    job = make_job()

    pipeline_executor.process_job(unattended if unattended_on else settings, job, **{**_options(), **overrides})

    assert job.status == "failed"
    assert message in job.error
    assert fake_media.calls == []
    assert_job_log_released(job)


# --- resource cleanup ordering ------------------------------------------------------------------


def test_gpu_wait_acquire_and_progress_reach_the_job_in_order(make_job, run_job, fake_media):
    job = make_job()
    messages: list[str | None] = []

    def render(*args, progress_callback, resource_wait_callback, resource_acquired_callback, **kwargs):
        resource_wait_callback()
        messages.append(job.stage_message)
        resource_acquired_callback()
        messages.append(job.stage_message)
        progress_callback(50)
        messages.append(job.stage_message)

    fake_media.hooks["render_review_video"] = render

    run_job(job, render_review_enabled=True)

    assert messages == [
        "Waiting for GPU to start render review.",
        "GPU available. Starting render review.",
        "render review progress 50.0%.",
    ]


def test_failed_render_stops_its_heartbeat_and_keeps_its_wait_time(make_job, run_job, fake_media):
    def wait_then_fail(*args, resource_wait_callback, **kwargs):
        resource_wait_callback()
        time.sleep(0.05)
        raise RuntimeError("encoder crashed while waiting")

    fake_media.hooks["render_review_video"] = wait_then_fail
    job = make_job()

    run_job(job, render_review_enabled=True)

    assert job.status == "failed"
    assert heartbeat_threads_alive() == []
    entry = next(stage for stage in read_json(job.job_dir / "stage_timings.json")["stages"] if stage["stage"] == "render_review")
    assert entry["status"] == "failed"
    # The stage's finally block recorded its metrics before the scheduler wrote the failed entry.
    assert entry["resource_wait_seconds"] >= 0.04
    assert "execution_seconds" in entry
    assert_job_log_released(job)


MONITORED_STEPS = {"transcribe": "transcribe_audio", "render_review": "render_review_video"}


@pytest.mark.parametrize("outcome", ["returns", "raises", "pauses"])
@pytest.mark.parametrize("stage", sorted(MONITORED_STEPS))
def test_stage_cleanup_stops_the_heartbeat_before_recording_metrics(make_job, run_job, fake_media, monkeypatch, stage, outcome):
    """On every exit of a monitored stage: the heartbeat thread is stopped and joined first, then
    a GPU wait the stage never got out of is closed and counted, then the metrics are recorded, and
    the stage's own result or exception comes out unchanged."""
    recorded: list[tuple[str, list[str], dict]] = []
    original = PipelineContext.record_stage_metrics

    def record_after_checking_threads(self, stage_name, **metrics):
        recorded.append((stage_name, heartbeat_threads_alive(), metrics))
        return original(self, stage_name, **metrics)

    monkeypatch.setattr(PipelineContext, "record_stage_metrics", record_after_checking_threads)
    errors = {"raises": RuntimeError("synthetic stage failure"), "pauses": QueueControlRequested("paused")}

    def wait_for_the_gpu_then_finish(*args, resource_wait_callback, **kwargs):
        resource_wait_callback()  # never acquired: the monitor must close this wait itself
        time.sleep(0.05)
        if outcome in errors:
            raise errors[outcome]

    fake_media.hooks[MONITORED_STEPS[stage]] = wait_for_the_gpu_then_finish
    job = make_job()

    if outcome == "pauses":
        with pytest.raises(QueueControlRequested) as raised:
            run_job(job, render_review_enabled=True, control_callback=lambda: None)
        assert raised.value is errors["pauses"]
        assert job.status == "paused"
    else:
        result = run_job(job, render_review_enabled=True)
        assert result.status == ("failed" if outcome == "raises" else "needs_review")
        if outcome == "raises":
            assert result.error == "synthetic stage failure"

    [(name, alive, metrics)] = [entry for entry in recorded if entry[0] == stage]
    assert name == stage
    assert alive == [], "the heartbeat must be stopped and joined before the metrics are recorded"
    assert metrics["resource_wait_seconds"] >= 0.04
    assert metrics["execution_seconds"] >= 0.0
    timing = next(entry for entry in read_json(job.job_dir / "stage_timings.json")["stages"] if entry["stage"] == stage)
    assert timing["resource_wait_seconds"] == round(metrics["resource_wait_seconds"], 3)
    assert heartbeat_threads_alive() == []


# --- heartbeats ------------------------------------------------------------------------------------
#
# Long stages report progress every 5 seconds while they run. fast_heartbeat shortens that wait to
# 10 ms, for pipeline_executor only, so the beats can be observed in a fraction of a second.


class _FastHeartbeatEvent(threading.Event):
    def wait(self, timeout=None):
        return super().wait(0.01 if timeout == 5 else timeout)


@pytest.fixture
def fast_heartbeat(monkeypatch):
    monkeypatch.setattr(pipeline_executor, "threading", SimpleNamespace(Event=_FastHeartbeatEvent, Thread=threading.Thread))


@pytest.fixture
def stage_updates(monkeypatch):
    """Every (percent, message) the run reports to the job, in order."""
    updates: list[tuple[float | None, str]] = []
    lock = threading.Lock()

    def watch(job):
        original = job.update_stage_progress

        def record(percent, *, message=None, **kwargs):
            with lock:
                updates.append((percent, message))
            return original(percent, message=message, **kwargs)

        monkeypatch.setattr(job, "update_stage_progress", record)
        return updates

    return watch


def heartbeat_messages(updates, marker):
    return [update for update in updates if marker in (update[1] or "")]


def test_render_heartbeat_reports_elapsed_time_and_the_last_progress(make_job, run_job, fake_media, fast_heartbeat, stage_updates):
    job = make_job()
    updates = stage_updates(job)

    def render(*args, progress_callback, **kwargs):
        progress_callback(40)
        time.sleep(0.15)

    fake_media.hooks["render_review_video"] = render

    run_job(job, render_review_enabled=True)

    beats = heartbeat_messages(updates, "running, elapsed")
    assert beats, "the render heartbeat never reported"
    assert beats[0] == (40.0, "render review running, elapsed 0s. Last parsed progress 40.0%.")
    assert heartbeat_threads_alive() == []


def test_heartbeat_is_silent_while_the_stage_waits_for_the_gpu(make_job, run_job, fake_media, fast_heartbeat, stage_updates):
    job = make_job()
    updates = stage_updates(job)
    marks: dict[str, int] = {}

    def render(*args, resource_wait_callback, resource_acquired_callback, **kwargs):
        resource_wait_callback()
        marks["waiting"] = len(updates)
        time.sleep(0.15)
        marks["acquired"] = len(updates)
        resource_acquired_callback()
        time.sleep(0.15)

    fake_media.hooks["render_review_video"] = render

    run_job(job, render_review_enabled=True)

    assert heartbeat_messages(updates[marks["waiting"]:marks["acquired"]], "running, elapsed") == []
    assert heartbeat_messages(updates[marks["acquired"]:], "running, elapsed"), "the heartbeat must resume after the GPU is acquired"


@pytest.mark.parametrize(
    ("minimum_seconds", "expected_percent"),
    [(0.01, 95.0), (0, None)],
    ids=["estimate-exceeded-caps-at-95", "no-estimate-no-percent"],
)
def test_transcription_heartbeat_reports_an_estimated_percent(
    settings, make_job, fake_media, fast_heartbeat, stage_updates, minimum_seconds, expected_percent
):
    # The estimate is max(minimum, duration * multiplier); the multiplier 0 leaves the minimum.
    tuned = replace(settings, whisper_timeout_min_seconds=minimum_seconds, whisper_timeout_multiplier=0.0)
    job = make_job()
    updates = stage_updates(job)
    fake_media.hooks["transcribe_audio"] = lambda *args, **kwargs: time.sleep(0.15)

    pipeline_executor.process_job(tuned, job, **PROCESS_OPTIONS)

    label = pipeline_executor._transcription_backend_label(tuned.whisper_backend)
    beats = heartbeat_messages(updates, "transcribing, elapsed")
    assert beats, "the transcription heartbeat never reported"
    assert beats[-1] == (expected_percent, f"{label} transcribing, elapsed 0s. Percent is estimated.")
    assert job.stage_estimate_seconds == round(minimum_seconds, 2)
    assert heartbeat_threads_alive() == []


@pytest.mark.parametrize(
    ("initial", "failure", "expected"),
    [
        ("queued", None, "needs_review"),
        ("queued", RuntimeError("synthetic"), "failed"),
        ("queued", QueueControlRequested("paused"), "paused"),
        ("done", None, "done"),
    ],
    ids=["success", "failure", "pause", "already-complete"],
)
def test_job_log_closes_only_after_the_final_status_is_saved(make_job, run_job, fake_media, monkeypatch, initial, failure, expected):
    original = pipeline_executor.close_job_logger
    seen: list[str] = []

    def recording_close(logger):
        seen.append(read_json(job.state_path)["status"])
        original(logger)

    monkeypatch.setattr(pipeline_executor, "close_job_logger", recording_close)
    if failure is not None:
        fake_media.fail("generate_cuts", failure)
    job = make_job(status=initial)

    try:
        run_job(job)
    except QueueControlRequested:
        pass

    assert seen == [expected], "the logger must close exactly once, after the final status is persisted"
    assert_job_log_released(job)


def _options() -> dict:
    return dict(PROCESS_OPTIONS)
