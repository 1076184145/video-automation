"""Segments and packages belong to one video, also when the next one has its size and was finished in the same second.

Both note the exact time of the video they were made from. Those of older versions know the whole second only and are read
as before.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from video_automation import publish, segments
from video_automation import render_timeline_map as maps
from video_automation.api_job_utils import job_files
from video_automation.api_system import publish_package_queue
from video_automation.jobs import Job

from mp4_files import mp4, text_of
from pipeline_support import read_json

SECOND = 1_790_000_000_000_000_000
TIME = SECOND + 100_000_000
SAME_SECOND, NEXT_SECOND = TIME + 802_000_000, TIME + 1_250_000_000
PLANS = {label: [{"start": start, "end": start + 8.0, "duration": 8.0, "keep": True}] for label, start in (("A", 0.0), ("B", 8.0))}
ONLY = {"platforms": ["douyin"]}


class Videos:
    """A job whose video is replaced the way a render does it."""

    def __init__(self, job: Job, name: str) -> None:
        self.folder, self.path = job.job_dir, job.job_dir / name
        self.part = self.folder / "segments" / "douyin_part_01.mp4"
        self.cut: list[str] = []  # the text of every video that a segment was cut from

    def install(self, label: str, time: int) -> None:
        plan = PLANS[label]
        (self.folder / "cuts.json").write_text(json.dumps({"duration_seconds": 20.0, "clips": plan}), encoding="utf-8")
        finished = self.folder / "finished.mp4"
        finished.write_bytes(mp4(8.0, label))
        os.utime(finished, ns=(time, time))
        maps.put_in_place(finished, self.path, maps.clip_record(plan))
        assert (self.path.stat().st_size, self.path.stat().st_mtime_ns) == (len(mp4(8.0, "A")), time)

    def marked(self) -> set[str]:
        return {file["name"] for file in job_files(self.folder) if file.get("from_earlier_plan")}


@pytest.fixture(params=["final.mp4", "review.mp4"])
def videos(request, make_job, monkeypatch) -> Videos:
    made = Videos(make_job(status="needs_review"), request.param)

    def copy(settings, source, output, start, duration) -> None:
        made.cut.append(text_of(source.read_bytes()))
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(segments, "_probe_duration", lambda settings, source: 8.0)
    monkeypatch.setattr(segments, "_copy_segment", copy)
    made.install("A", TIME)
    return made


@pytest.fixture
def delivered(settings, videos) -> Videos:
    """Video A with its segments and its package."""
    segments.generate_platform_segments(settings, videos.folder, **ONLY)
    package = publish.generate_publish_package(settings, videos.folder, **ONLY)
    assert package["segments_manifest"] and package["platforms"][0]["segments"] and videos.cut == ["A"]
    assert (videos.marked(), len(publish_package_queue(settings)["items"])) == (set(), 1)
    return videos


@pytest.mark.parametrize("time", [SAME_SECOND, NEXT_SECOND, TIME - 1_000_000], ids=["same-second", "next-second", "earlier"])
@pytest.mark.parametrize("force", [False, True], ids=["ordinary", "forced"])
def test_nothing_of_the_last_video_is_handed_over_with_the_new_one(settings, delivered, time, force):
    delivered.install("B", time)
    assert not publish.package_is_of_current_video(delivered.folder)
    assert not segments.current_segments(delivered.folder, delivered.path)
    old = {"publish_package.json", "publish_packages/douyin/title.txt", "segments_manifest.json", "segments/douyin_part_01.mp4"}
    assert old <= delivered.marked() and publish_package_queue(settings)["items"] == []

    package = publish.generate_publish_package(settings, delivered.folder, force=force, **ONLY)
    assert (package["segments_manifest"], package["platforms"][0]["segments"]) == ("", [])
    assert publish.package_is_of_current_video(delivered.folder)
    assert (delivered.cut, text_of(delivered.part.read_bytes())) == (["A"], "A"), "making a package does not cut segments"
    assert "segments/douyin_part_01.mp4" in delivered.marked()

    segments.generate_platform_segments(settings, delivered.folder, **ONLY)
    assert (delivered.cut, text_of(delivered.part.read_bytes())) == (["A", "B"], "B")
    package = publish.generate_publish_package(settings, delivered.folder, force=True, **ONLY)
    assert [text_of((delivered.folder / item["file"]).read_bytes()) for item in package["platforms"][0]["segments"]] == ["B"]
    assert (delivered.marked(), len(publish_package_queue(settings)["items"])) == (set(), 1)


def test_what_was_made_from_an_unchanged_video_is_used_again(settings, delivered):
    package = read_json(delivered.folder / "publish_package.json")
    segments.generate_platform_segments(settings, delivered.folder, **ONLY)
    assert delivered.cut == ["A"]
    assert publish.generate_publish_package(settings, delivered.folder, **ONLY) == package
    noted = {"name": delivered.path.name, "size_bytes": delivered.path.stat().st_size, "modified_at": TIME // 10**9, "modified_at_ns": str(TIME)}
    assert read_json(delivered.folder / "segments_manifest.json")["source"] == noted
    assert noted.items() <= package["source_video"].items()
    others = (package["platforms"][0]["video"], package["publish_extension"], *package["platforms"][0]["handoff"]["files"])
    assert not any("modified_at_ns" in entry for entry in others), "only the note about the video says more than before"


@pytest.mark.parametrize("when", ["before-cutting", "while-cutting"])
def test_segments_are_not_listed_if_the_video_is_replaced_in_the_meantime(settings, delivered, monkeypatch, when):
    """The new video can show the same clips, so that only its time tells it from the last one."""
    listed = (delivered.folder / "segments_manifest.json").read_bytes()
    monkeypatch.setitem(PLANS, "B", PLANS["A"])
    step = "_probe_duration" if when == "before-cutting" else "_copy_segment"
    real = getattr(segments, step)

    def swapped(*args: Any) -> Any:
        result = real(*args)
        delivered.install("B", SAME_SECOND)
        return result

    monkeypatch.setattr(segments, step, swapped)
    with pytest.raises(RuntimeError, match="The video changed while its segments were cut"):
        segments.generate_platform_segments(settings, delivered.folder, force=when == "while-cutting", **ONLY)
    assert (delivered.folder / "segments_manifest.json").read_bytes() == listed
    assert not segments.current_segments(delivered.folder, delivered.path)

    monkeypatch.setattr(segments, step, real)
    segments.generate_platform_segments(settings, delivered.folder, **ONLY)
    assert text_of(delivered.part.read_bytes()) == "B" and segments.current_segments(delivered.folder, delivered.path)


def test_a_package_is_of_the_video_its_segments_were_looked_up_for(settings, delivered, monkeypatch):
    monkeypatch.setitem(PLANS, "B", PLANS["A"])
    real = publish.current_segments

    def swapped(*args: Any) -> Any:
        result = real(*args)
        delivered.install("B", SAME_SECOND)
        return result

    monkeypatch.setattr(publish, "current_segments", swapped)
    package = publish.generate_publish_package(settings, delivered.folder, force=True, **ONLY)
    assert package["platforms"][0]["segments"] and not publish.package_is_of_current_video(delivered.folder)


# ----- notes of older versions, and broken ones -----

RECORDS = {"segments_manifest.json": "source", "publish_package.json": "source_video"}


def change_notes(videos: Videos, change: Callable[[dict[str, Any]], Any]) -> None:
    """Change what both files say about the video."""
    for name, key in RECORDS.items():
        payload = read_json(videos.folder / name)
        change(payload[key])
        (videos.folder / name).write_text(json.dumps(payload), encoding="utf-8")


def taken(videos: Videos) -> tuple[bool, bool]:
    """Whether the segments and the package count as made from the video the job has now."""
    return bool(segments.current_segments(videos.folder, videos.path)), publish.package_is_of_current_video(videos.folder)


def test_notes_without_the_exact_time_are_read_as_before(delivered):
    change_notes(delivered, lambda note: note.pop("modified_at_ns", None))
    before = {name: (delivered.folder / name).read_bytes() for name in RECORDS}
    assert taken(delivered) == (True, True)
    delivered.install("B", SAME_SECOND)
    assert taken(delivered) == (True, True), "they cannot tell these two apart"
    delivered.install("B", NEXT_SECOND)
    assert taken(delivered) == (False, False)
    assert {name: (delivered.folder / name).read_bytes() for name in RECORDS} == before


def test_older_notes_that_do_not_describe_the_video_are_read_as_before(delivered):
    manifest = read_json(delivered.folder / "segments_manifest.json")
    del manifest["source"]
    (delivered.folder / "segments_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    package = {**read_json(delivered.folder / "publish_package.json"), "source_video": {"name": delivered.path.name}}
    (delivered.folder / "publish_package.json").write_text(json.dumps(package), encoding="utf-8")
    assert taken(delivered) == (True, True)  # the segments are newer than the video
    os.utime(delivered.part, ns=(TIME - 1, TIME - 1))
    assert taken(delivered) == (False, True)


@pytest.mark.parametrize("value", [None, "", "yesterday", TIME, float(TIME), f" {TIME}", f"{TIME}0", [str(TIME)], str(SECOND)], ids=repr)
def test_an_exact_time_that_is_not_that_of_the_video_is_not_ignored(settings, delivered, value):
    change_notes(delivered, lambda note: note.update(modified_at_ns=value))
    assert taken(delivered) == (False, False)
    package = publish.generate_publish_package(settings, delivered.folder, **ONLY)
    assert (package["segments_manifest"], package["source_video"]["modified_at_ns"]) == ("", str(TIME))


@pytest.mark.parametrize("key", ["name", "size_bytes", "modified_at"])
def test_the_exact_time_alone_is_not_enough(delivered, key):
    change_notes(delivered, lambda note: note.update({key: "other"}))
    assert taken(delivered) == (False, False)


@pytest.mark.parametrize("problem", ["damaged", "other-plan"])
def test_the_checks_of_the_video_itself_come_first(settings, delivered, problem):
    if problem == "damaged":
        other = Path(f"{delivered.path}.new")
        other.write_bytes(delivered.path.read_bytes()[:200].ljust(delivered.path.stat().st_size, b"\0"))
        os.utime(other, ns=(TIME, TIME))
        os.replace(other, delivered.path)
    else:
        (delivered.folder / "cuts.json").write_text(json.dumps({"duration_seconds": 20.0, "clips": PLANS["B"]}), encoding="utf-8")
    message = "damaged or incomplete" if problem == "damaged" else "does not match the current clips"
    for make in (segments.generate_platform_segments, publish.generate_publish_package):
        with pytest.raises(RuntimeError, match=message):
            make(settings, delivered.folder, **ONLY)
