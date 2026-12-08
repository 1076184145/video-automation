"""The queue worker supervisor records why a restart failed.

QueueWorkerProcess restarts a crashed queue worker and opens a circuit after repeated rapid
restarts. A restart that cannot even start the process must leave its traceback in
logs/queue_worker.log, and so must the circuit opening that follows. Otherwise the status shows
circuit_open with no cause.
"""

from __future__ import annotations

import time

from video_automation.queue_worker import QueueWorkerProcess


class FakeWorker:
    """A launched worker the test can crash. pid 0 makes terminate_process_tree a no-op, so no
    real process is ever signalled."""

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


def missing_worker_executable() -> None:
    raise FileNotFoundError("synthetic: the queue worker executable is missing")


def test_a_failed_restart_and_the_circuit_opening_are_logged(settings):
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
    log = (settings.logs_dir / "queue_worker.log").read_text(encoding="utf-8")
    assert "Queue worker exited unexpectedly with code 1" in log
    assert "Queue worker restart failed." in log
    assert "missing_worker_executable" in log, "the restart failure's traceback must be kept"
    assert "FileNotFoundError: synthetic: the queue worker executable is missing" in log
    assert "restart circuit opened" in log, "the circuit message must not be lost after a failed spawn"
