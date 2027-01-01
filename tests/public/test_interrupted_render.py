"""A render that does not end well leaves the last good video alone, and a damaged video is not delivered.

FFmpeg writes to a file of its own beside the video. Only a file that can be opened and whose picture lasts as long as its
clips takes the place of the last video, together with the record of its clips. Stopping the render, an encoder or disk
error, or a program that has the last video open changes nothing in the job. A video that is damaged all the same (by an
older version, or a broken copy) is refused wherever a video is delivered, also when nothing is known about its clips, and
no other video is used in its place. A whole video without a record is used as before.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import struct
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from video_automation import io_utils, publish, render, render_timeline_map, segments
from video_automation.api import _execute_managed_job_command, create_server
from video_automation.api_job_utils import job_files
from video_automation.cleanup import cleanup_jobs
from video_automation.error_advisor import advise_error
from video_automation.jobs import Job
from video_automation.render_timeline_map import media_identity, read_timeline_map, timeline_map_path
from video_automation.task_queue import QueueControlRequested

from mp4_files import START, box, index, mp4, text_of, track
from pipeline_support import read_json

DAMAGED = "The video file is damaged or incomplete"
refresh_web_preview = render._refresh_web_preview  # most tests do without the preview (see ``ffmpeg``)


WHOLE = {
    "index-first": mp4(),
    "index-last": START + box(b"mdat", bytes(4000)) + index(),
    "large-sizes": START + index() + struct.pack(">I4sQ", 1, b"mdat", 4016) + bytes(4000),
    "data-up-to-the-end": START + index() + struct.pack(">I4s", 0, b"mdat") + bytes(4000),
    "in-fragments": START + index(0, samples=0) + box(b"moof", bytes(40)) + box(b"mdat", bytes(4000)),
    "more-after-the-video": mp4() + b"\xff\xff\xff\xffnote by another program",
    "old-quicktime": box(b"wide") + box(b"mdat", bytes(4000)) + index(),
    "sound-only-track-is-longer": START + index(8.0, picture=5.0) + box(b"mdat", bytes(4000)),
    "matroska": b"\x1aE\xdf\xa3" + bytes(4000),
    "transport-stream": (b"\x47" + bytes(187)) * 20,
}
BROKEN = {
    "empty": b"",
    "other-bytes": b"not a video " * 500,
    "zeros": bytes(6000),
    "stopped-while-encoding": START + box(b"free") + struct.pack(">I4s", 0, b"mdat") + bytes(4000),
    "cut-in-the-picture": mp4()[:-2000],
    "cut-in-the-index": mp4()[:300],
    "cut-after-the-index": START + index(),
    "fragments-cut": WHOLE["in-fragments"][:-10],
    "sound-only": START + box(b"moov", track(b"soun", 8.0, 400)) + box(b"mdat", bytes(4000)),
    "no-frames": START + index(samples=0) + box(b"mdat", bytes(4000)),
}
# Whole by their parts, but the picture ends before the 8 s of the clips. An encoder that stops early still writes such a
# file, and its sound can go on; a still picture of a second track can last as long as the sound.
SHORT = {
    "too-short": mp4(5.0),
    "picture-ends-early": mp4(8.0, picture=1.0),
    "picture-ends-early-no-sound": mp4(1.0, sound=0),
    "still-track-lasts": START + box(b"moov", track(b"vide", 8.0, 2), track(b"vide", 1.0, 24), track(b"soun", 8.0, 400)) + box(b"mdat", bytes(4000)),
}
# The picture lasts as long as the clips, give or take a frame; the sound does not count.
WHOLE_PICTURE = {
    "same-length": mp4(8.0),
    "a-frame-short": mp4(7.96),
    "sound-a-little-shorter": mp4(8.0, sound=7.8),
    "sound-ends-early": mp4(8.0, sound=1.0),
    "no-sound": mp4(8.0, sound=0),
    "held-last-picture": mp4(8.04, samples=3),
    "still-track-shorter": START + box(b"moov", track(b"vide", 8.0, 240), track(b"vide", 1.0, 1), track(b"soun", 8.0, 400)) + box(b"mdat", bytes(4000)),
}
SHORT_PICTURE = r"its picture lasts \d\.\d s, its clips 8\.0 s"


# ----- a job with two kept clips, 8 seconds -----

def clip(start: float, end: float) -> dict[str, Any]:
    return {"start": start, "end": end, "duration": round(end - start, 3), "keep": True}


PLAN, OTHER_PLAN = [clip(0.0, 4.0), clip(10.0, 14.0)], [clip(4.0, 8.0), clip(10.0, 14.0)]
# A record knows its video by size and time. Two fake videos can be written in one tick of the clock, so that of the other plan
# has another size, as two encodes of different pictures have.
OF_OTHER_PLAN = mp4(8.0, "second", pad=4001)


def write_plan(job: Job, clips: list[dict[str, Any]]) -> None:
    payload = {"status": "needs_review", "duration_seconds": 20.0, "clips": clips}
    (job.job_dir / "cuts.json").write_text(json.dumps(payload), encoding="utf-8")


def spans_of(clips: list[dict[str, Any]]) -> list[tuple[float, float]]:
    return [(item["start"], item["end"]) for item in clips]


def shown(video: Path) -> list[tuple[float, float]] | None:
    record = read_timeline_map(video)
    return record and [(span["source_start"], span["source_end"]) for span in record["spans"]]


@pytest.fixture
def job(make_job) -> Job:
    job = make_job(status="needs_review")
    for name, payload in {
        "manifest.json": {"duration_seconds": 20.0, "source_path": str(job.source_path), "width": 1280, "height": 720, "fps": 30,
                          "streams": [{"codec_type": "video", "width": 1280, "height": 720}]},
        "transcript.json": {"segments": [{"start": 0.5, "end": 1.5, "text": " Hello"}, {"start": 10.5, "end": 11.5, "text": " again"}]},
    }.items():
        (job.job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    job.source_path.parent.mkdir(parents=True, exist_ok=True)
    job.source_path.write_bytes(b"the recording")
    write_plan(job, PLAN)
    return job


class FakeFFmpeg:
    """Writes what it is told to the file FFmpeg would write. ``last`` is for the run that writes the whole video."""

    def __init__(self) -> None:
        self.parts: bytes = mp4(4.0)
        self.last: bytes = mp4(8.0, "first")
        self.ends: Callable[[], None] = lambda: None  # what happens after the last one was written
        self.code = 0
        self.outputs: list[Path] = []

    def __call__(self, *args: Any, **_: Any) -> CompletedProcess:
        command = args[-1]
        output = Path(command[-1])
        self.outputs.append(output)
        if output.name.startswith("segment_") or output.name == "merged.mp4":
            output.write_bytes(self.parts)
            return CompletedProcess(command, 0, "", "")
        if self.last is not None:  # None: FFmpeg ends without having written the file
            output.write_bytes(self.last)
        self.ends()
        return CompletedProcess(command, self.code, "", "No space left on device" if self.code else "")


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch) -> FakeFFmpeg:
    fake = FakeFFmpeg()
    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", fake)
    monkeypatch.setattr(render, "run_ffmpeg_with_progress", fake)
    monkeypatch.setattr(render, "_valid_media_output", lambda settings, path: path.is_file() and path.stat().st_size > 0)  # FFprobe finds a codec
    monkeypatch.setattr(render, "_refresh_web_preview", lambda *args, **kwargs: None)
    monkeypatch.setattr(segments, "_probe_duration", lambda settings, source: 8.0)
    monkeypatch.setattr(segments, "_copy_segment", lambda settings, source, output, start, duration: output.write_bytes(source.read_bytes()))
    return fake


RENDERS = {
    "review": ("review.mp4", {}),
    "final": ("final.mp4", {"burn_subtitles": True}),
    "segmented": ("final.mp4", {}),
    "segmented-with-captions": ("final.mp4", {"burn_subtitles": True}),
    "platform-version": ("variants/bilibili.mp4", {"output_filename": "variants/bilibili.mp4"}),
}


@pytest.fixture(params=list(RENDERS))
def renders(request, settings, job) -> tuple[Path, Callable[..., Path]]:
    """The video of a render, and the render itself."""
    name, options = RENDERS[request.param]
    chosen = replace(settings, render_segment_parallel_enabled=request.param.startswith("segmented"))
    (job.job_dir / "variants").mkdir()

    def run(**extra: Any) -> Path:
        if name == "review.mp4":
            return render.render_review_video(chosen, job.job_dir, job.source_path, force=True, **extra)
        return render.render_final_video(chosen, job.job_dir, job.source_path, force=True, **options, **extra)

    return job.job_dir / name, run


def contents(job: Job) -> dict[str, tuple[bytes, int]]:
    """Every video with its record, and whatever a render writes on the way."""
    return {
        path.relative_to(job.job_dir).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in job.job_dir.rglob("*")
        if path.is_file() and (path.suffix == ".mp4" or "timeline_map" in path.name or "concat" in path.name or path.name == "final_render_preview.json")
    }


def unchanged(job: Job, before: dict[str, tuple[bytes, int]]) -> bool:
    """The same files, and the videos with the same times; a record can have been written again."""
    now = contents(job)
    return now.keys() == before.keys() and all(
        now[name][0] == before[name][0] and (now[name][1] == before[name][1] or name.endswith(".json")) for name in before
    )


def stop() -> None:
    raise QueueControlRequested("canceled")


def disk_error() -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


# ----- a render that does not end well -----

@pytest.mark.parametrize("written", [mp4(8.0, "second"), BROKEN["stopped-while-encoding"], b""], ids=["playable", "unfinished", "nothing"])
@pytest.mark.parametrize("ends", [stop, disk_error], ids=["stopped", "disk-error"])
@pytest.mark.parametrize("earlier", [True, False], ids=["earlier-video", "first-video"])
def test_a_stopped_render_changes_nothing_in_the_job(job, renders, ffmpeg, earlier, ends, written):
    video, run = renders
    if earlier:
        run()
        assert shown(video) == spans_of(PLAN)
    write_plan(job, OTHER_PLAN)
    before = contents(job)
    ffmpeg.last, ffmpeg.ends = written, ends
    with pytest.raises((QueueControlRequested, OSError)):
        run()
    assert contents(job) == before
    assert not list(job.job_dir.glob(".render*")), "nothing of the attempt stays"
    assert video.exists() is earlier
    assert (shown(video) == spans_of(PLAN)) is earlier, "the video is still known to show the clips of the last plan"


@pytest.mark.parametrize("part", ["unfinished", "failed"])
def test_a_render_stopped_in_one_of_its_parts_changes_nothing(settings, job, ffmpeg, monkeypatch, part):
    chosen = replace(settings, render_segment_parallel_enabled=True)
    render.render_final_video(chosen, job.job_dir, job.source_path)
    write_plan(job, OTHER_PLAN)
    before = contents(job)

    def stopped(_settings: Any, command: list[str], **_: Any) -> CompletedProcess:
        Path(command[-1]).write_bytes(BROKEN["stopped-while-encoding"])
        if part == "unfinished":
            stop()
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", stopped)
    with pytest.raises(RuntimeError):
        render.render_final_video(chosen, job.job_dir, job.source_path)
    assert contents(job) == before
    assert not list(job.job_dir.glob(".render*"))


def test_a_failed_encoder_changes_nothing(job, renders, ffmpeg):
    _video, run = renders
    run()
    before = contents(job)
    ffmpeg.last, ffmpeg.code = mp4(8.0, "second"), 1
    with pytest.raises(RuntimeError, match="No space left on device"):
        run()
    assert contents(job) == before


@pytest.mark.parametrize("kind", [*BROKEN, *SHORT, "missing"])
def test_a_video_that_is_not_whole_does_not_replace_the_last_one(job, renders, ffmpeg, kind):
    """FFmpeg can end without an error all the same, and FFprobe still finds the codec in most of these files."""
    _video, run = renders
    run()
    before = contents(job)
    ffmpeg.last = SHORT[kind] if kind in SHORT else BROKEN.get(kind)
    with pytest.raises(RuntimeError, match=SHORT_PICTURE if kind in SHORT else "invalid or incomplete media file"):
        run()
    assert contents(job) == before
    assert not list(job.job_dir.rglob(".rendering-*")), "nothing of the attempt stays"


@pytest.mark.parametrize("kind", list(WHOLE_PICTURE))
def test_a_whole_picture_replaces_the_last_video_whatever_the_sound_does(job, renders, ffmpeg, kind):
    video, run = renders
    run()
    ffmpeg.last = WHOLE_PICTURE[kind]
    run()
    assert video.read_bytes() == WHOLE_PICTURE[kind] and shown(video) == spans_of(PLAN)


@pytest.mark.parametrize("captions", [False, True], ids=["joined", "joined-and-captioned"])
def test_a_part_whose_picture_ends_early_is_refused_before_the_parts_are_joined(settings, job, ffmpeg, captions):
    """Joined, the next part would start after its sound, and its last picture would stand still until then."""
    chosen = replace(settings, render_segment_parallel_enabled=True)
    render.render_final_video(chosen, job.job_dir, job.source_path)
    before = contents(job)
    ffmpeg.parts = mp4(4.0, picture=1.0)
    with pytest.raises(RuntimeError, match=r"segment 00\d produced an invalid or incomplete media file: its picture lasts 1\.0 s, its clips 4\.0 s"):
        render.render_final_video(chosen, job.job_dir, job.source_path, force=True, burn_subtitles=captions)
    assert contents(job) == before
    assert not list(job.job_dir.glob(".render*"))


@pytest.mark.parametrize(("probed", "replaced"), [(8.0, True), (1.0, False), (None, False)], ids=["whole", "short", "unknown"])
def test_when_the_index_does_not_tell_the_length_of_the_picture_ffprobe_does(job, renders, ffmpeg, monkeypatch, probed, replaced):
    """A fragmented MP4 lists its samples in its fragments. A picture whose length no one can tell is not taken for whole."""
    video, run = renders
    run()
    before = contents(job)
    asked: list[str] = []
    monkeypatch.setattr(render, "_probed_picture_seconds", lambda settings, path: asked.append(path.name) or probed)
    ffmpeg.last = WHOLE["in-fragments"]
    if replaced:
        run()
        assert video.read_bytes() == WHOLE["in-fragments"]
    else:
        with pytest.raises(RuntimeError, match=SHORT_PICTURE if probed else "how long its picture lasts cannot be read"):
            run()
        assert contents(job) == before
    assert asked and all(name.startswith(".rendering-") for name in asked)


@pytest.mark.parametrize(("stdout", "code", "seconds"), [("1.000000\n", 0, 1.0), ("8.040000\n", 0, 8.04), ("N/A\n", 0, None), ("", 1, None), ("0.000000\n", 0, None)])
def test_ffprobe_is_asked_for_the_moving_picture_only(settings, tmp_path, monkeypatch, stdout, code, seconds):
    asked: list[list[str]] = []
    monkeypatch.setattr(render.subprocess, "run", lambda command, **_: asked.append(command) or CompletedProcess(command, code, stdout, ""))
    assert render._probed_picture_seconds(settings, tmp_path / "video.mp4") == seconds
    [command] = asked
    assert command[command.index("-select_streams") + 1] == "V:0", "V leaves out cover pictures"


@pytest.mark.parametrize(("error", "stage", "again"), [
    ("ffmpeg review render produced an invalid or incomplete media file: it cannot be opened. Render it again.", "render_review", "render_review"),
    (f"{DAMAGED}. Render it again.", "render_web_preview", "render_final"),
], ids=["new-video", "video-of-the-job"])
def test_the_advice_is_to_render_the_video_that_is_damaged(error, stage, again):
    advice = advise_error(error, stage=stage)
    assert (advice["code"], [(action["type"], action["stage"]) for action in advice["actions"]]) == ("render_invalid", [("rerun_stage", again)])
    assert set(advice["actions"][0]) == {"type", "label", "stage"}


@pytest.mark.parametrize("seconds", [7.6, 8.0, 8.4])
def test_small_differences_in_length_are_normal(job, renders, ffmpeg, seconds):
    video, run = renders
    ffmpeg.last = mp4(seconds)
    run()
    assert video.read_bytes() == ffmpeg.last


def test_canceling_in_the_last_moment_is_still_canceling(job, renders, ffmpeg):
    video, run = renders
    run()
    before = contents(job)
    asked: list[str] = []
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "second"), lambda: asked.append("canceled")
    with pytest.raises(QueueControlRequested):
        run(control_callback=lambda: asked[-1] if asked else None)
    assert contents(job) == before
    # Pausing is not giving up: the finished video is kept, and the queue pauses after this stage.
    asked.clear()
    ffmpeg.ends = lambda: asked.append("paused")
    run(control_callback=lambda: asked[-1] if asked else None)
    assert video.read_bytes() == ffmpeg.last


# ----- putting the new video in place -----

def test_a_video_that_is_open_in_another_program_stays(job, renders, ffmpeg, monkeypatch):
    video, run = renders
    run()
    before = contents(job)
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = mp4(8.0, "second")
    real = os.replace

    def held(source: Any, target: Any) -> None:
        if Path(target) == video:
            raise PermissionError(errno.EACCES, "The file is used by another process")
        real(source, target)

    monkeypatch.setattr(os, "replace", held)
    monkeypatch.setattr(render_timeline_map, "REPLACE_WAIT_SECONDS", 0.0, raising=False)
    with pytest.raises(RuntimeError, match="open in another program") as failure:
        run()
    assert unchanged(job, before)
    advice = advise_error(failure.value, stage="render_final")
    assert (advice["code"], advice["actions"][0]["stage"]) == ("video_in_use", "render_final")
    monkeypatch.setattr(os, "replace", real)
    run()
    assert (video.read_bytes(), shown(video)) == (ffmpeg.last, spans_of(OTHER_PLAN))


def test_a_video_is_not_replaced_without_the_record_of_its_clips(job, renders, ffmpeg, monkeypatch):
    video, run = renders
    run()
    before = contents(job)
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = mp4(8.0, "second")
    real = render_timeline_map.write_json_atomic

    def full(path: Path, payload: Any) -> None:
        if path == timeline_map_path(video):
            disk_error()
        real(path, payload)

    monkeypatch.setattr(render_timeline_map, "write_json_atomic", full)
    with pytest.raises(RuntimeError, match="No space left on device") as failure:
        run()
    assert unchanged(job, before)
    assert advise_error(failure.value)["code"] == "disk_space"


def test_a_disk_that_is_full_to_the_last_byte_does_not_cost_the_record(job, renders, ffmpeg, monkeypatch):
    """The new record was written, the video could not be replaced, and now nothing can be written any more. The last video
    must still be known to show the clips of the last plan; without a record it would pass for one of the new plan."""
    video, run = renders
    run()
    before = video.read_bytes()
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = OF_OTHER_PLAN
    record, full = timeline_map_path(video), False
    real_replace, real_json, real_bytes = os.replace, render_timeline_map.write_json_atomic, Path.write_bytes

    def replace_file(source: Any, target: Any) -> None:
        nonlocal full
        if Path(target) == video:
            full = True
            disk_error()
        real_replace(source, target)

    def write_json(path: Path, payload: Any) -> None:
        if full and path == record:
            disk_error()
        real_json(path, payload)

    def write_bytes(path: Path, content: bytes) -> int:
        if full and path == record:
            real_bytes(path, b"")  # the file is emptied before anything is written
            disk_error()
        return real_bytes(path, content)

    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(render_timeline_map, "write_json_atomic", write_json)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    with pytest.raises((RuntimeError, OSError), match="No space left on device"):
        run()
    assert (video.read_bytes(), shown(video)) == (before, spans_of(PLAN))


def test_the_video_in_place_has_its_own_record_at_any_moment(job, renders, ffmpeg, monkeypatch):
    """The program can end between any two steps; the files are looked at before and after each of them."""
    video, run = renders
    run()
    first = video.read_bytes()
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = OF_OTHER_PLAN
    seen: list[tuple[bytes, Any]] = []
    real = os.replace

    def look() -> None:
        seen.append((video.read_bytes(), shown(video)))

    def watched(source: Any, target: Any) -> None:
        look()
        real(source, target)
        look()

    monkeypatch.setattr(os, "replace", watched)
    run()
    look()
    assert (first, spans_of(PLAN)) in seen
    assert seen[-1] == (ffmpeg.last, spans_of(OTHER_PLAN))
    assert set(map(repr, seen)) == {repr((first, spans_of(PLAN))), repr((ffmpeg.last, spans_of(OTHER_PLAN)))}
    assert "previous" not in read_json(timeline_map_path(video))


def test_files_of_other_attempts_are_left_alone_and_never_shown(settings, job, renders):
    """Another program may be writing them. What a program that ended left there goes with the intermediate files."""
    _video, run = renders
    others = [".rendering-0a1b2c3d-final.mp4", "variants/.rendering-0a1b2c3d-bilibili.mp4", "segments/.partial-douyin_part_01.mp4",
              ".render_segments-0a1b2c3d/segment_000.mp4", ".render_segments/segment_000.mp4"]
    for name in others:
        (job.job_dir / name).parent.mkdir(exist_ok=True)
        (job.job_dir / name).write_bytes(BROKEN["stopped-while-encoding"])
    run()
    assert all((job.job_dir / name).exists() for name in others)
    assert not {file["name"] for file in job_files(job.job_dir)} & set(others)

    (job.job_dir / "final.mp4").write_bytes(mp4())
    job.set_status("done")
    state = {**read_json(job.job_dir / "job.json"), "updated_at": "2020-01-01T00:00:00"}
    (job.job_dir / "job.json").write_text(json.dumps(state), encoding="utf-8")
    cleanup_jobs(settings, days=1, mode="intermediates")
    assert not any((job.job_dir / name).exists() for name in others)
    assert (job.job_dir / "final.mp4").exists()


def test_the_notes_about_the_final_video_are_those_of_the_one_in_place(settings, job, ffmpeg):
    """They are read for the layout of translated videos and for where segments begin."""
    render.render_final_video(settings, job.job_dir, job.source_path, vertical=True)
    notes = job.job_dir / "final_render_preview.json"
    assert (read_json(notes)["vertical"], Path(read_json(notes)["command"][-1]).name) == (True, "final.mp4")
    before = notes.read_bytes()
    ffmpeg.ends = stop
    with pytest.raises(QueueControlRequested):
        render.render_final_video(settings, job.job_dir, job.source_path, force=True, vertical=False)
    assert notes.read_bytes() == before
    assert render_timeline_map.final_video_is_vertical(job.job_dir) is True


# ----- a new video with the size and the time of another one -----

@pytest.fixture
def twin(job, renders, ffmpeg) -> tuple[Path, Callable[..., Path]]:
    """A video in place, and the render of another plan, which ends with a file of the same size and time."""
    video, run = renders
    run()
    write_plan(job, OTHER_PLAN)
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "second"), lambda: same_time(ffmpeg.outputs[-1], video)
    return video, run


def same_time(finished: Path, video: Path) -> None:
    stat = video.stat()
    os.utime(finished, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert finished.read_bytes() != video.read_bytes()
    assert media_identity(finished, name=video.name) == media_identity(video)


def test_a_twin_and_the_last_video_have_their_own_records_at_any_moment(twin, ffmpeg, monkeypatch):
    video, run = twin
    first, time = video.read_bytes(), video.stat().st_mtime
    seen: list[tuple[bytes, Any]] = []
    real = os.replace

    def watched(source: Any, target: Any) -> None:
        seen.append((video.read_bytes(), shown(video)))
        real(source, target)
        seen.append((video.read_bytes(), shown(video)))

    monkeypatch.setattr(os, "replace", watched)
    run()
    assert (video.read_bytes(), shown(video)) == (ffmpeg.last, spans_of(OTHER_PLAN))
    assert {repr(state) for state in seen} == {repr((first, spans_of(PLAN))), repr((ffmpeg.last, spans_of(OTHER_PLAN)))}
    if video.name in ("final.mp4", "review.mp4"):  # packages and segments note the time of their video in whole seconds
        assert int(video.stat().st_mtime) > int(time)


@pytest.mark.parametrize("restored", [True, False], ids=["record-restored", "record-not-restored"])
def test_a_twin_that_does_not_take_its_place_leaves_the_last_video_outdated(settings, job, twin, ffmpeg, monkeypatch, restored):
    video, run = twin
    before, during = (video.read_bytes(), video.stat().st_mtime_ns), []
    real_replace, real_json = os.replace, render_timeline_map.write_json_atomic

    def held(source: Any, target: Any) -> None:
        if Path(target) == video:
            during.append(shown(video))
            disk_error()
        real_replace(source, target)

    def write_json(path: Path, payload: Any) -> None:
        if during and not restored and path == timeline_map_path(video):
            disk_error()
        real_json(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", held)
        patch.setattr(render_timeline_map, "write_json_atomic", write_json)
        with pytest.raises(RuntimeError, match="No space left on device"):
            run()
    assert during == [spans_of(PLAN)]
    assert ((video.read_bytes(), video.stat().st_mtime_ns), shown(video)) == (before, spans_of(PLAN))
    if video.name in ("final.mp4", "review.mp4"):
        for force in (False, True):
            with pytest.raises(RuntimeError, match="does not match the current clips"):
                publish.generate_publish_package(settings, job.job_dir, force=force)
        execute(settings, job, "generate_project_export", targets=["jianying"])
        assert not (job.job_dir / "project_exports" / "jianying_package" / video.name).exists()
    run()
    assert (video.read_bytes(), shown(video)) == (ffmpeg.last, spans_of(OTHER_PLAN))


def test_a_waiting_twin_says_nothing_about_a_video_without_a_record(twin, monkeypatch):
    """Such a video is used as before, but not as one that is known to show the new clips."""
    video, run = twin
    timeline_map_path(video).unlink()
    during = []

    def held(*_: Any) -> None:
        during.append(shown(video))
        disk_error()

    monkeypatch.setattr(render_timeline_map, "_replace", held)
    with pytest.raises(RuntimeError, match="No space left on device"):
        run()
    assert during == [None] and shown(video) is None


@pytest.mark.parametrize("known", ["in-place", "one-video-ago", "replaced-by-one-with-a-record", "of-a-removed-video"])
def test_a_video_without_a_record_does_not_get_the_one_of_another(job, monkeypatch, known):
    """The record file can still know a video that is not there any more."""
    video, finished = job.job_dir / "web_preview.mp4", job.job_dir / "finished.mp4"

    def put(text: str, clips: Any, pad: int = 4000) -> None:
        finished.write_bytes(mp4(8.0, text, pad=pad))
        render_timeline_map.put_in_place(finished, video, clips and render_timeline_map.clip_record(clips))

    put("first", PLAN)
    first, time = media_identity(video), video.stat().st_mtime_ns
    if known == "one-video-ago":
        put("between", None, pad=4020)
    elif known == "replaced-by-one-with-a-record":
        real, written = render_timeline_map.write_json_atomic, []

        def once(path: Path, payload: Any) -> None:
            if written:
                disk_error()  # the record of the first video cannot be dropped after it was replaced
            written.append(real(path, payload))

        with monkeypatch.context() as patch:
            patch.setattr(render_timeline_map, "write_json_atomic", once)
            put("between", OTHER_PLAN, pad=4020)
        assert shown(video) == spans_of(OTHER_PLAN) and read_json(timeline_map_path(video))["previous"]["media"] == first
    elif known == "of-a-removed-video":
        video.unlink()

    finished.write_bytes(mp4(8.0, "second"))
    os.utime(finished, ns=(time, time))
    assert media_identity(finished, name=video.name) == first
    render_timeline_map.put_in_place(finished, video, None)
    assert (video.read_bytes(), read_timeline_map(video)) == (mp4(8.0, "second"), None)


@pytest.mark.parametrize("name", ["final.mp4", "web_preview.mp4"])
@pytest.mark.parametrize("system", ["rounds-down", "rounds-up", "ignores-it", "denies-it"])
def test_the_file_system_decides_which_times_a_twin_can_get(job, monkeypatch, name, system):
    video, finished = job.job_dir / name, job.job_dir / "finished.mp4"
    even, two, real = 1_790_000_000_000_000_000, 2_000_000_000, os.utime
    finished.write_bytes(mp4(8.0, "first"))
    real(finished, ns=(even, even))
    render_timeline_map.put_in_place(finished, video, render_timeline_map.clip_record(PLAN))
    finished.write_bytes(mp4(8.0, "second"))
    real(finished, ns=(even - 5 * two, even))
    before = contents(job)
    record = render_timeline_map.clip_record(OTHER_PLAN) if name == "final.mp4" else None

    def utime(path: Any, *, ns: tuple[int, int]) -> None:
        assert ns[0] == finished.stat().st_atime_ns, "when the file was last read stays as it is"
        if system == "denies-it":
            raise PermissionError(errno.EPERM, "Operation not permitted")
        if system != "ignores-it":
            real(path, ns=(ns[0], (ns[1] + (two - 1 if system == "rounds-up" else 0)) // two * two))

    monkeypatch.setattr(os, "utime", utime)
    if system.startswith("rounds"):
        render_timeline_map.put_in_place(finished, video, record)
        assert video.stat().st_mtime_ns == even + (two if name == "final.mp4" else -two)
    else:
        with pytest.raises(RuntimeError, match="could not be given another time"):
            render_timeline_map.put_in_place(finished, video, record)
        assert contents(job) == before and shown(video) == spans_of(PLAN)
        finished.write_bytes(mp4(8.0, "second"))  # rendered again, it has a time of its own
        render_timeline_map.put_in_place(finished, video, record)
    assert (video.read_bytes(), shown(video)) == (mp4(8.0, "second"), record and spans_of(OTHER_PLAN))


def test_what_was_made_from_the_last_video_is_not_taken_for_that_of_its_twin(settings, job, ffmpeg):
    video, preview = job.job_dir / "final.mp4", job.job_dir / "web_preview.mp4"
    render.render_final_video(settings, job.job_dir, job.source_path)
    time = video.stat().st_mtime_ns  # a slow clock gives the preview the same one
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "preview of the first"), lambda: os.utime(ffmpeg.outputs[-1], ns=(time, time))
    render.render_web_preview(settings, job.job_dir)
    for command in ("generate_segments", "generate_publish_package"):
        execute(settings, job, command, platforms=["douyin"])
    write_plan(job, OTHER_PLAN)
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "second"), lambda: same_time(ffmpeg.outputs[-1], video)
    render.render_final_video(settings, job.job_dir, job.source_path)
    assert {"publish_package.json", "segments_manifest.json", "web_preview.mp4"} <= set(marked(job))

    ffmpeg.last, ffmpeg.ends = mp4(8.0, "preview of the second"), lambda: None
    render.render_web_preview(settings, job.job_dir)
    assert (preview.read_bytes(), shown(preview)) == (ffmpeg.last, spans_of(OTHER_PLAN))
    package = publish.generate_publish_package(settings, job.job_dir, platforms=["douyin"])
    assert package["source_video"]["modified_at"] == int(video.stat().st_mtime) and not package["segments_manifest"]


def test_the_time_of_a_twin_preview_does_not_hide_the_next_video(settings, job, ffmpeg):
    """A preview is made again when it is older than its video, so it must never look younger than it is."""
    preview = job.job_dir / "web_preview.mp4"
    render.render_final_video(settings, job.job_dir, job.source_path)
    ffmpeg.last = mp4(8.0, "preview 1")
    render.render_web_preview(settings, job.job_dir)
    time = preview.stat().st_mtime_ns
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "preview 2"), lambda: same_time(ffmpeg.outputs[-1], preview)
    render.render_web_preview(settings, job.job_dir, force=True)
    assert text_of(preview.read_bytes()) == "preview 2" and time - 1_000_000_000 < preview.stat().st_mtime_ns < time

    ffmpeg.last, ffmpeg.ends = mp4(8.0, "third"), lambda: os.utime(ffmpeg.outputs[-1], ns=(time, time + 1_000_000))
    render.render_final_video(settings, job.job_dir, job.source_path, force=True)
    ffmpeg.last, ffmpeg.ends = mp4(8.0, "preview 3"), lambda: None
    render.render_web_preview(settings, job.job_dir)
    assert text_of(preview.read_bytes()) == "preview 3"


def test_any_other_video_keeps_its_own_time(renders, ffmpeg):
    video, run = renders
    run()
    time = video.stat().st_mtime_ns + 5_000_000
    for content in (mp4(8.0, "second"), OF_OTHER_PLAN):  # one size and another time, then another size and one time
        ffmpeg.last, ffmpeg.ends = content, lambda: os.utime(ffmpeg.outputs[-1], ns=(time, time))
        run()
        assert (video.read_bytes(), video.stat().st_mtime_ns) == (content, time)


# ----- a record that another program has open -----

class Locked:
    """The record of a video cannot be read ``left`` more times. Time passes only where the app waits."""

    def __init__(self, video: Path, monkeypatch, left: int = 0, known: str = "") -> None:
        self.path, self.left, self.reads, self.waited = timeline_map_path(video), left, 0, 0.0
        self.error = OSError(errno.EIO, "Input/output error") if known == "disk-error" else PermissionError(errno.EACCES, "Permission denied")
        real = Path.open

        def opened(path: Path, mode: str = "r", *args: Any, **options: Any) -> Any:
            if path == self.path and "r" in mode:
                self.reads += 1
                if self.left > 0:
                    self.left -= 1
                    raise self.error
            return real(path, mode, *args, **options)

        def sleep(seconds: float) -> None:
            self.waited += seconds

        monkeypatch.setattr(Path, "open", opened)
        monkeypatch.setattr(render_timeline_map, "time", SimpleNamespace(monotonic=lambda: self.waited, sleep=sleep))


KNOWN = pytest.mark.parametrize("known", ["in-place", "of-a-removed-video", "of-two-videos", "disk-error"])
RECORDED = pytest.mark.parametrize("clips", [None, OTHER_PLAN], ids=["without-a-record", "with-one"])


@pytest.fixture(params=["final.mp4", "web_preview.mp4"])
def first(request, job) -> Path:
    """A video of the first plan with its record."""
    video, finished = job.job_dir / request.param, job.job_dir / "finished.mp4"
    finished.write_bytes(mp4(8.0, "first"))
    render_timeline_map.put_in_place(finished, video, render_timeline_map.clip_record(PLAN))
    return video


def second_of(video: Path, known: str = "in-place") -> Path:
    """A finished video that has the size and the time of the one the record file knows, and what else is there."""
    finished = video.with_name("finished.mp4")
    finished.write_bytes(mp4(8.0, "second"))
    same_time(finished, video)
    if known == "of-a-removed-video":
        video.unlink()
    elif known == "of-two-videos":  # the first one was replaced, and its record could not be dropped any more
        between = video.with_name("between.mp4")
        between.write_bytes(OF_OTHER_PLAN)
        os.replace(between, video)
        old = read_json(timeline_map_path(video))
        record = {"version": 1, "media": media_identity(video), **render_timeline_map.clip_record(OTHER_PLAN), "previous": old}
        timeline_map_path(video).write_text(json.dumps(record), encoding="utf-8")
        assert shown(video) == spans_of(OTHER_PLAN)
    return finished


@KNOWN
@RECORDED
def test_a_record_that_cannot_be_read_for_a_moment_is_waited_for(first, monkeypatch, clips, known):
    finished = second_of(first, known)
    locked = Locked(first, monkeypatch, 3, known)
    render_timeline_map.put_in_place(finished, first, clips and render_timeline_map.clip_record(clips))
    assert (first.read_bytes(), shown(first)) == (mp4(8.0, "second"), clips and spans_of(clips))
    assert 0 < locked.waited < 1


@pytest.mark.parametrize("ending", ["held", "canceled"])
@KNOWN
@RECORDED
def test_a_record_that_stays_unreadable_keeps_the_last_video_and_its_record(job, first, monkeypatch, clips, known, ending):
    finished = second_of(first, known)
    record = clips and render_timeline_map.clip_record(clips)
    before, says = {name: state for name, state in contents(job).items() if name != "finished.mp4"}, shown(first)
    locked = Locked(first, monkeypatch, 10**6, known)

    def check() -> None:
        if ending == "canceled" and locked.waited > 0.3:
            stop()

    with pytest.raises(QueueControlRequested if ending == "canceled" else RuntimeError) as failure:
        render_timeline_map.put_in_place(finished, first, record, check=check)
    if ending == "canceled":
        assert locked.waited < 0.5
    else:
        assert render_timeline_map.RECORD_WAIT_SECONDS <= locked.waited < render_timeline_map.RECORD_WAIT_SECONDS + 0.2
        assert timeline_map_path(first).name in str(failure.value) and str(job.job_dir) not in str(failure.value)
        assert advise_error(failure.value)["code"] == ("generic" if known == "disk-error" else "video_in_use")

    locked.left = 0
    assert {name: state for name, state in contents(job).items() if name != "finished.mp4"} == before
    assert shown(first) == says == {"of-a-removed-video": None, "of-two-videos": spans_of(OTHER_PLAN)}.get(known, spans_of(PLAN))
    render_timeline_map.put_in_place(finished, first, record)
    assert (first.read_bytes(), shown(first)) == (mp4(8.0, "second"), clips and spans_of(clips))


def test_a_record_that_could_not_be_read_at_first_is_put_back(first, monkeypatch):
    """The new video cannot take its place after all: the record of the last one must not be lost."""
    before = read_json(timeline_map_path(first))
    finished = first.with_name("finished.mp4")
    finished.write_bytes(OF_OTHER_PLAN)
    Locked(first, monkeypatch, 2)
    during = []

    def held(*_: Any) -> None:
        during.append(shown(first))
        disk_error()

    monkeypatch.setattr(render_timeline_map, "_replace", held)
    with pytest.raises(RuntimeError, match="No space left on device"):
        render_timeline_map.put_in_place(finished, first, render_timeline_map.clip_record(OTHER_PLAN))
    assert during == [spans_of(PLAN)] and shown(first) == spans_of(PLAN)
    assert read_json(timeline_map_path(first)) == before


@pytest.mark.parametrize("content", ["readable", "none", "broken", "not-text", "a-list"])
@RECORDED
def test_nothing_is_waited_for_when_the_record_can_be_read_or_is_not_there(first, monkeypatch, clips, content):
    path, finished = timeline_map_path(first), second_of(first)
    if content == "none":
        path.unlink()
    elif content != "readable":
        path.write_bytes({"broken": b'{"version": 1', "not-text": b"\xff\xfe\x00", "a-list": b"[1]"}[content])
    locked = Locked(first, monkeypatch)
    render_timeline_map.put_in_place(finished, first, clips and render_timeline_map.clip_record(clips))
    assert locked.reads and not locked.waited
    assert (first.read_bytes(), shown(first)) == (mp4(8.0, "second"), clips and spans_of(clips))


def test_everybody_else_still_gets_an_answer_at_once(job, first, monkeypatch):
    locked = Locked(first, monkeypatch, 1)
    assert (read_timeline_map(first), locked.reads, locked.waited) == (None, 1, 0.0)
    highlight, finished = job.job_dir / "highlight.mp4", job.job_dir / "finished.mp4"  # there are no records of highlights
    finished.write_bytes(mp4(8.0, "highlight"))
    render_timeline_map.put_in_place(finished, highlight, None)
    assert (text_of(highlight.read_bytes()), locked.reads, locked.waited) == ("highlight", 1, 0.0)


def test_a_preview_that_cannot_be_replaced_does_not_fail_the_final_video(settings, job, ffmpeg, monkeypatch):
    monkeypatch.setattr(render, "_refresh_web_preview", refresh_web_preview)
    video, preview, notes = (job.job_dir / name for name in ("final.mp4", "web_preview.mp4", "web_preview.json"))
    render.render_final_video(settings, job.job_dir, job.source_path)
    assert (shown(video), shown(preview), read_json(notes)["status"]) == (spans_of(PLAN), spans_of(PLAN), "done")
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in (preview, timeline_map_path(preview))]
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = OF_OTHER_PLAN
    locked = Locked(preview, monkeypatch, 10**6)
    assert render.render_final_video(settings, job.job_dir, job.source_path) == video
    assert (video.read_bytes(), shown(video)) == (OF_OTHER_PLAN, spans_of(OTHER_PLAN))
    failed = read_json(notes)
    assert failed["status"] == "failed" and "is open in another program" in failed["error"] and str(job.job_dir) not in failed["error"]

    locked.left = 0
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in (preview, timeline_map_path(preview))] == before
    assert shown(preview) == spans_of(PLAN) and marked(job).keys() == {"web_preview.mp4", "web_preview_timeline_map.json"}
    os.utime(preview, ns=(0, video.stat().st_mtime_ns - 1_000_000))  # the clock of a fast test can stand still
    render.render_final_video(settings, job.job_dir, job.source_path)  # the video is there: only its preview is made
    assert (preview.read_bytes(), shown(preview), read_json(notes)["status"]) == (OF_OTHER_PLAN, spans_of(OTHER_PLAN), "done")


# ----- web_preview.json, which only describes the preview, open in another program -----

@pytest.fixture
def notes_held(job, monkeypatch) -> set[str]:
    """The states that cannot be written to web_preview.json: another program has it open at that moment."""
    held: set[str] = set()
    real = os.replace

    def replace_file(source: Any, target: Any) -> None:
        if Path(target) == job.job_dir / "web_preview.json" and read_json(Path(source))["status"] in held:
            raise PermissionError(errno.EACCES, "Permission denied", str(source), None, str(target))
        real(source, target)

    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(io_utils, "time", SimpleNamespace(sleep=lambda seconds: None))
    return held


HELD = pytest.mark.parametrize("states", [["ready"], ["done"], ["ready", "done"]], ids="+".join)


@pytest.fixture
def previewed(settings, job, ffmpeg, monkeypatch) -> tuple[Path, Path]:
    """The final video of the first plan with its preview; the next ones are of another plan."""
    monkeypatch.setattr(render, "_refresh_web_preview", refresh_web_preview)
    render.render_final_video(settings, job.job_dir, job.source_path)
    video, preview = job.job_dir / "final.mp4", job.job_dir / "web_preview.mp4"
    assert (shown(video), shown(preview), marked(job)) == (spans_of(PLAN), spans_of(PLAN), {})
    write_plan(job, OTHER_PLAN)
    ffmpeg.last = OF_OTHER_PLAN
    return video, preview


def pair(preview: Path) -> list[tuple[bytes, int]]:
    return [(path.read_bytes(), path.stat().st_mtime_ns) for path in (preview, timeline_map_path(preview))]


def preview_fails(ffmpeg: FakeFFmpeg) -> None:
    ffmpeg.ends = lambda: setattr(ffmpeg, "code", int("web_preview" in ffmpeg.outputs[-1].name))


@HELD
def test_a_final_video_and_its_preview_do_not_fail_for_the_notes(settings, job, previewed, notes_held, caplog, states):
    video, preview = previewed
    notes_held.update(states)
    assert render.render_final_video(settings, job.job_dir, job.source_path) == video
    assert [(path.read_bytes(), shown(path)) for path in previewed] == [(OF_OTHER_PLAN, spans_of(OTHER_PLAN))] * 2
    assert marked(job) == {} and not list(job.job_dir.glob("*.tmp")) and not list(job.job_dir.glob(".web_preview*"))
    warnings = [record.getMessage() for record in caplog.records if "web_preview.json" in record.getMessage()]
    assert [state for state in ("ready", "done") for text in warnings if state in text] == states and len(warnings) == len(states)
    assert str(job.job_dir) not in caplog.text


def test_a_failed_preview_whose_notes_are_held_does_not_fail_the_final_video(settings, job, previewed, notes_held, ffmpeg, caplog):
    video, preview = previewed
    before = pair(preview)
    preview_fails(ffmpeg)
    notes_held.add("failed")
    assert render.render_final_video(settings, job.job_dir, job.source_path) == video
    assert (video.read_bytes(), shown(video), pair(preview)) == (OF_OTHER_PLAN, spans_of(OTHER_PLAN), before)
    assert marked(job).keys() == {"web_preview.mp4", "web_preview_timeline_map.json"}, "the last preview does not pass for the new one"
    assert "failed" in caplog.text and str(job.job_dir) not in caplog.text


@pytest.fixture
def run_renders(run_job, fake_media, job, monkeypatch) -> Callable[..., Job]:
    """The stages of a rerun as the worker runs them: final video and preview are stages of their own."""
    fake_media.hooks.update(render_final_video=render.render_final_video, render_web_preview=render.render_web_preview)

    def run(*stages: str, **options: Any) -> Job:
        job.set_status("queued")
        return run_job(job, selected_stages=list(stages), expand_selected_dependencies=False, render_final_enabled=True, force=True, **options)

    return run


@HELD
def test_a_job_does_not_fail_for_the_notes_of_its_preview(job, previewed, notes_held, run_renders, states):
    video, preview = previewed
    notes_held.update(states)
    run_renders("render_final", "render_web_preview")
    assert (job.status, job.error) == ("done", None)
    assert [(path.read_bytes(), shown(path)) for path in previewed] == [(OF_OTHER_PLAN, spans_of(OTHER_PLAN))] * 2

    notes_held.clear()
    before = video.read_bytes(), video.stat().st_mtime_ns
    run_renders("render_web_preview", completion_status="needs_review")
    assert (job.status, (video.read_bytes(), video.stat().st_mtime_ns)) == ("needs_review", before)
    assert (shown(preview), read_json(job.job_dir / "web_preview.json")["status"]) == (spans_of(OTHER_PLAN), "done")


@pytest.mark.parametrize("held", [[], ["ready", "done"]], ids=["free", "held"])
def test_a_preview_that_really_fails_is_still_a_failure_of_its_stage(job, previewed, notes_held, run_renders, ffmpeg, held):
    video, preview = previewed
    before = pair(preview)
    notes_held.update(held)
    preview_fails(ffmpeg)
    run_renders("render_final", "render_web_preview")
    assert job.status == "failed" and "ffmpeg web preview render failed: No space left on device" in job.error
    assert (shown(video), pair(preview)) == (spans_of(OTHER_PLAN), before)


@pytest.mark.parametrize("held", [[], ["ready", "done"]], ids=["free", "held"])
def test_a_canceled_preview_is_still_canceled(job, previewed, notes_held, run_renders, ffmpeg, held):
    video, preview = previewed
    before = pair(preview)
    notes_held.update(held)
    ffmpeg.ends = lambda: stop() if "web_preview" in ffmpeg.outputs[-1].name else None
    with pytest.raises(QueueControlRequested):
        run_renders("render_final", "render_web_preview")
    assert (job.status, shown(video), pair(preview)) == ("canceled", spans_of(OTHER_PLAN), before)


@pytest.mark.parametrize("state", ["ready", "done"])
def test_a_full_disk_is_not_taken_for_a_held_file(settings, job, previewed, monkeypatch, state):
    real = render.write_json_atomic

    def full(path: Path, payload: Any) -> None:
        if path.name == "web_preview.json" and payload["status"] == state:
            disk_error()
        real(path, payload)

    monkeypatch.setattr(render, "write_json_atomic", full)
    with pytest.raises(OSError, match="No space left on device"):
        render.render_web_preview(settings, job.job_dir, force=True)


def test_a_held_timeline_still_keeps_the_last_preview_when_the_notes_are_held_too(settings, job, previewed, notes_held, monkeypatch):
    video, preview = previewed
    before = pair(preview)
    notes_held.update(["ready", "done", "failed"])
    locked = Locked(preview, monkeypatch, 10**6)
    assert render.render_final_video(settings, job.job_dir, job.source_path) == video
    locked.left = 0
    assert (shown(video), pair(preview)) == (spans_of(OTHER_PLAN), before)


# ----- what counts as a video -----

@pytest.mark.parametrize("kind", list(WHOLE))
def test_a_whole_video_without_a_record_is_delivered(settings, job, api, kind):
    """A video of an older version, or one that was copied into the job."""
    (job.job_dir / "final.mp4").write_bytes(WHOLE[kind])
    assert api("POST", f"/jobs/{job.job_dir.name}/publish/package", {"platforms": ["douyin"]})[0] == 202
    package = publish.generate_publish_package(settings, job.job_dir, platforms=["douyin"])
    assert package["source_video"]["name"] == "final.mp4"
    assert marked(job) == {}


def test_a_video_that_takes_the_place_of_a_damaged_one_is_looked_at_again(tmp_path):
    """Also when both have the same size and the same time, which on Linux moves in steps of some milliseconds."""
    from video_automation.video_check import video_problem

    video, other = tmp_path / "final.mp4", tmp_path / "other.mp4"
    video.write_bytes(BROKEN["no-frames"])
    other.write_bytes(mp4())
    stat = video.stat()
    os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert (other.stat().st_size, other.stat().st_mtime_ns) == (stat.st_size, stat.st_mtime_ns)
    assert video_problem(video) == "no_picture"
    os.replace(other, video)
    assert video_problem(video) is None


@pytest.fixture(params=[*BROKEN, *SHORT])
def damaged(request, settings, job, ffmpeg) -> str:
    """A final video that was good and delivered, then damaged; the review video is still good."""
    render.render_review_video(settings, job.job_dir, job.source_path)
    render.render_final_video(settings, job.job_dir, job.source_path)
    for command in ("generate_segments", "generate_publish_package"):
        execute(settings, job, command, platforms=["douyin"])
    execute(settings, job, "generate_project_export", targets=["jianying"])
    assert marked(job) == {}
    damage(job.job_dir / "final.mp4", SHORT[request.param] if request.param in SHORT else BROKEN[request.param])
    return request.param


def damage(video: Path, content: bytes) -> None:
    """Change the file, not what its record says about it, as a file system does that lost the end of it."""
    other = video.with_name("damaged.tmp")  # some have the size of the whole file: a file of its own is told apart at once
    other.write_bytes(content)
    os.replace(other, video)
    stat, path = video.stat(), timeline_map_path(video)
    record = read_json(path)
    record["media"].update(size_bytes=stat.st_size, modified_at_ns=str(stat.st_mtime_ns))
    path.write_text(json.dumps(record), encoding="utf-8")


@pytest.fixture
def api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        client = AuthenticatedConnection(server, timeout=10)
        try:
            client.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    call.address = server.server_address
    call.token = server.session_token
    try:
        yield call
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def execute(settings, job: Job, command: str, **payload: Any) -> None:
    """Run a queued command the way the queue worker does."""
    _execute_managed_job_command(settings, job, command, payload, control_callback=lambda: None)


def marked(job: Job) -> dict[str, str]:
    return {file["name"]: file["earlier_reason"] for file in job_files(job.job_dir) if file.get("from_earlier_plan")}


def test_a_damaged_video_is_refused_and_no_other_one_is_used(settings, job, api, damaged):
    """Every way out, with the output of the good video still there, and when it is asked for again."""
    name = job.job_dir.name
    for path, command in (("publish/package", "generate_publish_package"), ("segments/generate", "generate_segments")):
        for force in (False, True):
            payload = {"platforms": ["douyin"], "force": force}
            status, body = api("POST", f"/jobs/{name}/{path}", payload)
            assert (status, body["error"]["code"], body["error"]["action"]) == (409, "render_invalid", "rerun_render")
            with pytest.raises(RuntimeError, match=DAMAGED):
                execute(settings, job, command, **payload)
    status, body = api("POST", "/api/v1/publish-attempts", {"job_id": name, "provider": "bilibili"})
    assert (status, body["error"]["code"]) == (409, "render_invalid")
    status, body = api("POST", f"/jobs/{name}/approve", {})
    assert status == 409 and [item["code"] for item in body["error"]["details"]["blocking"]] == ["render_invalid"]
    assert api("GET", "/publish/packages")[1]["items"] == []
    assert read_json(job.job_dir / "job.json")["status"] == "needs_review"


def test_a_damaged_video_is_shown_as_damaged(settings, job, damaged, ffmpeg):
    reasons = marked(job)
    assert reasons["final.mp4"] == "render_invalid"
    assert {"publish_package.json", "segments_manifest.json"} <= set(reasons), "they were made from it"
    assert not {"review.mp4", "cuts.json", "transcript.json"} & set(reasons)

    render.render_final_video(settings, job.job_dir, job.source_path)  # not forced: a damaged video is not reused
    assert (job.job_dir / "final.mp4").read_bytes() == ffmpeg.last
    for command in ("generate_segments", "generate_publish_package"):
        execute(settings, job, command, platforms=["douyin"])
    execute(settings, job, "generate_project_export", targets=["jianying"])
    assert marked(job) == {}


def test_exports_do_without_a_damaged_video(settings, job, damaged):
    """The recording and the clips are enough for both; only a timeline that has to play the rendered video needs it."""
    folder = job.job_dir / "project_exports" / "jianying_package"
    assert (folder / "final.mp4").exists()
    execute(settings, job, "generate_project_export", targets=["premiere", "jianying"])
    assert not (folder / "final.mp4").exists()
    assert (folder / "review.mp4").read_bytes() == (job.job_dir / "review.mp4").read_bytes()
    assert job.source_path.name in (job.job_dir / "project_exports" / "premiere" / "premiere_timeline.xml").read_text("utf-8")
    job.source_path.unlink()
    with pytest.raises(RuntimeError, match=DAMAGED):
        execute(settings, job, "generate_project_export", targets=["premiere"], force=True)


@pytest.mark.parametrize("plan", ["other", "none", "empty"])
def test_a_damaged_video_is_refused_whatever_is_known_about_its_clips(settings, job, api, plan):
    (job.job_dir / "final.mp4").write_bytes(BROKEN["cut-in-the-picture"])
    if plan == "none":
        (job.job_dir / "cuts.json").unlink()
    else:
        write_plan(job, OTHER_PLAN if plan == "other" else [])
    status, body = api("POST", f"/jobs/{job.job_dir.name}/publish/package", {"platforms": ["douyin"]})
    assert (status, body["error"]["code"]) == (409, "cut_plan_empty" if plan == "empty" else "render_invalid")
    assert marked(job)["final.mp4"] == ("cut_plan_empty" if plan == "empty" else "render_invalid")


def test_the_only_video_being_damaged_is_not_the_same_as_having_none(job, api):
    status, _ = api("POST", f"/jobs/{job.job_dir.name}/publish/package", {"platforms": ["douyin"]})
    assert status == 202
    body = api("POST", f"/jobs/{job.job_dir.name}/approve", {})[1]
    assert [item["code"] for item in body["error"]["details"]["blocking"]] == ["render_missing"]
    (job.job_dir / "review.mp4").write_bytes(b"")
    body = api("POST", f"/jobs/{job.job_dir.name}/approve", {})[1]
    assert [item["code"] for item in body["error"]["details"]["blocking"]] == ["render_invalid"]


def test_other_damaged_videos_are_marked_too(settings, job):
    render.render_final_video(settings, job.job_dir, job.source_path)
    names = ["review.mp4", "web_preview.mp4", "highlight.mp4", "final_translated_en.mp4", "variants/bilibili.mp4", "segments/douyin_part_01.mp4"]
    for name in names:
        (job.job_dir / name).parent.mkdir(exist_ok=True)
        (job.job_dir / name).write_bytes(BROKEN["cut-in-the-picture"])
    assert marked(job) == dict.fromkeys(names, "render_invalid")


def test_a_segment_that_was_cut_only_in_part_is_not_used(settings, job, monkeypatch):
    render.render_final_video(settings, job.job_dir, job.source_path)
    part = job.job_dir / "segments" / "douyin_part_01.mp4"
    whole = segments._copy_segment
    monkeypatch.setattr(segments, "_copy_segment", lambda settings, source, output, start, duration: output.write_bytes(BROKEN["cut-in-the-picture"]))
    with pytest.raises(RuntimeError, match="could not be cut"):
        execute(settings, job, "generate_segments", platforms=["douyin"])
    assert list(part.parent.iterdir()) == []
    monkeypatch.setattr(segments, "_copy_segment", whole)
    execute(settings, job, "generate_segments", platforms=["douyin"])
    good = part.read_bytes()
    part.write_bytes(good[:-100])  # listed, but damaged since
    execute(settings, job, "generate_segments", platforms=["douyin"])
    assert part.read_bytes() == good


def test_the_small_copy_for_the_page_is_not_made_from_another_video(settings, job, damaged):
    with pytest.raises(RuntimeError, match=DAMAGED):
        render.render_web_preview(settings, job.job_dir, force=True)
    assert not (job.job_dir / "web_preview.mp4").exists()


# ----- a player that has the video open -----

def test_a_video_can_be_replaced_while_a_player_holds_it(job, api):
    """A paused player keeps its connection open. It must neither keep the new video out nor get parts of both."""
    video = job.job_dir / "final.mp4"
    size = 24 * 1024 * 1024  # more than the system keeps for a connection nobody reads from
    video.write_bytes(b"a" * size)
    with socket.create_connection(api.address, timeout=10) as player:
        player.sendall(f"GET /jobs/{job.job_dir.name}/files/final.mp4 HTTP/1.1\r\nHost: 127.0.0.1:{api.address[1]}\r\nAuthorization: Bearer {api.token}\r\nConnection: close\r\n\r\n".encode())
        answer = player.recv(65536)
        assert answer.startswith(b"HTTP/1.") and b"200" in answer[:20]
        new = video.with_name("new.mp4")
        new.write_bytes(b"b" * size)
        deadline = threading.Event()
        for _ in range(100):  # the server may be reading a piece at this moment
            try:
                os.replace(new, video)
                break
            except PermissionError:
                deadline.wait(0.02)
        assert not new.exists(), "the open connection kept the video from being replaced"
        while True:
            try:
                piece = player.recv(1024 * 1024)
            except ConnectionError:
                break
            if not piece:
                break
            answer += piece
    body = answer.partition(b"\r\n\r\n")[2]
    assert set(body) == {ord("a")} and len(body) < size
