"""A file that cannot be opened is never taken for a video, in any test of this suite.

Tests used to write a few words where a video belongs, and the whole suite took such a file for a whole video. Now every
test checks videos as the app does; a test that needs a video writes a whole MP4 (``mp4_files``). This file holds no marker
and asks for no fixture to say so: it fails wherever a test before it left the check changed.
"""

from __future__ import annotations

import json

import pytest

from video_automation import publish, video_check
from video_automation.api_job_utils import job_files

from mp4_files import mp4

WORDS = b"a few words where a video belongs"


def test_the_check_of_a_video_is_the_one_of_the_app():
    assert video_check._inspected.__module__ == "video_automation.video_check"
    assert hasattr(video_check._inspected, "cache_info"), "the function of the module, not a stand-in"


@pytest.mark.parametrize("content", [WORDS, b"", bytes(6000)], ids=["words", "empty", "zeros"])
def test_a_file_that_cannot_be_opened_is_not_delivered(settings, make_job, content):
    job = make_job(status="needs_review")
    clips = [{"start": 0.0, "end": 8.0, "duration": 8.0, "keep": True}]
    (job.job_dir / "cuts.json").write_text(json.dumps({"status": "needs_review", "duration_seconds": 8.0, "clips": clips}), encoding="utf-8")
    video = job.job_dir / "final.mp4"
    video.write_bytes(content)

    assert video_check.video_problem(video) in {"unreadable", "empty"}
    with pytest.raises(RuntimeError, match="The video file is damaged or incomplete"):
        publish.generate_publish_package(settings, job.job_dir, platforms=["douyin"], force=True)
    assert {item["name"]: item.get("earlier_reason") for item in job_files(job.job_dir)}["final.mp4"] == "render_invalid"

    video.write_bytes(mp4(8.0, "a whole video"))  # the same job with a whole one
    assert publish.generate_publish_package(settings, job.job_dir, platforms=["douyin"], force=True)["status"] == "ready"
