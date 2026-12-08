"""process_job must release job.log on every exit path.

An unclosed RotatingFileHandler keeps job.log open; on Windows the job folder then cannot be
deleted. The early return for already-completed jobs used to skip the closing ``finally``.
"""

from __future__ import annotations

import shutil

import pytest
from pipeline_support import assert_job_log_released, progress_events

from video_automation.task_queue import QueueControlRequested


@pytest.mark.parametrize("status", ["done", "needs_review"])
def test_completed_job_early_return_releases_the_log(make_job, run_job, fake_media, status):
    job = make_job(status=status)

    result = run_job(job)

    assert result is job
    assert job.status == status
    assert fake_media.calls == [], "an already-completed job must not run any stage"
    assert "Skipping completed job" in job.log_path.read_text(encoding="utf-8")
    assert_job_log_released(job)
    # The user-visible symptom: deleting the finished job's folder must work right away.
    shutil.rmtree(job.job_dir)
    assert not job.job_dir.exists()


def test_completed_job_early_return_still_reports_the_skip(make_job, run_job, capsys):
    job = make_job(status="done")

    run_job(job, progress_enabled=True)

    events = progress_events(capsys.readouterr().out)
    assert [event["event"] for event in events] == ["pipeline:skip"]
    assert events[0]["reason"] == "already_complete"
    assert events[0]["status"] == "done"
    assert_job_log_released(job)


def test_status_reset_failure_releases_the_log_and_still_propagates(make_job, run_job, fake_media, monkeypatch):
    job = make_job(status="failed")

    def broken_set_status(status: str) -> None:
        raise OSError("job.json could not be written")

    monkeypatch.setattr(job, "set_status", broken_set_status)

    # The reset happens before the pipeline's error handling, so the error reaches the caller unchanged.
    with pytest.raises(OSError, match="could not be written"):
        run_job(job)

    assert fake_media.calls == []
    assert_job_log_released(job)


def test_successful_run_releases_the_log(make_job, run_job):
    job = make_job()

    run_job(job)

    assert job.status == "needs_review"
    assert_job_log_released(job)


def test_failed_run_releases_the_log(make_job, run_job, fake_media):
    fake_media.fail("generate_cuts", RuntimeError("synthetic cut failure"))
    job = make_job()

    run_job(job)

    assert job.status == "failed"
    assert_job_log_released(job)


@pytest.mark.parametrize("action", ["paused", "canceled"])
def test_controlled_stop_releases_the_log(make_job, run_job, fake_media, action):
    fake_media.fail("generate_cuts", QueueControlRequested(action))
    job = make_job()

    with pytest.raises(QueueControlRequested):
        run_job(job)

    assert job.status == action
    assert_job_log_released(job)


def test_rerun_of_a_previously_failed_job_resets_it_and_releases_the_log(make_job, run_job):
    job = make_job(status="failed")

    run_job(job)

    assert job.status == "needs_review"
    assert_job_log_released(job)
