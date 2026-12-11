"""A failing stage marks the job failed, reports it, and keeps the full traceback in job.log."""

from __future__ import annotations

import pytest
from pipeline_support import assert_job_log_released, progress_events, read_json

from video_automation.library_api import library_database_path
from video_automation.stage_runs import StageRunRepository


def explode_while_planning_cuts(*args, **kwargs):
    raise RuntimeError("synthetic cut failure")


def explode_with_a_cause(*args, **kwargs):
    try:
        raise ValueError("root cause from the cut planner")
    except ValueError as exc:
        raise RuntimeError("cut planning gave up") from exc


@pytest.fixture
def failing_cuts(fake_media):
    fake_media.hooks["generate_cuts"] = explode_while_planning_cuts
    return fake_media


def test_failure_updates_and_persists_the_job_state(make_job, run_job, failing_cuts):
    job = make_job()

    result = run_job(job)

    assert result is job, "a stage failure is recorded and returned, not raised"
    assert job.status == "failed"
    assert job.error == "synthetic cut failure"
    saved = read_json(job.state_path)
    assert saved["status"] == "failed"
    assert saved["error"] == "synthetic cut failure"
    assert isinstance(saved["error_advice"], dict)
    assert saved["current_stage"] == "plan_cuts"


def test_failure_stops_the_pipeline_at_the_failing_stage(make_job, run_job, failing_cuts):
    run_job(make_job())

    assert "generate_cuts" in failing_cuts.calls
    for later in ("refine_clip_boundaries", "generate_ass_subtitles", "generate_render_preview"):
        assert later not in failing_cuts.calls, f"{later} ran after plan_cuts failed"


def test_failure_emits_stage_and_pipeline_error_events(make_job, run_job, failing_cuts, capsys):
    job = make_job()

    run_job(job, progress_enabled=True)

    events = progress_events(capsys.readouterr().out)
    names = [event["event"] for event in events]
    assert names[0] == "pipeline:start"
    assert names[-1] == "pipeline:error", "pipeline:error must be the last event of a failed run"
    assert "pipeline:complete" not in names
    stage_error = next(event for event in events if event["event"] == "stage:error")
    assert stage_error["stage"] == "plan_cuts"
    assert stage_error["error"] == "synthetic cut failure"
    pipeline_error = events[-1]
    assert pipeline_error["status"] == "failed"
    assert pipeline_error["error"] == "synthetic cut failure"
    assert pipeline_error["job_dir"] == str(job.job_dir)


def test_failure_keeps_the_full_traceback_in_the_job_log(make_job, run_job, failing_cuts):
    job = make_job()

    run_job(job)

    log = job.log_path.read_text(encoding="utf-8")
    assert "Job failed" in log
    assert "Traceback (most recent call last)" in log
    assert "explode_while_planning_cuts" in log, "the traceback must reach the frame that raised"
    assert "RuntimeError: synthetic cut failure" in log
    assert_job_log_released(job)


def test_failure_keeps_the_exception_chain_in_the_job_log(make_job, run_job, fake_media):
    fake_media.hooks["generate_cuts"] = explode_with_a_cause
    job = make_job()

    run_job(job)

    assert job.error == "cut planning gave up"
    log = job.log_path.read_text(encoding="utf-8")
    assert "ValueError: root cause from the cut planner" in log
    assert "The above exception was the direct cause of the following exception" in log
    assert "RuntimeError: cut planning gave up" in log


def test_failure_is_recorded_in_stage_timings_and_stage_runs(settings, make_job, run_job, failing_cuts):
    job = make_job()

    run_job(job)

    timings = read_json(job.job_dir / "stage_timings.json")
    assert timings["status"] == "failed"
    failed = [stage for stage in timings["stages"] if stage["status"] == "failed"]
    assert [stage["stage"] for stage in failed] == ["plan_cuts"]
    assert failed[0]["error"] == "synthetic cut failure"

    runs = StageRunRepository(library_database_path(settings)).list_for_job(job.job_dir.name)
    assert runs[0]["status"] == "failed"
    assert runs[0]["error"] == "synthetic cut failure"
    stage_status = {stage["stage"]: stage["status"] for stage in runs[0]["stages"]}
    assert stage_status["plan_cuts"] == "failed"
    assert stage_status["transcribe"] == "complete"


def test_invalid_options_fail_the_job_before_any_stage_runs(make_job, run_job, fake_media):
    job = make_job()

    run_job(job, selected_stages=["no_such_stage"])

    assert job.status == "failed"
    assert job.error == "unknown pipeline stage: no_such_stage"
    assert fake_media.calls == []
    assert_job_log_released(job)
