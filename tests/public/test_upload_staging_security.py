from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from video_automation import api_routes_system, recording_upload_staging
from video_automation.api_system import RecordingUploadError, recording_upload_path
from video_automation.recording_upload_staging import (
    MARKER_CONTENT,
    STALE_UPLOAD_SECONDS,
    cleanup_stale_recording_uploads,
    recording_staging,
)
from test_recording_upload_security import UploadHandler


def test_percent_filename_preserved_and_long_candidates_fit(settings):
    request = UploadHandler(settings, b"literal")
    status, response = request.upload("clip%252Fpart.mp4")
    assert status == 201 and response["name"] == "clip%2Fpart.mp4"
    long_name = "录屏" * 100 + ".mp4"
    first = recording_upload_path(settings, long_name)
    first.write_bytes(b"previous")
    second = recording_upload_path(settings, long_name)
    assert first != second and second.name.endswith("-1.mp4")
    assert len(first.name.encode("utf-8")) <= 180
    assert len(second.name.encode("utf-8")) <= 180
    assert first.read_bytes() == b"previous"


class TimedBody:
    def __init__(self, clock, byte_count, step):
        self.clock = clock
        self.byte_count = byte_count
        self.step = step

    def read1(self, length):
        self.clock[0] += self.step
        return b"x" * min(length, self.byte_count)


def test_large_declared_length_cannot_buy_hours_of_slow_drip(settings, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(api_routes_system.time, "monotonic", lambda: clock[0])
    request = UploadHandler(settings, b"unused", rfile=TimedBody(clock, 1, 20.0))
    with pytest.raises(RecordingUploadError, match="throughput too low") as result:
        request._read_recording_upload(io.BytesIO(), 20 * 1024**3)
    assert result.value.status == 408
    assert clock[0] <= 80.0


def test_rolling_window_allows_progress_and_small_final_tail(settings, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(api_routes_system.time, "monotonic", lambda: clock[0])
    # Tiny deterministic fixture scales the rate floor instead of allocating
    # minutes worth of real media. Progress meets the rolling byte floor.
    monkeypatch.setattr(api_routes_system, "RECORDING_UPLOAD_RATE_FLOOR", 4)
    request = UploadHandler(settings, b"unused", rfile=TimedBody(clock, 120, 20.0))
    target = io.BytesIO()
    request._read_recording_upload(target, 361)
    assert target.getvalue() == b"x" * 361
    assert clock[0] == 80.0
    # The last small chunk need not meet a rolling average if upload is complete.
    clock[0] = 0.0
    request = UploadHandler(settings, b"unused", rfile=TimedBody(clock, 1, 20.0))
    request._read_recording_upload(io.BytesIO(), 3)
    assert clock[0] == 60.0


def _stale(path: Path, now: float):
    os.utime(path, (now - STALE_UPLOAD_SECONDS - 10,) * 2)


def test_orphan_cleanup_only_owned_stale_files(tmp_path):
    now = time.time()
    token = "a" * 32
    marker = tmp_path / f".recording-{token}.upload.lock"
    marker.write_bytes(MARKER_CONTENT)
    stage = tmp_path / f".recording-{token}.uploading"
    capture = tmp_path / f".recording-{token}.capture-abcde123.uploading"
    legacy = tmp_path / ".recording-legacy.uploading"
    unrelated = tmp_path / f".recording-{token}.other.uploading"
    fresh = tmp_path / f".recording-{'b' * 32}.uploading"
    fresh_marker = tmp_path / f".recording-{'b' * 32}.upload.lock"
    for path in (stage, capture, legacy, unrelated):
        path.write_bytes(b"old")
        _stale(path, now)
    fresh.write_bytes(b"fresh")
    fresh_marker.write_bytes(MARKER_CONTENT)
    _stale(marker, now)
    assert cleanup_stale_recording_uploads(tmp_path, now=now) == 2
    assert not marker.exists()
    assert not stage.exists() and not capture.exists()
    assert legacy.exists() and unrelated.exists() and fresh.exists() and fresh_marker.exists()


def test_active_staging_cross_process_is_not_reclaimed(tmp_path):
    now = time.time()
    # Child holds the OS lock; simulated old timestamps exercise the exact
    # cleanup branch despite an active owner. Child exits on stdin EOF.
    program = """
import sys
from pathlib import Path
from video_automation.recording_upload_staging import recording_staging
with recording_staging(Path(sys.argv[1])) as path:
    path.write_bytes(b'active')
    print(path.name, flush=True)
    sys.stdin.read()
"""
    with subprocess.Popen([sys.executable, "-c", program, str(tmp_path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout is not None
            name = process.stdout.readline().strip()
            assert name.startswith(".recording-") and name.endswith(".uploading")
            stage = tmp_path / name
            marker = stage.with_suffix(".upload.lock")
            _stale(stage, now)
            _stale(marker, now)
            assert cleanup_stale_recording_uploads(tmp_path, now=now) == 0
            assert stage.read_bytes() == b"active" and marker.exists()
        finally:
            process.communicate(timeout=5)
    # Child deliberately leaves staging behind, which is now reclaimable.
    assert cleanup_stale_recording_uploads(tmp_path, now=now) == 1
    assert not stage.exists() and not marker.exists()


def test_fresh_output_is_not_reclaimed_just_because_marker_is_old(tmp_path):
    now = time.time()
    with recording_staging(tmp_path) as stage:
        stage.write_bytes(b"fresh")
        marker = stage.with_suffix(".upload.lock")
        _stale(marker, now)
    assert cleanup_stale_recording_uploads(tmp_path, now=now) == 0
    assert stage.exists() and marker.exists()


def test_stage_collision_does_not_claim_unrelated_file(tmp_path, monkeypatch):
    token = "c" * 32
    stage = tmp_path / f".recording-{token}.uploading"
    marker = tmp_path / f".recording-{token}.upload.lock"
    stage.write_bytes(b"unrelated existing file")
    from types import SimpleNamespace
    monkeypatch.setattr(recording_upload_staging.uuid, "uuid4", lambda: SimpleNamespace(hex=token))
    with pytest.raises(FileExistsError):
        with recording_staging(tmp_path):
            raise AssertionError("existing staging was incorrectly claimed")
    assert stage.read_bytes() == b"unrelated existing file"
    assert not marker.exists()
