"""Which steps a run executes, in what order, and how a stage cleans up after itself."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest
from pipeline_support import PROCESS_OPTIONS, assert_job_log_released, read_json

from video_automation import pipeline_executor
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

    run_job(job, render_review_enabled=True, render_final_enabled=True)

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
