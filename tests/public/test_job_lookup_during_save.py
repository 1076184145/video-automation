"""A job read while it is being saved is still found.

On Windows a save replaces job.json, and for that moment the file cannot be opened (PermissionError). load_job read
that as "no job", so the job page or an action answered 404 now and then while the job was running. The writer already
waits for such a moment (io_utils.replace_file); the reader now does too. The moment is simulated here, so the test
says the same on every system.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from video_automation.jobs import Job, load_job


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    job = Job(source_path=tmp_path / "talk.mp4", job_dir=tmp_path / "job", status="needs_review")
    job.save()
    return job.job_dir / "job.json"


def blocked(monkeypatch, state: Path, times: int, error: type[OSError] = PermissionError) -> list[int]:
    reads: list[int] = []
    original = Path.read_text

    def read_text(self: Path, *args, **kwargs) -> str:
        if self == state:
            reads.append(1)
            if len(reads) <= times:
                raise error(13, "The process cannot access the file because it is being used by another process")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return reads


@pytest.mark.parametrize("times", [1, 3])
def test_a_job_being_saved_is_found(saved, monkeypatch, times):
    reads = blocked(monkeypatch, saved, times)

    job = load_job(saved)

    assert job is not None and job.status == "needs_review"
    assert len(reads) == times + 1


def test_a_job_that_stays_locked_is_still_not_found(saved, monkeypatch):
    reads = blocked(monkeypatch, saved, 100)

    assert load_job(saved) is None
    assert len(reads) == 4  # a few hundredths of a second, not a loop


def test_a_missing_or_unreadable_job_is_not_read_again(saved, monkeypatch, tmp_path):
    assert load_job(tmp_path / "gone" / "job.json") is None
    reads = blocked(monkeypatch, saved, 1, FileNotFoundError)
    assert load_job(saved) is None
    assert len(reads) == 1
