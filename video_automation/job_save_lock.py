"""Shared per-job save lock used by manual edits, the API and AI writers."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .resources import CrossProcessFileLock, ResourceWaitTimeout

_SAVE_LOCKS_FOLDER = "job-save-locks"  # beside the library database, outside the jobs folder


class JobSaveLock:
    """A job's save lock: a thread lock within this API process, then an OS file lock (CrossProcessFileLock in
    job-save-locks/ beside the jobs folder, dropped by the kernel if the process ends) shared with every other API
    process on the same jobs folder. A change to the job and the decisions it rests on never interleave with another
    one, in this process or in another."""

    def __init__(self, job_dir: Path) -> None:
        self._thread_lock = threading.Lock()
        self._path = job_dir.resolve().parent.parent / _SAVE_LOCKS_FOLDER / f"{job_dir.name}.lock"
        self._file_lock: CrossProcessFileLock | None = None

    def acquire(self, blocking: bool = True) -> bool:
        if not self._thread_lock.acquire(blocking):
            return False
        file_lock = CrossProcessFileLock(self._path, poll_interval_seconds=0.05)
        try:
            file_lock.acquire(max_wait_seconds=None if blocking else 0)
        except ResourceWaitTimeout:
            self._thread_lock.release()
            return False
        except BaseException:
            self._thread_lock.release()
            raise
        self._file_lock = file_lock
        return True

    def release(self) -> None:
        file_lock, self._file_lock = self._file_lock, None
        try:
            if file_lock is not None:
                file_lock.release()
        finally:
            self._thread_lock.release()

    def locked(self) -> bool:
        """Held by a thread of this process (another process's hold shows only when acquiring)."""
        return self._thread_lock.locked()

    def __enter__(self) -> "JobSaveLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


_LOCKS: dict[Path, JobSaveLock] = {}
_LOCKS_GUARD = threading.Lock()


def job_save_lock(job_dir: Path) -> JobSaveLock:
    """Return the one shared lock instance for ``job_dir``, keyed by its normalized path."""
    key = job_dir.resolve()
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = JobSaveLock(key)
            _LOCKS[key] = lock
        return lock
