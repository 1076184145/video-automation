"""Fixtures and the skip policy for the public, self-contained test suite in tests/public/.

These tests need no API keys, credentials, network access, FFmpeg, models or media files:

* settings load from an empty temporary project root with a cleared environment;
* every media, transcription, planning and render step that process_job calls is replaced by a
  recording fake (``fake_media``), and starting any subprocess fails the test;
* jobs, queue items and stage-run records live in ``tmp_path``.

Set ``VA_TESTS_FORBID_SKIPS=1`` (CI does) to turn every skip into a failure, so a missing
dependency can never leave the run silently green.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline_support import FAKED_STEPS, PROCESS_OPTIONS, FakeMedia, job_logger  # noqa: E402

from video_automation import config, pipeline_executor, video_check  # noqa: E402
from video_automation.jobs import Job  # noqa: E402

FORBID_SKIPS_ENV = "VA_TESTS_FORBID_SKIPS"


def _skips_forbidden() -> bool:
    return os.environ.get(FORBID_SKIPS_ENV, "").strip() == "1"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "native: needs the video_automation_native extension (deselect with -m 'not native' in a fallback run)",
    )
    config.addinivalue_line("markers", "real_videos: the video files of the test are checked like those of a job")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo) -> Any:
    outcome = yield
    report = outcome.get_result()
    if _skips_forbidden() and report.skipped and not hasattr(report, "wasxfail"):
        report.outcome = "failed"
        report.longrepr = f"{FORBID_SKIPS_ENV}=1 forbids skips; this test was skipped: {report.longrepr}"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Any:
    # A module-level skip (pytest.importorskip, allow_module_level=True) happens at collection.
    outcome = yield
    report = outcome.get_result()
    if _skips_forbidden() and report.skipped:
        report.outcome = "failed"
        report.longrepr = f"{FORBID_SKIPS_ENV}=1 forbids skips; this module was skipped: {report.longrepr}"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Backstop for any skip the hooks above did not convert.
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = reporter.stats.get("skipped", []) if reporter is not None else []
    if _skips_forbidden() and skipped and session.exitstatus == 0:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture(autouse=True)
def placeholder_videos(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests write a few words where a video belongs, so a file that cannot be opened passes for a whole one. Tests
    about damaged files are marked ``real_videos``."""
    if request.node.get_closest_marker("real_videos"):
        return
    inspect = video_check._inspected

    def inspected(*file: Any) -> tuple[str | None, float | None]:
        problem, seconds = inspect(*file)
        return (None, None) if problem == "unreadable" else (problem, seconds)

    monkeypatch.setattr(video_check, "_inspected", inspected)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> config.Settings:
    """Default settings rooted in an empty temporary project: no .env, no keys, no runtime state."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(config, "PROJECT_ROOT", project)
    with patch.dict(os.environ, {}, clear=True):
        loaded = config.Settings.load()
    assert loaded.jobs_dir == project / "processing" / "jobs"
    return loaded


@pytest.fixture
def make_job(settings: config.Settings, tmp_path: Path) -> Iterator[Callable[..., Job]]:
    created: list[Job] = []

    def make(status: str = "queued", name: str | None = None) -> Job:
        source = tmp_path / "source.mp4"
        source.write_bytes(b"synthetic placeholder, never decoded")
        job_name = name or f"job-{tmp_path.name}-{len(created)}"
        job = Job(source_path=source, job_dir=settings.jobs_dir / job_name, status=status)
        job.save()
        created.append(job)
        return job

    yield make
    # Detach whatever a failing test left open so tmp_path cleanup works on Windows. No flush: a leaked
    # stream handler may point at a capture stream pytest has already closed.
    for job in created:
        logger = job_logger(job)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


@pytest.fixture
def fake_media(settings: config.Settings, monkeypatch: pytest.MonkeyPatch) -> FakeMedia:
    fake = FakeMedia()
    for step in FAKED_STEPS:
        assert hasattr(pipeline_executor, step), f"pipeline_executor no longer imports {step}"
        monkeypatch.setattr(pipeline_executor, step, lambda *a, _step=step, **k: fake.call(_step, *a, **k))

    def no_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"the public suite must not start processes: {args[:1]!r}")

    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    return fake


@pytest.fixture
def run_job(settings: config.Settings, fake_media: FakeMedia) -> Callable[..., Job]:
    def run(job: Job, **overrides: Any) -> Job:
        return pipeline_executor.process_job(settings, job, **{**PROCESS_OPTIONS, **overrides})

    return run
