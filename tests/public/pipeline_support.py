"""Helpers shared by the public test suite (fixtures live in conftest.py)."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from video_automation.jobs import Job
from video_automation.render_timeline_map import clip_record, media_identity, timeline_map_path

# Every option process_job requires, all off: individual tests switch on what they exercise.
PROCESS_OPTIONS: dict[str, Any] = {
    "force": False,
    "detect_silence_enabled": False,
    "detect_freeze_enabled": False,
    "detect_scenes_enabled": False,
    "render_review_enabled": False,
    "render_final_enabled": False,
    "vertical_enabled": False,
    "burn_subtitles_enabled": False,
    "plan_crop_enabled": False,
    "plan_uvr_enabled": False,
    "skip_transcribe": False,
    "progress_enabled": False,
}

# The functions process_job's stages call, as imported into pipeline_executor.
FAKED_STEPS = (
    "probe_media",
    "generate_thumbnail",
    "extract_audio_outputs",
    "generate_waveform",
    "transcribe_audio",
    "detect_silence",
    "detect_visual_events",
    "generate_cuts",
    "refine_clip_boundaries",
    "generate_ass_subtitles",
    "generate_clipped_ass_subtitles",
    "generate_vertical_crop_plan",
    "generate_uvr_plan",
    "generate_render_preview",
    "generate_platform_export_plan",
    "generate_bgm_mix_plan",
    "generate_webhook_plan",
    "render_review_video",
    "render_final_video",
    "render_platform_variants",
    "render_web_preview",
)

SYNTHETIC_MANIFEST = {"audio_stream_count": 1, "video_stream_count": 1, "duration_seconds": 12.0}


class FakeMedia:
    """Records every pipeline step call; tests make steps fail or run hooks by step name."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.kwargs: dict[str, dict[str, Any]] = {}
        self.failures: dict[str, BaseException] = {}
        self.hooks: dict[str, Callable[..., Any]] = {}
        self.manifest = dict(SYNTHETIC_MANIFEST)
        self._lock = threading.Lock()

    def fail(self, step: str, error: BaseException) -> None:
        self.failures[step] = error

    def call(self, step: str, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            self.calls.append(step)
            self.kwargs[step] = kwargs
        hook = self.hooks.get(step)
        if hook is not None:
            hook(*args, **kwargs)
        error = self.failures.get(step)
        if error is not None:
            raise error
        if step == "probe_media":
            return dict(self.manifest)
        if step == "extract_audio_outputs":
            return {"status": "ok", "error_count": 0}
        if step == "refine_clip_boundaries":
            return {"status": "accepted"}
        return None


def job_logger(job: Job) -> logging.Logger:
    return logging.getLogger(f"video_automation.job.{job.job_dir.name}")


def open_handles_under(directory: Path) -> list[str] | None:
    """Paths under ``directory`` this process holds open, where the OS can list them (Linux)."""
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return None
    resolved = str(directory.resolve())
    paths = []
    for entry in fd_dir.iterdir():
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith(resolved):
            paths.append(target)
    return paths


def assert_job_log_released(job: Job) -> None:
    """The job logger holds no handlers and nothing under the job folder is still open."""
    assert job_logger(job).handlers == [], "process_job left handlers attached to the job logger"
    handles = open_handles_under(job.job_dir)
    if handles is not None:
        assert handles == [], f"files under the job folder are still open: {handles}"
    if os.name == "nt" and job.log_path.exists():
        # Windows refuses to rename a file another handle keeps open; renaming back keeps the folder intact.
        moved = job.log_path.with_name("job.log.released")
        try:
            os.replace(job.log_path, moved)
        except PermissionError as exc:
            pytest.fail(f"job.log is still open, so Windows cannot delete the job folder: {exc}")
        os.replace(moved, job.log_path)


def write_clip_timeline_map(video: Path, clips: list[dict[str, Any]], *, vertical: bool | None = None) -> None:
    """The record a render leaves beside a video of these clips."""
    record = {"version": 1, "media": media_identity(video), **clip_record(clips, vertical=vertical)}
    timeline_map_path(video).write_text(json.dumps(record), encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def put(path: Path, content: bytes, how: str = "replaced") -> None:
    """Other content of the same size under the same time, in another file (as the app writes) or in the same one."""
    before = path.stat()
    target = path.with_name(f".{path.name}.tmp") if how == "replaced" else path
    target.write_bytes(content)
    os.utime(target, ns=(before.st_mtime_ns,) * 2)
    os.replace(target, path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def progress_events(captured_stdout: str) -> list[dict[str, Any]]:
    """The JSON lines ProgressReporter printed, in order."""
    return [json.loads(line) for line in captured_stdout.splitlines() if line.startswith("{")]
