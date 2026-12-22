"""A project folder follows what it was made from: the transcript, the clips, the video, the covers and the settings.

Project exports were reused as long as cuts.json was the same, and a file that existed was not written again. A corrected
transcript or a new final.mp4 under the same name did not reach the folder, while the export was called ready. Now an
export that is not forced writes exactly the files of which an input changed, removes what the job does not have any more,
and keeps the rest. An export that failed or was stopped is never listed as current.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import api_job_utils, project_exports
from video_automation.api_job_utils import job_files
from video_automation.project_exports import generate_project_exports

from mp4_files import mp4, mp4_of, text_of
from pipeline_support import read_json, write_clip_timeline_map

A, B = (0.0, 4.0), (10.0, 14.0)
TEXT = [(0.5, 3.5, "first words"), (10.5, 13.5, "second words")]
PREMIERE = {"premiere/premiere_timeline.xml", "premiere/premiere_subtitles.srt", "premiere/README_IMPORT.txt"}
PACKAGE = {f"jianying_package/{name}" for name in ("subtitles.srt", "clips.json", "README_IMPORT.txt", "final.mp4", "cover_vertical.jpg", "metadata.json")}
SUBTITLES = {"premiere/premiere_subtitles.srt", "jianying_package/subtitles.srt"}


def write_plan(job_dir: Path, *clips: tuple[float, float], **extra: Any) -> None:
    kept = [{"start": start, "end": end, "duration": end - start, "keep": True} for start, end in clips]
    (job_dir / "cuts.json").write_text(json.dumps({"duration_seconds": 20.0, "clips": kept, **extra}), encoding="utf-8")


def write_transcript(job_dir: Path, segments: list[tuple[float, float, str]] = TEXT) -> None:
    payload = {"segments": [{"start": start, "end": end, "text": text} for start, end, text in segments]}
    (job_dir / "transcript.json").write_text(json.dumps(payload), encoding="utf-8")


def write_file(path: Path, content: bytes) -> Path:
    """Replace a file; its time is one that no earlier file had, because a test can be faster than the clock of the disk."""
    write_file.time += 10**10  # type: ignore[attr-defined]
    path.write_bytes(content)
    os.utime(path, ns=(write_file.time,) * 2)  # type: ignore[attr-defined]
    return path


write_file.time = 1_600_000_000 * 10**9  # type: ignore[attr-defined]


def video(content: bytes, *clips: tuple[float, float]) -> bytes:
    """A whole video of these clips; ``content`` tells it apart, and its length the size of the file."""
    return mp4_of([{"start": start, "end": end} for start, end in clips], content.decode(), pad=0)


def render_video(job_dir: Path, content: bytes, *clips: tuple[float, float], name: str = "final.mp4") -> None:
    write_clip_timeline_map(write_file(job_dir / name, video(content, *clips)), [{"start": start, "end": end, "keep": True} for start, end in clips])


@pytest.fixture
def job(make_job):
    job = make_job(status="needs_review")
    manifest = {"duration_seconds": 20.0, "source_path": str(job.source_path), "width": 1920, "height": 1080, "fps": 30}
    (job.job_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    write_transcript(job.job_dir)
    write_plan(job.job_dir, A, B)
    render_video(job.job_dir, b"video one", A, B)
    write_file(job.job_dir / "cover_vertical.jpg", b"cover one")
    write_file(job.job_dir / "metadata.json", b'{"title": "one"}')
    return job


@pytest.fixture(autouse=True)
def cut(monkeypatch) -> list[str]:
    """Clips are cut with FFmpeg; here a clip is a whole video of its piece that holds the content of the recording and
    the piece. Returns every cut."""
    cuts: list[str] = []

    def copy_segment(settings, source: Path, output: Path, start: float, duration: float) -> None:
        cuts.append(f"{start:g}-{start + duration:g}")
        output.write_bytes(mp4(duration, source.read_bytes().decode() + cuts[-1], pad=0))

    monkeypatch.setattr(project_exports, "_copy_segment", copy_segment)
    return cuts


def state(job) -> dict[str, tuple[bytes, int]]:
    root = job.job_dir / "project_exports"
    return {path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns) for path in root.rglob("*") if path.is_file()}


class Change:
    """What an export wrote and removed."""

    def __init__(self, settings, job, **options: Any) -> None:
        before = state(job)
        inodes = self._files(job)
        self.result = generate_project_exports(settings, job.job_dir, **options)
        after = state(job)
        now = self._files(job)
        self.written = {name for name in after if before.get(name) != after[name] or inodes.get(name) != now[name]}
        self.removed = set(before) - set(after)

    @staticmethod
    def _files(job) -> dict[str, int]:
        """Every file is replaced and not written in place, so a file that was written again is another one."""
        root = job.job_dir / "project_exports"
        return {path.relative_to(root).as_posix(): path.stat().st_ino for path in root.rglob("*") if path.is_file()}

    def __eq__(self, other: object) -> bool:
        return (self.written, self.removed) == other

    def __repr__(self) -> str:
        return f"written {sorted(self.written)}, removed {sorted(self.removed)}"


def exported(job, name: str) -> Path:
    return job.job_dir / "project_exports" / name


def words(job, name: str) -> list[str]:
    blocks = exported(job, name).read_text(encoding="utf-8").strip().split("\n\n")
    return [block.splitlines()[2] for block in blocks if block]


def earlier(job) -> dict[str, str]:
    files = job_files(job.job_dir)
    return {file["name"].removeprefix("project_exports/"): file["earlier_reason"] for file in files if file.get("from_earlier_plan") and "project_export" in file["name"]}


# ----- one input at a time -----

def test_nothing_is_written_while_nothing_changes(settings, job):
    assert Change(settings, job) == (PREMIERE | PACKAGE, set())
    manifest = job.job_dir / "project_export_manifest.json"
    before = manifest.read_bytes(), manifest.stat().st_mtime_ns
    again = Change(settings, job)
    assert again == (set(), set()) and again.result == read_json(manifest)
    assert (manifest.read_bytes(), manifest.stat().st_mtime_ns) == before
    assert earlier(job) == {}


def test_a_corrected_transcript_reaches_both_subtitle_files(settings, job):
    generate_project_exports(settings, job.job_dir)
    write_transcript(job.job_dir, [TEXT[0], (10.5, 13.5, "corrected words")])
    everything = dict.fromkeys(PREMIERE | PACKAGE | {"project_export_manifest.json"}, "export_outdated")
    assert earlier(job) == everything
    assert Change(settings, job) == (SUBTITLES, set())
    for name in SUBTITLES:
        assert words(job, name) == ["first words", "corrected words"]
    assert earlier(job) == {} and Change(settings, job) == (set(), set())


@pytest.mark.parametrize("content", [b"another video", b"video two"], ids=["other-size", "same-size"])
def test_a_new_video_under_the_same_name_is_copied(settings, job, content):
    generate_project_exports(settings, job.job_dir)
    render_video(job.job_dir, content, A, B)
    assert earlier(job) == dict.fromkeys(PACKAGE, "export_outdated"), "the Premiere timeline plays the recording"
    assert Change(settings, job) == ({"jianying_package/final.mp4"}, set())
    copy, own = exported(job, "jianying_package/final.mp4"), job.job_dir / "final.mp4"
    assert copy.read_bytes() == video(content, A, B) and copy.stat().st_mtime_ns == own.stat().st_mtime_ns
    assert earlier(job) == {} and Change(settings, job) == (set(), set())


@pytest.mark.parametrize(("option", "value", "expected"), [
    ("subtitle_replacements", (("second", "2nd"),), "2nd words"),
    ("profanity_words", ("second",), "*** words"),
])
def test_other_subtitle_settings_reach_both_subtitle_files(settings, job, option, value, expected):
    settings = replace(settings, subtitle_censor_replacement="***")
    generate_project_exports(settings, job.job_dir)
    assert Change(replace(settings, **{option: value}), job) == (SUBTITLES, set())
    assert all(words(job, name) == ["first words", expected] for name in SUBTITLES)
    assert Change(settings, job) == (SUBTITLES, set())


def test_a_new_cover_or_title_is_copied_and_a_removed_one_leaves_the_folder(settings, job):
    generate_project_exports(settings, job.job_dir)
    write_file(job.job_dir / "cover_vertical.jpg", b"cover two")
    write_file(job.job_dir / "metadata.json", b'{"title": "two"}')
    write_file(job.job_dir / "cover_landscape.jpg", b"landscape")
    assert earlier(job) == {}, "the clips, the words and the video are still the present ones"
    names = {f"jianying_package/{name}" for name in ("cover_vertical.jpg", "metadata.json", "cover_landscape.jpg")}
    assert Change(settings, job) == (names, set())
    for name in ("cover_vertical.jpg", "cover_landscape.jpg"):
        (job.job_dir / name).unlink()
    change = Change(settings, job)
    assert change == (set(), {"jianying_package/cover_vertical.jpg", "jianying_package/cover_landscape.jpg"})
    assert "cover_vertical.jpg" not in {file["name"] for file in change.result["exports"]["jianying"]["files"]}


def test_other_clips_reach_the_timeline_the_subtitles_and_the_video(settings, job):
    generate_project_exports(settings, job.job_dir)
    write_plan(job.job_dir, B)
    assert set(earlier(job).values()) == {"render_outdated"}
    changed = SUBTITLES | {"premiere/premiere_timeline.xml", "jianying_package/clips.json"}
    assert Change(settings, job) == (changed, {"jianying_package/final.mp4"}), "final.mp4 still shows the earlier clips"
    assert all(words(job, name) == ["second words"] for name in SUBTITLES)
    render_video(job.job_dir, b"video of B", B)
    assert Change(settings, job) == ({"jianying_package/final.mp4"}, set())
    assert exported(job, "jianying_package/final.mp4").read_bytes() == video(b"video of B", B)


def test_a_video_that_saved_edits_removed_leaves_the_folder(settings, job):
    generate_project_exports(settings, job.job_dir)
    write_transcript(job.job_dir, [TEXT[0]])
    (job.job_dir / "final.mp4").unlink()
    assert Change(settings, job) == (SUBTITLES, {"jianying_package/final.mp4"})
    assert earlier(job) == {}
    render_video(job.job_dir, b"rendered again", A, B)
    assert earlier(job) == {}, "what is in the folder still belongs to the clips and the text"
    assert Change(settings, job) == ({"jianying_package/final.mp4"}, set())


def test_notes_about_the_clips_do_not_make_an_export_an_earlier_one(settings, job):
    generate_project_exports(settings, job.job_dir)
    cuts = read_json(job.job_dir / "cuts.json")
    cuts["clips"][0]["semantic_highlights"] = [{"title": "best"}]
    (job.job_dir / "cuts.json").write_text(json.dumps(cuts), encoding="utf-8")
    assert earlier(job) == {}
    assert Change(settings, job) == ({"jianying_package/clips.json"}, set())


# ----- the files in the folder -----

@pytest.mark.parametrize("name", sorted(PREMIERE | PACKAGE))
@pytest.mark.parametrize("damage", ["missing", "cut-short", "replaced"])
def test_a_missing_or_changed_file_is_made_again_alone(settings, job, name, damage):
    generate_project_exports(settings, job.job_dir)
    path, good = exported(job, name), exported(job, name).read_bytes()
    if damage == "missing":
        path.unlink()
    else:
        write_file(path, good[: len(good) // 2] if damage == "cut-short" else b"\xff" * len(good))
    assert Change(settings, job) == ({name}, set())
    assert exported(job, name).read_bytes() == good


def test_force_writes_every_file(settings, job, cut):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    everything = PREMIERE | PACKAGE | {"jianying_package/clips/clip_001.mp4", "jianying_package/clips/clip_002.mp4"}
    assert Change(settings, job, include_clips=True, force=True) == (everything, set()) and len(cut) == 4


def test_large_files_are_not_read_to_find_out_that_nothing_changed(settings, job, monkeypatch):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    read_bytes, opened = Path.read_bytes, Path.open

    def refuse(path: Path) -> None:
        assert path.suffix not in (".mp4", ".jpg"), f"{path.name} was read"

    monkeypatch.setattr(Path, "read_bytes", lambda path: (refuse(path), read_bytes(path))[1])
    monkeypatch.setattr(Path, "open", lambda path, *args, **options: (refuse(path), opened(path, *args, **options))[1])
    monkeypatch.setattr(shutil, "copy2", lambda *args: pytest.fail("a file was copied"))
    generate_project_exports(settings, job.job_dir, include_clips=True)


# ----- one file for each clip -----

CLIPS = [f"jianying_package/clips/clip_{number:03d}.mp4" for number in (1, 2, 3)]


def test_clips_are_cut_again_only_for_other_pieces_of_the_recording(settings, job, cut):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    assert cut == ["0-4", "10-14"]
    write_transcript(job.job_dir, [TEXT[0]])
    assert Change(settings, job, include_clips=True) == (SUBTITLES, set()) and len(cut) == 2

    write_plan(job.job_dir, A, (10.0, 13.0), (15.0, 16.0))
    change = Change(settings, job, include_clips=True)
    assert cut[2:] == ["10-13", "15-16"] and change.written >= {CLIPS[1], CLIPS[2]} and CLIPS[0] not in change.written
    assert exported(job, CLIPS[1]).read_bytes().endswith(b"10-13")

    write_plan(job.job_dir, B)
    change = Change(settings, job, include_clips=True)
    assert change.removed == {CLIPS[1], CLIPS[2]}
    assert exported(job, CLIPS[0]).read_bytes().endswith(b"10-14")
    assert [clip["name"] for clip in change.result["exports"]["jianying"]["clips"]] == ["clip_001.mp4"]


def test_clips_of_a_replaced_recording_are_cut_again(settings, job, cut):
    write_file(job.source_path, b"recording one ")
    generate_project_exports(settings, job.job_dir, include_clips=True)
    write_file(job.source_path, b"recording two ")
    assert Change(settings, job, include_clips=True) == (set(CLIPS[:2]), set())
    assert text_of(exported(job, CLIPS[0]).read_bytes()) == "recording two 0-4"


def test_clips_that_were_not_asked_for_again_stay_only_while_they_are_current(settings, job, cut):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    write_transcript(job.job_dir, [TEXT[0]])
    for force in (False, True):
        change = Change(settings, job, force=force)
        assert not change.written & set(CLIPS) and change.removed == set()
        assert change.result["include_clips"] is True and len(change.result["exports"]["jianying"]["clips"]) == 2
    write_plan(job.job_dir, B)
    change = Change(settings, job)
    assert change.removed >= set(CLIPS[:2]) and len(cut) == 2
    assert change.result["include_clips"] is False and change.result["exports"]["jianying"]["clips"] == []
    assert not exported(job, "jianying_package/clips").exists()


def test_clips_outlive_their_recording_but_not_their_plan(settings, job, cut):
    generate_project_exports(settings, job.job_dir, targets=["jianying"], include_clips=True)
    job.source_path.unlink()
    for force in (False, True):
        change = Change(settings, job, targets=["jianying"], include_clips=True, force=force)
        assert change.removed == set() and len(change.result["exports"]["jianying"]["clips"]) == 2 and len(cut) == 2
    write_plan(job.job_dir, B)
    assert Change(settings, job, targets=["jianying"], include_clips=True).removed >= set(CLIPS[:2])


# ----- one folder at a time -----

def test_a_folder_that_was_not_asked_for_is_not_mistaken_for_a_current_one(settings, job, cut):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    write_plan(job.job_dir, B)
    render_video(job.job_dir, b"video of B", B)
    result = generate_project_exports(settings, job.job_dir, targets=["premiere"])
    assert (set(result["exports"]), result["targets"]) == ({"premiere"}, ["premiere"])
    assert earlier(job) == dict.fromkeys(PACKAGE | set(CLIPS[:2]), "export_outdated")

    change = Change(settings, job, include_clips=True)
    assert not change.written & PREMIERE and change.removed == {CLIPS[1]}
    assert words(job, "jianying_package/subtitles.srt") == ["second words"]
    assert exported(job, CLIPS[0]).read_bytes().endswith(b"10-14")
    assert exported(job, "jianying_package/final.mp4").read_bytes() == video(b"video of B", B)
    assert earlier(job) == {}


def test_a_current_folder_stays_listed_when_only_the_other_one_is_made(settings, job):
    generate_project_exports(settings, job.job_dir, targets=["jianying"])
    result = generate_project_exports(settings, job.job_dir, targets=["premiere"], force=True)
    assert (set(result["exports"]), result["targets"], result["status"]) == ({"premiere", "jianying"}, ["premiere", "jianying"], "ready")
    assert earlier(job) == {} and Change(settings, job) == (set(), set())


# ----- without a rendered video, or with nothing but one -----

def test_a_project_is_made_from_the_recording_before_anything_is_rendered(settings, job):
    (job.job_dir / "final.mp4").unlink()
    assert Change(settings, job) == (PREMIERE | PACKAGE - {"jianying_package/final.mp4"}, set())
    assert Change(settings, job) == (set(), set()) and earlier(job) == {}


def test_a_timeline_of_the_rendered_video_belongs_to_that_video(settings, job):
    job.source_path.unlink()
    result = generate_project_exports(settings, job.job_dir, targets=["premiere"])
    assert result["exports"]["premiere"]["source_mode"] == "rendered_fallback"
    render_video(job.job_dir, b"rendered again", A, B)
    assert set(earlier(job)) == PREMIERE | {"project_export_manifest.json"}
    generate_project_exports(settings, job.job_dir, targets=["premiere"])
    assert earlier(job) == {}


# ----- files of the same size and time -----
# Linux counts file times in steps of a few milliseconds, so what is written twice in a moment can keep its time.

def put(path: Path, content: bytes, how: str = "replaced") -> None:
    """Other content of the same size under the same time, in another file (as the app writes) or in the same one."""
    before = path.stat()
    target = path.with_name(f".{path.name}.tmp") if how == "replaced" else path
    target.write_bytes(content)
    os.utime(target, ns=(before.st_mtime_ns,) * 2)
    os.replace(target, path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_every_export_is_listed_as_current_however_soon_it_follows_the_last_one(settings, job):
    def written() -> dict[Path, os.stat_result]:
        paths = [job.job_dir / "project_export_manifest.json", *(exported(job, name) for name in PREMIERE)]
        return {path: path.stat() for path in paths}

    job.source_path.unlink()
    generate_project_exports(settings, job.job_dir, targets=["premiere"])
    for content in (b"rendered 2", b"rendered 3", b"rendered 4"):
        render_video(job.job_dir, content, A, B)
        before = written()
        assert set(earlier(job)) == PREMIERE | {"project_export_manifest.json"}
        generate_project_exports(settings, job.job_dir, targets=["premiere"])
        for path, stat in before.items():
            os.utime(path, ns=(stat.st_mtime_ns,) * 2)
        assert {path: stat.st_size for path, stat in written().items()} == {path: stat.st_size for path, stat in before.items()}
        assert earlier(job) == {}, content


@pytest.mark.parametrize("how", ["replaced", "in place"])
def test_an_export_manifest_is_told_from_another_one_of_the_same_size_and_time(settings, job, how):
    manifest = job.job_dir / "project_export_manifest.json"
    generate_project_exports(settings, job.job_dir)
    current = manifest.read_bytes()
    plan = read_json(manifest)["exports"]["premiere"]["made_from"]["plan"].encode()
    other = current.replace(plan, plan[::-1])
    assert other != current and earlier(job) == {}
    for _ in range(2):
        put(manifest, other, how)
        assert set(earlier(job)) == PREMIERE | PACKAGE | {manifest.name}
        put(manifest, current, how)
        assert earlier(job) == {}


@pytest.mark.parametrize(("name", "old", "new"), [("transcript.json", b"first", b"FIRST"), ("cuts.json", b"14.0", b"13.0")])
def test_an_input_is_told_from_another_one_of_the_same_size_and_time(settings, job, name, old, new):
    generate_project_exports(settings, job.job_dir)
    current = (job.job_dir / name).read_bytes()
    assert earlier(job) == {}
    put(job.job_dir / name, current.replace(old, new))
    assert set(earlier(job)) == PREMIERE | PACKAGE | {"project_export_manifest.json"}
    put(job.job_dir / name, current)
    assert earlier(job) == {}


def test_a_job_that_did_not_change_is_not_checked_again(settings, job, monkeypatch):
    generate_project_exports(settings, job.job_dir)
    write_transcript(job.job_dir, [(0.5, 3.5, "other words")])
    listed = job_files(job.job_dir)
    monkeypatch.setattr(api_job_utils, "export_is_current", lambda *_: pytest.fail("checked again"))
    assert job_files(job.job_dir) == listed and earlier(job)


# ----- exports of earlier versions -----

def forget_inputs(job) -> Path:
    """The manifest as versions before 0.2.38 wrote it."""
    path = job.job_dir / "project_export_manifest.json"
    manifest = read_json(path)
    del manifest["version"], manifest["cuts_version"]
    for record in manifest["exports"].values():
        del record["made_from"]
        for entry in [*record["files"], *record.get("clips", [])]:
            for key in ("modified_at_ns", "start", "duration"):
                entry.pop(key, None)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_files_of_an_earlier_version_are_checked_and_not_trusted(settings, job, cut):
    generate_project_exports(settings, job.job_dir, include_clips=True)
    forget_inputs(job)
    for name in SUBTITLES:
        exported(job, name).write_text("1\n00:00:00,500 --> 00:00:03,500\nold words\n", encoding="utf-8")
    write_file(exported(job, "jianying_package/final.mp4"), b"video old")
    change = Change(settings, job, include_clips=True)
    assert change == (SUBTITLES | {"jianying_package/final.mp4"} | set(CLIPS[:2]), set())  # nothing tells where the clips are from
    assert all(words(job, name) == ["first words", "second words"] for name in SUBTITLES)
    assert Change(settings, job, include_clips=True) == (set(), set())


@pytest.mark.parametrize("later", [None, "transcript.json", "cuts.json", "final.mp4"])
def test_an_export_of_an_earlier_version_is_listed_by_its_time(settings, job, later):
    generate_project_exports(settings, job.job_dir)
    now = forget_inputs(job).stat().st_mtime_ns
    for name in ("transcript.json", "cuts.json"):
        os.utime(job.job_dir / name, ns=(now, now - 10**10))
    if later:
        os.utime(job.job_dir / later, ns=(now, now + 10**10))
    expected = {None: set(), "final.mp4": PACKAGE}.get(later, PREMIERE | PACKAGE | {"project_export_manifest.json"})
    assert earlier(job) == dict.fromkeys(expected, "export_outdated")


# ----- exports that fail or are stopped -----

def test_a_copy_that_fails_leaves_the_earlier_file_and_no_current_export(settings, job, monkeypatch):
    generate_project_exports(settings, job.job_dir)
    render_video(job.job_dir, b"a longer new video", A, B)

    def half(source: Path, target: Path) -> None:
        Path(target).write_bytes(Path(source).read_bytes()[:5])
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(project_exports.shutil, "copy2", half)
        result = generate_project_exports(settings, job.job_dir)
    assert (result["status"], set(result["exports"])) == ("partial", {"premiere"})
    assert result["errors"] == [{"target": "jianying", "error": "disk full"}]
    assert exported(job, "jianying_package/final.mp4").read_bytes() == video(b"video one", A, B)
    assert earlier(job) == dict.fromkeys(PACKAGE, "export_outdated") and set(state(job)) == PREMIERE | PACKAGE
    assert Change(settings, job) == ({"jianying_package/final.mp4"}, set())
    assert read_json(job.job_dir / "project_export_manifest.json")["errors"] == [] and earlier(job) == {}


def test_an_export_that_was_stopped_is_finished_by_the_next_one(settings, job, monkeypatch):
    generate_project_exports(settings, job.job_dir)
    write_transcript(job.job_dir, [TEXT[0]])
    render_video(job.job_dir, b"a longer new video", A, B)

    class Stopped(BaseException):
        """The process ends: nothing is cleaned up and nothing more is written."""

    def half(source: Path, target: Path) -> None:
        shutil.copyfile(exported(job, "jianying_package/final.mp4"), target.with_name(".partial-cover_vertical.jpg"))
        raise Stopped

    with monkeypatch.context() as broken:
        broken.setattr(project_exports.shutil, "copy2", half)
        with pytest.raises(Stopped):
            generate_project_exports(settings, job.job_dir)
    assert set(earlier(job)) >= PREMIERE | PACKAGE
    change = Change(settings, job)
    assert change.written == {"jianying_package/subtitles.srt", "jianying_package/final.mp4"}  # Premiere's was done
    assert all(words(job, name) == ["first words"] for name in SUBTITLES)
    assert set(state(job)) == PREMIERE | PACKAGE and earlier(job) == {}


def test_a_clip_that_cannot_be_cut_leaves_no_current_export(settings, job, monkeypatch, cut):
    def fail(settings, source, output: Path, start: float, duration: float) -> None:
        output.write_bytes(b"half a clip")
        if start:
            raise RuntimeError("ffmpeg clip export failed")

    with monkeypatch.context() as broken:
        broken.setattr(project_exports, "_copy_segment", fail)
        with pytest.raises(RuntimeError, match="clip export failed"):
            generate_project_exports(settings, job.job_dir, targets=["jianying"], include_clips=True)
    assert read_json(job.job_dir / "project_export_manifest.json")["status"] == "failed"
    assert set(earlier(job)) >= PACKAGE - {"jianying_package/README_IMPORT.txt"}
    assert not any(name.endswith("clip_002.mp4") for name in state(job))
    generate_project_exports(settings, job.job_dir, targets=["jianying"], include_clips=True)
    assert cut == ["0-4", "10-14"] and earlier(job) == {}
    assert all(exported(job, name).read_bytes().endswith(piece) for name, piece in zip(CLIPS, (b"0-4", b"10-14"), strict=False))


def test_a_video_that_changes_while_it_is_copied_is_not_delivered(settings, job, monkeypatch):
    copy2 = shutil.copy2

    def replaced_meanwhile(source: Path, target: Path) -> None:
        copy2(source, target)
        if source.name == "final.mp4":
            write_file(source, b"the next video")

    with monkeypatch.context() as busy:
        busy.setattr(project_exports.shutil, "copy2", replaced_meanwhile)
        result = generate_project_exports(settings, job.job_dir)
    assert result["errors"] == [{"target": "jianying", "error": "final.mp4 changed while it was copied. Export the project again."}]
    assert not exported(job, "jianying_package/final.mp4").exists()
