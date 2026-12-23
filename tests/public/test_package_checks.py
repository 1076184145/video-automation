"""The checks of a publish package speak of the video it hands over.

The duration check used to measure the recording (manifest.json), so a long recording cut down to a short video failed a
platform's limit, and the resolution check named only what the platform asks for. Now the video's length comes from the
record of its clips, else from its picture, and its size from its track header; the platform's target stays beside it.
What cannot be told is left out. Nothing is decoded and no process is started.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from video_automation.publish import generate_publish_package
from video_automation.video_check import picture_size

from mp4_files import START, box, mp4, track
from pipeline_support import write_clip_timeline_map

CLIPS = [{"start": 100.0, "end": 130.0, "duration": 30.0, "keep": True}, {"start": 400.0, "end": 430.0, "duration": 30.0, "keep": True}]


def sized(width: int, height: int, seconds: float = 60.0, *, wide: bool = False) -> bytes:
    """A whole MP4 whose picture track header names its size (version 1 with ``wide``)."""
    header = (b"\x01\0\0\0" + bytes(84) if wide else bytes(76)) + struct.pack(">II", width << 16, height << 16)
    picture = track(b"vide", seconds, 240)
    return START + box(b"moov", box(b"trak", box(b"tkhd", header), picture[8:]), track(b"soun", seconds, 400)) + box(b"mdat", bytes(4000))


@pytest.fixture
def job_dir(settings) -> Path:
    folder = settings.jobs_dir / "long-recording"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"duration_seconds": 600.0}), encoding="utf-8")
    (folder / "cuts.json").write_text(json.dumps({"status": "needs_review", "duration_seconds": 600.0, "clips": CLIPS}), encoding="utf-8")
    return folder


def checks(package, platform):
    entry = next(item for item in package["platforms"] if item["name"] == platform)
    return {check["name"]: (check["ok"], check["message"]) for check in entry["checks"]}


def checklist(job_dir, platform):
    return (job_dir / "publish_packages" / platform / "upload_checklist.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("recorded", [True, False], ids=["record of its clips", "its picture"])
def test_the_duration_check_measures_the_video_not_the_recording(settings, job_dir, recorded):
    video = job_dir / "final.mp4"
    video.write_bytes(sized(1080, 1920, 60.0))
    if recorded:
        write_clip_timeline_map(video, CLIPS, vertical=True)
    package = generate_publish_package(settings, job_dir, platforms=["douyin", "youtube_shorts"], force=True)
    assert checks(package, "douyin")["duration_limit"] == (True, "60.0s / max 180s")
    assert checks(package, "youtube_shorts")["duration_limit"] == (True, "60.0s / max 60s")
    assert "- Video duration: 60.0s" in checklist(job_dir, "douyin")


def test_a_video_longer_than_the_limit_still_fails_it(settings, job_dir):
    (job_dir / "final.mp4").write_bytes(sized(1080, 1920, 75.0))
    package = generate_publish_package(settings, job_dir, platforms=["youtube_shorts"], force=True)
    assert checks(package, "youtube_shorts")["duration_limit"] == (False, "75.0s / max 60s")


def test_the_resolution_check_names_the_video_beside_the_target(settings, job_dir):
    (job_dir / "final.mp4").write_bytes(sized(1920, 1080, 60.0))
    package = generate_publish_package(settings, job_dir, platforms=["douyin", "bilibili"], force=True)
    assert checks(package, "douyin")["resolution_advice"] == (True, "video 1920x1080, target 1080x1920")
    assert checks(package, "bilibili")["resolution_advice"] == (True, "video 1920x1080, target 1920x1080")
    text = checklist(job_dir, "douyin")
    assert "- Target resolution: 1080x1920\n- Video resolution: 1920x1080\n" in text


def test_what_cannot_be_told_is_left_out(settings, job_dir):
    """A video whose track header names no size: nothing is said about its size."""
    (job_dir / "final.mp4").write_bytes(mp4(60.0))
    package = generate_publish_package(settings, job_dir, platforms=["douyin"], force=True)
    assert checks(package, "douyin")["resolution_advice"] == (True, "target 1080x1920")
    assert checks(package, "douyin")["duration_limit"] == (True, "60.0s / max 180s")
    assert "Video resolution" not in checklist(job_dir, "douyin")


@pytest.mark.parametrize("wide", [False, True], ids=["version 0", "version 1"])
def test_the_size_of_a_picture_is_read_from_its_track_header(tmp_path, wide):
    video = tmp_path / "v.mp4"
    video.write_bytes(sized(720, 1280, wide=wide))
    assert picture_size(video) == (720, 1280)
    video.write_bytes(mp4())
    assert picture_size(video) is None
    video.write_bytes(b"not a video")
    assert picture_size(video) is None
    assert picture_size(tmp_path / "missing.mp4") is None
