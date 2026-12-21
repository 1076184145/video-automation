"""A failed queue item keeps its traceback.

The queue stores only the error message. process_job writes its traceback to job.log, but managed
commands (covers, metadata, highlights, exports, ...) have no job log, so QueueService.run_once logs
the failure. The isolated queue worker configures no logging, and the supervisor sends its stderr to
logs/queue_worker.log, so the record must reach stderr without any logging setup.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import textwrap
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from video_automation import api
from video_automation.api_job_utils import job_runtime_state
from video_automation.library_api import queue_repository_for
from video_automation.task_queue import QueueControlRequested, QueueRepository, QueueService

QUEUE_LOGGER = "video_automation.task_queue"
ROOT = Path(__file__).resolve().parents[2]


def explode_in_the_executor(item):
    raise ValueError("synthetic executor failure")


def error_records(caplog):
    return [record for record in caplog.records if record.name == QUEUE_LOGGER and record.levelno >= logging.ERROR]


def test_a_failed_item_logs_its_traceback(tmp_path, caplog):
    repository = QueueRepository(tmp_path / "queue.sqlite3")
    item = repository.enqueue("job-a", {})

    with caplog.at_level(logging.ERROR, logger=QUEUE_LOGGER):
        assert QueueService(repository, explode_in_the_executor).run_once() is True

    stored = repository.get(item["id"])
    assert stored["status"] == "failed"
    assert stored["error"] == "synthetic executor failure"
    [record] = error_records(caplog)
    assert item["id"] in record.getMessage()
    assert record.exc_info is not None and record.exc_info[0] is ValueError
    assert "explode_in_the_executor" in caplog.text


@pytest.mark.parametrize("action", ["paused", "canceled"])
def test_a_control_request_is_not_logged_as_an_error(tmp_path, caplog, action):
    repository = QueueRepository(tmp_path / "queue.sqlite3")
    item = repository.enqueue("job-a", {})

    def stop(_item):
        raise QueueControlRequested(action)

    with caplog.at_level(logging.DEBUG, logger=QUEUE_LOGGER):
        QueueService(repository, stop).run_once()

    assert repository.get(item["id"])["status"] == action
    assert error_records(caplog) == []


def test_a_failed_managed_command_logs_its_traceback(settings, make_job, monkeypatch, caplog):
    settings = replace(settings, min_free_disk_bytes=0)
    job = make_job()
    repository = queue_repository_for(settings)
    item = repository.enqueue(job.job_dir.name, {"_command": "generate_covers", "_command_payload": {"title": "T"}})

    def explode_while_generating_covers(*args, **kwargs):
        raise RuntimeError("synthetic cover provider failure")

    monkeypatch.setattr(api, "generate_cover_candidates", explode_while_generating_covers)

    with caplog.at_level(logging.ERROR, logger=QUEUE_LOGGER):
        QueueService(repository, partial(api._execute_queue_item, settings)).run_once()

    assert repository.get(item["id"])["status"] == "failed"
    assert not job.log_path.exists(), "managed commands write no job.log, so the queue log is the only record"
    [record] = error_records(caplog)
    assert job.job_dir.name in record.getMessage()
    assert "explode_while_generating_covers" in caplog.text


@pytest.mark.parametrize("fails", [True, False])
def test_the_job_says_why_its_last_command_failed(settings, make_job, monkeypatch, fails):
    """A failed command leaves the job as it was (here: waiting for review), so its page showed nothing; the reason was
    only in the queue. The job's runtime state now carries it."""
    settings = replace(settings, min_free_disk_bytes=0)
    job = make_job(status="needs_review")
    repository = queue_repository_for(settings)
    repository.enqueue(job.job_dir.name, {"_command": "generate_covers", "_command_payload": {"title": "T"}})

    def generate(*args, **kwargs):
        if fails:
            raise RuntimeError("The video file is damaged or incomplete. Render it again.")

    monkeypatch.setattr(api, "generate_cover_candidates", generate)
    QueueService(repository, partial(api._execute_queue_item, settings)).run_once()

    queue = job_runtime_state(job.status, repository.get_by_job(job.job_dir.name), [])["queue"]
    expected = ("failed", "The video file is damaged or incomplete. Render it again.") if fails else ("completed", "")
    assert (queue["status"], queue["command"], queue["error"]) == (expected[0], "generate_covers", expected[1])
    assert "path" not in queue and "payload" not in queue


def test_a_failed_run_is_not_called_a_command(tmp_path):
    repository = QueueRepository(tmp_path / "queue.sqlite3")
    repository.enqueue("job-a", {"path": "D:/videos/talk.mp4", "profile": "douyin"})
    QueueService(repository, explode_in_the_executor).run_once()

    queue = job_runtime_state("failed", repository.get_by_job("job-a"), [])["queue"]
    assert (queue["status"], queue["command"], queue["error"]) == ("failed", "", "synthetic executor failure")


def test_the_traceback_lands_in_the_worker_log_file(tmp_path):
    # The queue worker process (queue_worker.run_queue_worker) never configures logging, and the
    # supervisor (QueueWorkerProcess._spawn_locked) starts it with stdout on logs/queue_worker.log
    # opened "ab" and stderr=STDOUT. The child here is started the same way.
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[1])
        from video_automation.task_queue import QueueRepository, QueueService

        def explode_in_the_worker_process(item):
            raise ValueError("synthetic worker failure")

        repository = QueueRepository(Path(sys.argv[2]))
        repository.enqueue("job-a", {})
        QueueService(repository, explode_in_the_worker_process).run_once()
        """
    )
    log_path = tmp_path / "logs" / "queue_worker.log"
    log_path.parent.mkdir()
    with log_path.open("ab") as log_handle:
        subprocess.run(
            [sys.executable, "-I", "-c", script, str(ROOT), str(tmp_path / "queue.sqlite3")],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=True,
        )

    log = log_path.read_text(encoding="utf-8")
    assert "(job-a) failed" in log
    assert "Traceback (most recent call last)" in log
    assert "explode_in_the_worker_process" in log
    assert "ValueError: synthetic worker failure" in log
