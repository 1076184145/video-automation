"""Platform segments and project clips are copied from a video with FFmpeg's stream copy, and a copy that lacks picture is
not delivered.

FFmpeg can end without an error and still leave less picture than the piece asks for: when the source ends early, when it
is cut off, or when writing stopped. Such a copy, as a whole MP4 with all of its sound, used to become a segment or a clip
of the Jianying folder. Now each copy is measured by its picture, as a render is, before it takes the place of the last
good one or is listed, and a listed copy is measured again before it is used again. The picture of a recording can end a
little before the length its header names; a piece from its end may then end there too.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from video_automation import project_exports, segments
from video_automation.project_exports import generate_project_exports
from video_automation.video_check import piece_seconds, picture_seconds

from mp4_files import mp4
from pipeline_support import read_json, write_clip_timeline_map


class Copy:
    """FFmpeg's stream copy, which ends without an error: a whole MP4 with the sound of the piece and as much picture as
    ``picture(start, end)`` says (all of it by default). Records every piece it copies."""

    def __init__(self, picture: Callable[[float, float], float] | None = None) -> None:
        self.picture = picture
        self.pieces: list[tuple[float, float]] = []

    def __call__(self, settings, source: Path, output: Path, start: float, duration: float) -> None:
        end = start + duration
        self.pieces.append((round(start, 3), round(end, 3)))
        picture = self.picture(start, end) if self.picture else duration
        output.write_bytes(mp4(duration, f"{source.name} {start:g}-{end:g}", picture=picture))


def refuse(*args) -> None:
    pytest.fail("nothing has to be copied again")


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


# ----- the measure -----

@pytest.mark.parametrize(("source", "start", "end", "expected"), [
    (mp4(8.0), 0.0, 8.0, 8.0),
    (mp4(8.0), 3.0, 5.0, 2.0),
    (mp4(8.0, picture=7.6), 7.0, 8.0, 0.6),  # the picture ends a little early: so does the piece's
    (mp4(8.0, picture=1.0), 0.0, 8.0, 8.0),  # far earlier: the piece still has to hold its whole range
    (mp4(8.0, picture=7.6), 7.8, 8.0, 0.0),  # after the picture: nothing to measure
    (b"\x1aE\xdf\xa3" + bytes(4000), 2.0, 6.0, 4.0),  # Matroska: its picture is not read, the range counts
    (None, 2.0, 6.0, 4.0),  # gone
], ids=["whole", "inside", "picture-ends-a-little-early", "picture-ends-far-earlier", "after-the-picture", "matroska", "missing"])
def test_how_much_picture_a_piece_has_to_hold(tmp_path, source, start, end, expected):
    path = tmp_path / "source.mp4"
    if source is not None:
        path.write_bytes(source)
    assert piece_seconds(path, start, end, 8.0) == pytest.approx(expected)


# ----- platform segments -----

@pytest.fixture
def rendered(make_job, monkeypatch) -> Callable[..., Path]:
    """A job with a rendered video of one clip that lasts ``seconds`` by its header and ``picture`` by its picture."""

    def make(seconds: float = 8.0, picture: float | None = None) -> Path:
        job = make_job(status="needs_review")
        clips = [{"start": 0.0, "end": seconds, "duration": seconds, "keep": True}]
        write_json(job.job_dir / "cuts.json", {"duration_seconds": seconds, "clips": clips})
        video = job.job_dir / "final.mp4"
        video.write_bytes(mp4(seconds, "final", picture=picture))
        write_clip_timeline_map(video, clips)
        monkeypatch.setattr(segments, "_probe_duration", lambda settings, source: seconds)
        return job.job_dir

    return make


def segment_files(job_dir: Path) -> list[str]:
    return sorted(path.name for path in (job_dir / "segments").iterdir())


def test_a_segment_whose_copy_lacks_picture_is_not_delivered(settings, rendered, monkeypatch):
    """The handoff's case: 1 s of picture and 8 s of sound for an 8 s piece, and FFmpeg ends without an error."""
    job_dir = rendered()
    monkeypatch.setattr(segments, "_copy_segment", Copy(lambda start, end: 1.0))
    with pytest.raises(RuntimeError, match="could not be cut"):
        segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])
    assert not (job_dir / "segments_manifest.json").exists()
    assert segment_files(job_dir) == []  # nothing unfinished left either

    monkeypatch.setattr(segments, "_copy_segment", Copy())
    manifest = segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])
    assert manifest["status"] == "ready"
    assert picture_seconds(job_dir / "segments" / "douyin_part_01.mp4") == 8.0


def test_the_last_good_segment_stays_when_its_new_copy_lacks_picture(settings, rendered, monkeypatch):
    job_dir = rendered()
    monkeypatch.setattr(segments, "_copy_segment", Copy())
    segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])
    part = job_dir / "segments" / "douyin_part_01.mp4"
    good, listed = part.read_bytes(), read_json(job_dir / "segments_manifest.json")

    monkeypatch.setattr(segments, "_copy_segment", Copy(lambda start, end: 1.0))
    with pytest.raises(RuntimeError, match="could not be cut"):
        segments.generate_platform_segments(settings, job_dir, platforms=["douyin"], force=True)
    assert part.read_bytes() == good
    assert read_json(job_dir / "segments_manifest.json") == listed
    assert segments.current_segments(job_dir, job_dir / "final.mp4") == listed
    assert segment_files(job_dir) == ["douyin_part_01.mp4"]


def test_a_listed_segment_that_lacks_picture_is_copied_again_and_a_whole_one_is_used_again(settings, rendered, monkeypatch):
    job_dir = rendered()
    monkeypatch.setattr(segments, "_copy_segment", Copy())
    segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])
    part = job_dir / "segments" / "douyin_part_01.mp4"
    part.write_bytes(mp4(8.0, "left by an earlier version", picture=1.0))  # whole by its structure, still listed

    copy = Copy()
    monkeypatch.setattr(segments, "_copy_segment", copy)
    segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])
    assert copy.pieces == [(0.0, 8.0)] and picture_seconds(part) == 8.0

    monkeypatch.setattr(segments, "_copy_segment", refuse)
    assert segments.generate_platform_segments(settings, job_dir, platforms=["douyin"])["status"] == "ready"


def test_the_last_segment_may_end_with_the_picture_of_its_video(settings, rendered, monkeypatch):
    """A 0.9 s last segment of a video whose picture ends 0.3 s before its sound has 0.6 s of picture. Measured against its
    whole range it would be refused; one with less picture than its video has there still is."""
    job_dir = rendered(60.9, picture=60.6)
    copy = Copy(lambda start, end: min(end, 60.6) - start)
    monkeypatch.setattr(segments, "_copy_segment", copy)
    manifest = segments.generate_platform_segments(settings, job_dir, platforms=["youtube_shorts"])
    assert copy.pieces == [(0.0, 60.0), (60.0, 60.9)]
    assert manifest["status"] == "ready" and manifest["platforms"][0]["segment_count"] == 2

    monkeypatch.setattr(segments, "_copy_segment", Copy(lambda start, end: min(end, 60.6) - start if start < 60 else 0.2))
    with pytest.raises(RuntimeError, match="youtube_shorts_part_02.mp4 could not be cut"):
        segments.generate_platform_segments(settings, job_dir, platforms=["youtube_shorts"], force=True)


# ----- clips of the Jianying folder -----

@pytest.fixture
def recorded(make_job) -> Callable[..., Path]:
    """A job without a rendered video whose recording lasts ``seconds`` by its header and ``picture`` by its picture, and
    whose plan keeps ``clips``."""

    def make(*clips: tuple[float, float], seconds: float = 20.0, picture: float | None = None) -> Path:
        job = make_job(status="needs_review")
        job.source_path.write_bytes(mp4(seconds, "recording", picture=picture))
        write_json(job.job_dir / "manifest.json", {"duration_seconds": seconds, "source_path": str(job.source_path), "width": 1920, "height": 1080, "fps": 30})
        kept = [{"start": start, "end": end, "duration": end - start, "keep": True} for start, end in clips]
        write_json(job.job_dir / "cuts.json", {"duration_seconds": seconds, "clips": kept})
        write_json(job.job_dir / "transcript.json", {"segments": [{"start": clips[0][0], "end": clips[0][1], "text": "words"}]})
        return job.job_dir

    return make


def export(settings, job_dir: Path, **options) -> dict:
    return generate_project_exports(settings, job_dir, targets=["jianying"], include_clips=True, **options)


def clip(job_dir: Path, number: int) -> Path:
    return job_dir / "project_exports" / "jianying_package" / "clips" / f"clip_{number:03d}.mp4"


def test_a_clip_whose_copy_lacks_picture_is_not_delivered_and_the_last_good_one_stays(settings, recorded, monkeypatch):
    job_dir = recorded((0.0, 4.0), (10.0, 14.0))
    monkeypatch.setattr(project_exports, "_copy_segment", Copy(lambda start, end: 1.0 if start else end - start))
    with pytest.raises(RuntimeError, match=r"clip export failed: clip_002\.mp4 is not a whole copy of its clip"):
        export(settings, job_dir)
    assert read_json(job_dir / "project_export_manifest.json")["status"] == "failed"
    assert not clip(job_dir, 2).exists()

    monkeypatch.setattr(project_exports, "_copy_segment", Copy())
    assert export(settings, job_dir)["status"] == "ready"
    good = clip(job_dir, 2).read_bytes()

    monkeypatch.setattr(project_exports, "_copy_segment", Copy(lambda start, end: 1.0 if start else end - start))
    with pytest.raises(RuntimeError, match="clip export failed"):
        export(settings, job_dir, force=True)
    assert clip(job_dir, 2).read_bytes() == good
    manifest = read_json(job_dir / "project_export_manifest.json")
    assert manifest["status"] == "failed" and "jianying" not in manifest["exports"]

    copy = Copy()
    monkeypatch.setattr(project_exports, "_copy_segment", copy)
    assert export(settings, job_dir)["status"] == "ready"  # a retry repairs it
    assert copy.pieces == [(0.0, 4.0), (10.0, 14.0)]
    assert [picture_seconds(clip(job_dir, number)) for number in (1, 2)] == [4.0, 4.0]


def test_a_listed_clip_that_lacks_picture_is_copied_again_and_a_whole_one_is_used_again(settings, recorded, monkeypatch):
    job_dir = recorded((0.0, 4.0), (10.0, 14.0))
    monkeypatch.setattr(project_exports, "_copy_segment", Copy())
    export(settings, job_dir)
    # What an earlier version listed after FFmpeg ended without an error: a whole MP4 with 1 s of picture.
    clip(job_dir, 1).write_bytes(mp4(4.0, "left by an earlier version", picture=1.0))
    manifest_path = job_dir / "project_export_manifest.json"
    manifest = read_json(manifest_path)
    entry = manifest["exports"]["jianying"]["clips"][0]
    stat = clip(job_dir, 1).stat()
    entry.update(size_bytes=stat.st_size, modified_at_ns=str(stat.st_mtime_ns))
    write_json(manifest_path, manifest)

    copy = Copy()
    monkeypatch.setattr(project_exports, "_copy_segment", copy)
    assert export(settings, job_dir)["status"] == "ready"
    assert copy.pieces == [(0.0, 4.0)] and picture_seconds(clip(job_dir, 1)) == 4.0

    monkeypatch.setattr(project_exports, "_copy_segment", refuse)
    assert export(settings, job_dir)["status"] == "ready"


def test_the_last_clip_may_end_with_the_picture_of_the_recording(settings, recorded, monkeypatch):
    """The recording's picture ends 0.4 s before its sound. Its last 1 s clip has 0.6 s of picture, all there is."""
    job_dir = recorded((0.0, 4.0), (19.0, 20.0), picture=19.6)
    monkeypatch.setattr(project_exports, "_copy_segment", Copy(lambda start, end: min(end, 19.6) - start))
    assert export(settings, job_dir)["status"] == "ready"
    assert picture_seconds(clip(job_dir, 2)) == pytest.approx(0.6)
    assert not (job_dir / "final.mp4").exists()  # made from the recording alone, without a render


def test_a_clip_of_a_recording_whose_picture_ends_far_earlier_is_not_delivered(settings, recorded, monkeypatch):
    """1 s of picture and 8 s of sound: the copy holds all the picture the recording has, and still lacks 7 s of its clip.
    The render refuses that plan too."""
    job_dir = recorded((0.0, 8.0), seconds=8.0, picture=1.0)
    monkeypatch.setattr(project_exports, "_copy_segment", Copy(lambda start, end: min(end, 1.0) - start))
    with pytest.raises(RuntimeError, match="its picture is shorter than its clips"):
        export(settings, job_dir)
    assert not clip(job_dir, 1).exists()


def test_an_export_that_fails_the_same_way_again_is_reported_again(settings, recorded, monkeypatch):
    """The second attempt found the manifest of the first unchanged and returned it as if the export had been made."""
    job_dir = recorded((0.0, 4.0))
    monkeypatch.setattr(project_exports, "_copy_segment", Copy(lambda start, end: 1.0))
    for _attempt in range(2):
        with pytest.raises(RuntimeError, match="clip export failed"):
            export(settings, job_dir)
    assert read_json(job_dir / "project_export_manifest.json")["status"] == "failed"
