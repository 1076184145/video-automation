"""A fragmented final.mp4 is measured when it is handed over, if its record says how long it should last.

The index of a fragmented MP4 does not tell how long its picture lasts, so a saved one with a second of picture and all of
its sound passed every check and was packaged and cut into segments. Fresh renders are measured by FFprobe already. Now a
package or segments measure such a video the same way, once, when its record names its clips; a video without a record,
or one FFprobe cannot measure either, is used as before. Listing a job never starts FFprobe. FFprobe is a stub here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_automation import current_video, render
from video_automation.publish import generate_publish_package
from video_automation.segments import generate_platform_segments

from mp4_files import START, box, index, mp4
from pipeline_support import write_clip_timeline_map

CLIPS = [{"start": 0.0, "end": 6.0, "duration": 6.0, "keep": True}, {"start": 10.0, "end": 17.0, "duration": 7.0, "keep": True}]


def fragmented(seconds: float = 13.0) -> bytes:
    return START + index(seconds) + box(b"moof", bytes(8)) + box(b"mdat", bytes(4000))


@pytest.fixture
def job_dir(settings) -> Path:
    folder = settings.jobs_dir / "fragmented"
    folder.mkdir(parents=True)
    (folder / "cuts.json").write_text(json.dumps({"status": "needs_review", "duration_seconds": 20.0, "clips": CLIPS}), encoding="utf-8")
    return folder


@pytest.fixture
def probed(monkeypatch):
    """What the FFprobe stub answers (seconds or None), and the videos it was asked about."""
    state = {"answer": 13.0, "asked": []}
    monkeypatch.setattr(render, "_probed_picture_seconds", lambda settings, path: state["asked"].append(path.name) or state["answer"])
    return state


def final(job_dir: Path, data: bytes, *, record: bool = True) -> Path:
    video = job_dir / "final.mp4"
    video.write_bytes(data)
    if record:
        write_clip_timeline_map(video, CLIPS, vertical=True)
    return video


def package(settings, job_dir):
    return generate_publish_package(settings, job_dir, platforms=["douyin"], force=True)


def test_a_saved_fragmented_video_with_too_little_picture_is_not_handed_over(settings, job_dir, probed):
    final(job_dir, fragmented())
    probed["answer"] = 1.0
    with pytest.raises(RuntimeError, match="damaged or incomplete"):
        package(settings, job_dir)
    with pytest.raises(RuntimeError, match="damaged or incomplete"):
        generate_platform_segments(settings, job_dir, platforms=["douyin"], force=True)
    assert not (job_dir / "publish_package.json").exists() and not (job_dir / "segments_manifest.json").exists()
    assert probed["asked"] == ["final.mp4", "final.mp4"], "once for each delivery"


@pytest.mark.parametrize("answer", [13.0, 12.6, None], ids=["whole", "within a frame per clip", "FFprobe cannot tell"])
def test_a_fragmented_video_that_is_whole_or_cannot_be_measured_is_handed_over(settings, job_dir, probed, answer):
    final(job_dir, fragmented())
    probed["answer"] = answer
    assert package(settings, job_dir)["source_video"]["name"] == "final.mp4"


@pytest.mark.parametrize("record", [False, True], ids=["fragmented without a record", "not fragmented"])
def test_nothing_is_probed_without_a_record_or_when_the_index_tells(settings, job_dir, probed, record):
    final(job_dir, mp4(13.0) if record else fragmented(), record=record)
    assert package(settings, job_dir)["source_video"]["name"] == "final.mp4"
    assert probed["asked"] == []


def test_looking_at_a_job_never_starts_ffprobe(settings, job_dir, monkeypatch):
    def refuse(settings, path):
        raise AssertionError("FFprobe was started")

    monkeypatch.setattr(render, "_probed_picture_seconds", refuse)
    video = final(job_dir, fragmented())
    assert current_video.require_current_video(job_dir) == video  # the check before a command is queued
    assert not current_video.video_is_damaged(job_dir) and not current_video.video_is_outdated(job_dir)
    assert current_video.damage_of(video) is None
