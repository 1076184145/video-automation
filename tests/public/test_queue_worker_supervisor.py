"""The queue worker supervisor records why a restart failed.

QueueWorkerProcess restarts a crashed queue worker and opens a circuit after repeated rapid
restarts. A restart that cannot even start the process must leave its traceback in
logs/queue_worker.log, and so must the circuit opening that follows. Otherwise the status shows
circuit_open with no cause.
"""

from __future__ import annotations

import errno
import threading
import time
from dataclasses import replace

import pytest

from video_automation import queue_worker
from video_automation.queue_worker import QueueWorkerProcess


class FakeWorker:
    """A launched worker the test can crash."""

    # Second layer only: process control is replaced by the isolate_process_control fixture.
    # Should that ever be bypassed, terminate_process_tree ignores pid 0.
    pid = 0

    def __init__(self) -> None:
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9

    def terminate(self) -> None:
        self.returncode = 0


@pytest.fixture(autouse=True)
def isolate_process_control(monkeypatch):
    """The supervisor kills the process tree of a crashed worker and puts new workers in a
    kill-on-close job. Here both only ever see FakeWorkers and never reach the OS."""
    stopped: list[FakeWorker] = []

    def stop_fake_only(process, **_kwargs):
        assert isinstance(process, FakeWorker), f"terminate_process_tree reached a real process: {process!r}"
        stopped.append(process)
        if process.poll() is None:
            process.kill()

    def attach_fake_only(process):
        assert isinstance(process, FakeWorker), f"attach_process_tree reached a real process: {process!r}"
        return False

    monkeypatch.setattr(queue_worker, "terminate_process_tree", stop_fake_only)
    monkeypatch.setattr(queue_worker, "attach_process_tree", attach_fake_only)
    return stopped


def missing_worker_executable() -> None:
    raise FileNotFoundError("synthetic: the queue worker executable is missing")


def test_a_failed_restart_and_the_circuit_opening_are_logged(settings, isolate_process_control):
    first = FakeWorker()
    launches: list[tuple] = []

    def launch(*args, **kwargs):
        launches.append(args)
        if len(launches) == 1:
            return first
        return missing_worker_executable()

    supervisor = QueueWorkerProcess(settings, max_rapid_restarts=1, process_factory=launch)
    try:
        supervisor.start()
        first.returncode = 1
        deadline = time.monotonic() + 15
        while not supervisor.circuit_open and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        supervisor.stop()

    assert supervisor.circuit_open
    assert len(launches) == 2, "one start and one failed restart"
    assert supervisor.restart_count == 1
    assert isolate_process_control == [first], "only the crashed fake was stopped"
    log = (settings.logs_dir / "queue_worker.log").read_text(encoding="utf-8")
    assert "Queue worker exited unexpectedly with code 1" in log
    assert "Queue worker restart failed." in log
    assert "missing_worker_executable" in log, "the restart failure's traceback must be kept"
    assert "FileNotFoundError: synthetic: the queue worker executable is missing" in log
    assert "restart circuit opened" in log, "the circuit message must not be lost after a failed spawn"


# --- a log that cannot be written must not stop the supervisor ------------------------------------


@pytest.fixture
def thread_errors(monkeypatch):
    """Exceptions that escape any thread, such as the supervisor's monitor."""
    errors: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args.exc_value))
    return errors


def wait_for(condition, seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_an_unwritable_log_folder_does_not_stop_the_supervisor(settings, tmp_path, thread_errors):
    first = FakeWorker()
    launches: list[tuple] = []

    def launch(*args, **kwargs):
        launches.append(args)
        return first

    supervisor = QueueWorkerProcess(settings, max_rapid_restarts=1, process_factory=launch)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the log folder should be", encoding="utf-8")
    try:
        supervisor.start()
        # From here on the log folder cannot be created or opened (mkdir and open raise OSError),
        # so the restart fails and both the restart-failure and circuit messages fail to write.
        supervisor.settings = replace(settings, logs_dir=blocked)
        first.returncode = 1
        wait_for(lambda: supervisor.circuit_open)
    finally:
        supervisor.stop()

    assert supervisor.circuit_open, "the monitor must keep running after a failed log write"
    assert launches == [launches[0]], "the restart failed before a process was started"
    assert thread_errors == []


class FullDisk:
    """A log handle on a full disk."""

    def write(self, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    def close(self) -> None:
        return None


def test_a_full_disk_does_not_stop_the_supervisor(settings, thread_errors):
    first, second = FakeWorker(), FakeWorker()
    workers = iter([first, second])
    supervisor = QueueWorkerProcess(settings, process_factory=lambda *args, **kwargs: next(workers))
    try:
        supervisor.start()
        supervisor._log_handle.close()
        supervisor._log_handle = FullDisk()  # the "exited unexpectedly" message cannot be written
        first.returncode = 1
        wait_for(lambda: supervisor.restart_count == 1 and supervisor.is_running)
        restarted = supervisor.restart_count == 1 and supervisor.is_running
    finally:
        supervisor.stop()

    assert restarted, "the monitor must restart the worker after a failed log write"
    assert thread_errors == []
