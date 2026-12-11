"""Pause and cancel requests (QueueControlRequested) must propagate and never turn into failures.

QueueControlRequested subclasses RuntimeError, so any broad ``except Exception`` on the way up would
swallow a pause as a job failure. These tests pin the contract at the process_job and queue levels.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from functools import partial

import pytest
from pipeline_support import assert_job_log_released, progress_events, read_json

from video_automation import api
from video_automation.library_api import library_database_path, queue_repository_for
from video_automation.stage_runs import StageRunRepository
from video_automation.task_queue import QueueControlRequested, QueueService

ACTIONS = ["paused", "canceled"]


def heartbeat_threads_alive() -> list[str]:
    return [thread.name for thread in threading.enumerate() if "(heartbeat)" in thread.name and thread.is_alive()]


@pytest.mark.parametrize("action", ACTIONS)
def test_request_before_the_first_stage_stops_without_running_anything(settings, make_job, run_job, fake_media, action):
    job = make_job()

    with pytest.raises(QueueControlRequested) as raised:
        run_job(job, control_callback=lambda: action)

    assert raised.value.action == action
    assert fake_media.calls == []
    assert job.status == action
    assert job.error is None
    assert read_json(job.state_path)["status"] == action
    runs = StageRunRepository(library_database_path(settings)).list_for_job(job.job_dir.name)
    assert runs[0]["status"] == action
    assert_job_log_released(job)


@pytest.mark.parametrize("action", ACTIONS)
def test_request_during_a_stage_stops_at_the_next_stage_boundary(make_job, run_job, fake_media, action):
    requested: list[str] = []
    fake_media.hooks["generate_cuts"] = lambda *args, **kwargs: requested.append(action)
    job = make_job()

    with pytest.raises(QueueControlRequested) as raised:
        run_job(job, control_callback=lambda: requested[-1] if requested else None)

    assert raised.value.action == action
    assert "generate_cuts" in fake_media.calls
    assert "refine_clip_boundaries" not in fake_media.calls
    assert job.status == action
    assert_job_log_released(job)


@pytest.mark.parametrize("action", ACTIONS)
def test_signal_raised_inside_a_stage_is_not_recorded_as_a_failure(make_job, run_job, fake_media, capsys, action):
    fake_media.fail("transcribe_audio", QueueControlRequested(action))
    job = make_job()

    with pytest.raises(QueueControlRequested) as raised:
        run_job(job, progress_enabled=True)

    assert raised.value.action == action
    assert job.status == action
    assert job.error is None
    names = [event["event"] for event in progress_events(capsys.readouterr().out)]
    assert "stage:control" in names
    assert "pipeline:error" not in names and "stage:error" not in names
    timings = read_json(job.job_dir / "stage_timings.json")
    assert timings["status"] == action
    assert heartbeat_threads_alive() == [], "the transcription heartbeat must stop when the stage is interrupted"
    assert_job_log_released(job)


@pytest.mark.parametrize("action", ACTIONS)
def test_signal_from_a_render_stage_propagates(make_job, run_job, fake_media, action):
    fake_media.fail("render_review_video", QueueControlRequested(action))
    job = make_job()

    with pytest.raises(QueueControlRequested):
        run_job(job, render_review_enabled=True)

    assert job.status == action
    assert "render_web_preview" not in fake_media.calls
    assert heartbeat_threads_alive() == []


# --- parallel batches -----------------------------------------------------------------------------
#
# transcribe (stage 4) and detect_silence (stage 5) both wait only for extract_audio, so they run in
# the same parallel batch. Each test checks that both started before it checks the outcome.


def explode_while_transcribing(*args, **kwargs):
    raise RuntimeError("synthetic transcription failure")


@pytest.mark.parametrize("action", ACTIONS)
def test_a_signal_in_a_batch_wins_over_a_sibling_failure(make_job, run_job, fake_media, capsys, action):
    fake_media.hooks["transcribe_audio"] = explode_while_transcribing
    fake_media.fail("detect_silence", QueueControlRequested(action))
    job = make_job()

    with pytest.raises(QueueControlRequested) as raised:
        run_job(job, detect_silence_enabled=True, progress_enabled=True, control_callback=lambda: None)

    assert {"transcribe_audio", "detect_silence"} <= set(fake_media.calls)
    assert raised.value.action == action
    assert job.status == action
    assert job.error is None
    assert read_json(job.state_path)["status"] == action
    assert "generate_cuts" not in fake_media.calls
    # The sibling's failure is still recorded where a failed stage always is.
    events = progress_events(capsys.readouterr().out)
    assert [event["stage"] for event in events if event["event"] == "stage:error"] == ["transcribe"]
    assert "pipeline:error" not in [event["event"] for event in events]
    timings = read_json(job.job_dir / "stage_timings.json")
    assert timings["status"] == action
    by_stage = {timing["stage"]: timing for timing in timings["stages"]}
    assert by_stage["transcribe"]["status"] == "failed"
    assert by_stage["transcribe"]["error"] == "synthetic transcription failure"
    assert by_stage["detect_silence"]["status"] == action
    log = job.log_path.read_text(encoding="utf-8")
    assert f"A parallel stage failed while the job was being {action}" in log
    assert "explode_while_transcribing" in log, "the sibling's traceback must reach job.log"
    assert_job_log_released(job)


@pytest.mark.parametrize(("transcribe_action", "silence_action"), [("paused", "canceled"), ("canceled", "paused")])
def test_a_cancel_wins_over_a_pause_in_the_same_batch(make_job, run_job, fake_media, transcribe_action, silence_action):
    fake_media.fail("transcribe_audio", QueueControlRequested(transcribe_action))
    fake_media.fail("detect_silence", QueueControlRequested(silence_action))
    job = make_job()

    with pytest.raises(QueueControlRequested) as raised:
        run_job(job, detect_silence_enabled=True, control_callback=lambda: None)

    assert {"transcribe_audio", "detect_silence"} <= set(fake_media.calls)
    assert raised.value.action == "canceled"
    assert job.status == "canceled"


def test_a_failure_alone_in_a_batch_still_fails_the_job(make_job, run_job, fake_media):
    fake_media.fail("transcribe_audio", RuntimeError("synthetic transcription failure"))
    job = make_job()

    result = run_job(job, detect_silence_enabled=True, control_callback=lambda: None)

    assert {"transcribe_audio", "detect_silence"} <= set(fake_media.calls)
    assert result.status == "failed"
    assert result.error == "synthetic transcription failure"


# --- through the persistent queue ---------------------------------------------------------------


@pytest.fixture
def queue(settings, fake_media):
    settings = replace(settings, min_free_disk_bytes=0)
    repository = queue_repository_for(settings)
    service = QueueService(repository, partial(api._execute_queue_item, settings))
    return settings, repository, service


@pytest.mark.parametrize("action", ACTIONS)
def test_queue_acknowledges_a_control_request_instead_of_failing(queue, make_job, fake_media, action):
    settings, repository, service = queue
    job = make_job()
    item = repository.enqueue(job.job_dir.name, {})
    request = repository.pause if action == "paused" else repository.cancel
    fake_media.hooks["generate_cuts"] = lambda *args, **kwargs: request(item["id"])

    assert service.run_once() is True

    stored = repository.get(item["id"])
    assert stored["status"] == action
    assert not stored.get("error")
    saved = read_json(job.state_path)
    assert saved["status"] == action
    assert saved["error"] is None
    assert "refine_clip_boundaries" not in fake_media.calls


@pytest.mark.parametrize("action", ACTIONS)
def test_queue_and_job_agree_when_a_sibling_fails_during_a_control_request(queue, make_job, fake_media, action):
    settings, repository, service = queue
    job = make_job()
    item = repository.enqueue(job.job_dir.name, {"detect_silence": True})
    request = repository.pause if action == "paused" else repository.cancel
    # The transcribe stage checks the queue before it calls transcribe_audio. Request only once it
    # is past that check, or it would see the request and stop instead of failing.
    transcribing = threading.Event()

    def start_then_explode(*args, **kwargs):
        transcribing.set()
        explode_while_transcribing()

    def request_then_stop(*args, **kwargs):
        assert transcribing.wait(10), "transcribe never started; it must share detect_silence's batch"
        request(item["id"])
        raise QueueControlRequested(action)

    fake_media.hooks["transcribe_audio"] = start_then_explode
    fake_media.hooks["detect_silence"] = request_then_stop

    assert service.run_once() is True

    assert {"transcribe_audio", "detect_silence"} <= set(fake_media.calls)
    assert repository.get(item["id"])["status"] == action
    assert read_json(job.state_path)["status"] == action


def test_queue_records_a_real_failure_as_failed(queue, make_job, fake_media):
    settings, repository, service = queue
    job = make_job()
    item = repository.enqueue(job.job_dir.name, {})
    fake_media.fail("generate_cuts", RuntimeError("synthetic cut failure"))

    assert service.run_once() is True

    stored = repository.get(item["id"])
    assert stored["status"] == "failed"
    assert stored["error"] == "synthetic cut failure"
    assert read_json(job.state_path)["status"] == "failed"


def test_queue_completes_a_clean_run(queue, make_job):
    settings, repository, service = queue
    job = make_job()
    item = repository.enqueue(job.job_dir.name, {})

    assert service.run_once() is True

    assert repository.get(item["id"])["status"] == "completed"
    assert read_json(job.state_path)["status"] == "needs_review"
