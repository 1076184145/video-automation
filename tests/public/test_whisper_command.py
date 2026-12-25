"""Transcription with the external whisper command (WHISPER_BACKEND=cli).

The command itself is replaced; what it does here was seen with openai-whisper 20250625: a file it cannot transcribe is
skipped with a line on its standard output, exit code 0 and no file, and a recording without speech gives a JSON file
without segments.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import health, transcribe
from video_automation.io_utils import write_text_atomic
from video_automation.resources import ExecutionGate
from video_automation.task_queue import QueueControlRequested
from video_automation.transcribe_worker import PersistentTranscriptionWorker, TranscriptionTaskError, WorkerInfrastructureError
from video_automation.transcribe_worker_runner import process_request

LINES = [{"start": 0.0, "end": 2.0, "text": "今天我们来看一下新的地图"}]
WORDS = [{**LINES[0], "words": [{"start": 0.1, "end": 0.4, "word": "今天", "probability": 0.9}]}]


class Whisper:
    """Stands in for the command: writes the given files, remembers how it was called."""

    def __init__(self, segments: list[dict[str, Any]] | None, *, files=("txt", "srt", "json"), code=0, out="", err=""):
        self.segments, self.files, self.code, self.out, self.err = segments, files, code, out, err
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        for kind in self.files if self.segments is not None else ():
            text = "\n".join(segment["text"] for segment in self.segments or [])
            content = json.dumps({"text": text, "segments": self.segments, "language": "zh"}) if kind == "json" else text
            (Path(command[command.index("--output_dir") + 1]) / f"audio.{kind}").write_text(content, encoding="utf-8")
        return subprocess.CompletedProcess(command, self.code, self.out, self.err)

    def asked(self) -> list[list[str]]:
        """The commands without the folder the files go to, which is a new one each time."""
        places = [command.index("--output_dir") + 1 for command in self.commands]
        return [command[:place] + command[place + 1:] for command, place in zip(self.commands, places, strict=True)]


@pytest.fixture
def run(settings, tmp_path, monkeypatch):
    """Transcribe with a stand-in for the command and return the folder of the job."""
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "audio.wav").write_bytes(b"")
    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)

    def transcribe_with(whisper: Whisper, *, force: bool = True, **changes: Any) -> Path:
        monkeypatch.setattr(transcribe.subprocess, "run", whisper)
        used = replace(settings, whisper_backend="cli", **changes)
        transcribe.transcribe_audio(used, folder / "audio.wav", folder, force=force)
        return folder

    transcribe_with.folder = folder
    return transcribe_with


def saved(folder: Path, name: str = "transcript.json") -> dict[str, Any]:
    return json.loads((folder / name).read_text(encoding="utf-8"))


# --- a file the command could not transcribe ----------------------------------------------------------


def test_a_skipped_file_is_an_error_and_not_a_video_without_captions(run, tmp_path):
    heard = "[00:00.000 --> 00:02.000]  words of the recording\n"
    whisper = Whisper(None, out=heard + "Skipping audio.wav due to OutOfMemoryError: CUDA out of memory.\n", err="Traceback ...\n")
    with pytest.raises(RuntimeError, match="whisper failed: Skipping audio.wav due to OutOfMemoryError: CUDA out of memory") as error:
        run(whisper)
    assert "words of the recording" not in str(error.value)
    assert not list((tmp_path / "job").glob("transcript.*"))
    assert len(whisper.commands) == 1, "it is not run again by itself"


def test_a_skipped_file_leaves_the_earlier_transcript(run, tmp_path):
    before = saved(run(Whisper(LINES)))
    with pytest.raises(RuntimeError, match="wrote no transcript"):
        run(Whisper(None))
    assert saved(tmp_path / "job") == before


def test_a_failed_command_is_an_error_as_before(run):
    with pytest.raises(RuntimeError, match="whisper failed: whisper: error: argument --language"):
        run(Whisper(None, code=2, err="whisper: error: argument --language: invalid choice"))


def test_a_recording_without_speech_is_no_error(run):
    folder = run(Whisper([]))
    assert saved(folder)["segments"] == []
    assert (folder / "transcript.txt").read_text(encoding="utf-8") == ""


def test_a_command_that_writes_only_text_is_no_error(run):
    folder = run(Whisper(LINES, files=("txt", "srt")))
    assert saved(folder)["segments"] == []
    assert (folder / "transcript.txt").read_text(encoding="utf-8") == LINES[0]["text"]


# --- what an earlier run left behind ------------------------------------------------------------------


@pytest.mark.parametrize("left", ["_whisper", "_whisper-0123abcd"])
@pytest.mark.parametrize("force", [False, True], ids=["resumed", "forced"])
def test_the_files_of_an_earlier_run_are_not_the_result_of_this_one(run, tmp_path, left, force):
    """A run that was interrupted leaves files, but no complete transcript, so the job is transcribed again."""
    raw = tmp_path / "job" / left
    raw.mkdir()
    for kind, content in {"txt": "words of the last run", "srt": "", "json": json.dumps({"segments": LINES})}.items():
        (raw / f"audio.{kind}").write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError, match="whisper failed: Skipping audio.wav due to OutOfMemoryError"):
        run(Whisper(None, out="Skipping audio.wav due to OutOfMemoryError: CUDA out of memory.\n"), force=force)
    assert not list((tmp_path / "job").glob("transcript.*"))
    new = [{"start": 0.0, "end": 1.0, "text": "a new line"}]
    assert saved(run(Whisper(new), force=force))["segments"] == new


def test_a_command_of_a_run_that_was_given_up_cannot_write_into_the_next(run):
    """Ending a command after its time is up can leave the program it started behind (on Windows it is a launcher)."""
    folders: list[Path] = []

    def too_slow(command, **kwargs):
        folders.append(Path(command[command.index("--output_dir") + 1]))
        raise subprocess.TimeoutExpired(command, 60)

    with pytest.raises(subprocess.TimeoutExpired):
        run(too_slow)
    late, new = [{"start": 0.0, "end": 9.0, "text": "late"}], Whisper(LINES)

    def next_one(command, **kwargs):
        result = new(command, **kwargs)
        folders[0].mkdir(exist_ok=True)
        (folders[0] / "audio.json").write_text(json.dumps({"segments": late}), encoding="utf-8")
        return result

    assert saved(run(next_one))["segments"] == LINES


def test_the_raw_files_of_the_last_good_run_are_kept_and_no_others(run, tmp_path):
    folder = run(Whisper(LINES))
    for failing in (Whisper(None), Whisper(None, code=1, err="no memory")):
        with pytest.raises(RuntimeError):
            run(failing)
    assert [path.name for path in folder.glob("_whisper*")] == ["_whisper"]
    assert saved(folder / "_whisper", "audio.json")["segments"] == LINES
    run(Whisper(WORDS, files=("json",)))
    assert [path.name for path in folder.glob("_whisper*")] == ["_whisper"]
    assert saved(folder / "_whisper", "audio.json")["segments"] == WORDS
    assert [path.name for path in (folder / "_whisper").iterdir()] == ["audio.json"], "not beside the text of the run before"


def too_slow(command, **_kwargs):
    raise subprocess.TimeoutExpired(command, 60)


NOT_OURS = {
    "_whisper-backup/user-note.txt": "keep",
    "_whisper-0123abcd/audio.json": '{"segments": [{"start": 0, "end": 1, "text": "still written by another program"}]}',
    "_whisper-0123abcd/earlier/transcript.srt": "the only copy",
    "_whisper/user-note.txt": "keep this too",
}


@pytest.mark.parametrize("force", [False, True], ids=["resumed", "forced"])
@pytest.mark.parametrize(
    "command", [Whisper(LINES), Whisper(None, code=1, err="no memory"), Whisper(None), too_slow],
    ids=["good", "failed", "skipped", "too-slow"],
)
def test_a_run_removes_no_folder_but_its_own(run, command, force):
    """A name does not tell whose a folder is, or whether something is still written there."""
    for name, content in NOT_OURS.items():
        (run.folder / name).parent.mkdir(parents=True, exist_ok=True)
        (run.folder / name).write_text(content, encoding="utf-8")
    for attempt in (command, Whisper(NEW)):
        with suppress(RuntimeError, subprocess.TimeoutExpired):
            run(attempt, force=force)
        assert {name: (run.folder / name).read_text(encoding="utf-8") for name in NOT_OURS} == NOT_OURS
        assert {path.name for path in run.folder.glob("_whisper*")} == {"_whisper", "_whisper-backup", "_whisper-0123abcd"}


# --- one transcript from one run ----------------------------------------------------------------------

NEW = [{"start": 0.0, "end": 1.0, "text": " new text"}, {"start": 1.0, "end": 2.5, "text": " and more"}]
SMALL = {"whisper_model": "small"}
# The files that are put in place together, in this order, and what they have after ``run(Whisper(NEW), **SMALL)``.
MADE_NEW = {
    "transcript.json": b'"model": "small"', "transcript.txt": b"new text",
    "transcription_settings.json": b'"whisper_model": "small"', "transcript.srt": b"new text",
}
PUT = list(MADE_NEW)
SKIPPED = "Skipping audio.wav due to OSError: [Errno 28] No space left on device\n"


def files_of(folder: Path) -> dict[str, bytes]:
    return {name: (folder / name).read_bytes() for name in PUT if (folder / name).exists()}


def folders_of_runs(folder: Path) -> list[Path]:
    return sorted(path for path in folder.glob("_whisper*") if path.name not in {name.split("/")[0] for name in NOT_OURS})


def test_text_alone_does_not_leave_the_earlier_lines(run):
    run(Whisper(WORDS))
    folder = run(Whisper(NEW, files=("txt", "srt")))
    assert "new text" in (folder / "transcript.txt").read_text(encoding="utf-8")
    assert "new text" in (folder / "transcript.srt").read_text(encoding="utf-8")
    assert saved(folder) == {"segments": [], "backend": "cli", "model": "medium", "word_timestamps": False}


@pytest.mark.parametrize("earlier", [True, False], ids=["made-again", "first-time"])
def test_lines_alone_give_the_text_and_the_srt_too(run, earlier):
    if earlier:
        run(Whisper(LINES))
    folder = run(Whisper(NEW, files=("json",)))
    assert [segment["text"] for segment in saved(folder)["segments"]] == [" new text", " and more"]
    assert (folder / "transcript.txt").read_text(encoding="utf-8") == "new text\nand more"
    assert (folder / "transcript.srt").read_text(encoding="utf-8") == (
        "1\n00:00:00,000 --> 00:00:01,000\nnew text\n\n2\n00:00:01,000 --> 00:00:02,500\nand more\n"
    )


def test_an_odd_line_in_a_complete_transcript_is_no_error(run):
    odd = [*LINES, {"start": None, "end": None, "text": "?"}, "no line"]

    def command(command, **_kwargs):
        for kind, content in {"txt": "text", "srt": "", "json": json.dumps({"segments": odd})}.items():
            (Path(command[command.index("--output_dir") + 1]) / f"audio.{kind}").write_text(content, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    assert saved(run(command))["segments"] == odd


@pytest.mark.parametrize("files", [("txt", "srt", "json"), ("json",)], ids=["all-files", "lines-only"])
def test_a_recording_without_speech_gives_an_empty_transcript(run, files):
    for _ in ("the first time", "again"):  # an empty transcript has nothing to lose; for one with text see test_silent_retry
        folder = run(Whisper([], files=files))
        assert saved(folder)["segments"] == []
        assert (folder / "transcript.txt").read_bytes() == (folder / "transcript.srt").read_bytes() == b""


def test_a_line_the_command_prints_does_not_matter_when_the_transcript_is_complete(run):
    assert saved(run(Whisper(LINES, out="Skipping silence\n" + SKIPPED)))["segments"] == LINES
    assert saved(run(Whisper(LINES, files=("txt",), out="Skipping silence\n")))["segments"] == []


@pytest.mark.parametrize(("written", "output", "reason"), [
    ({"txt": "half"}, SKIPPED, "No space left on device"),
    ({"txt": "text", "srt": "", "json": '{"text": "tex'}, SKIPPED, "No space left on device"),
    ({"txt": "text", "srt": "", "json": '{"text": "tex'}, "", "wrote an unreadable transcript"),
    ({"txt": "text", "srt": "", "json": ""}, "", "wrote an unreadable transcript"),
    ({"txt": "text", "srt": "", "json": "[]"}, "", "wrote an unreadable transcript"),
    ({"json": '{"text": "text", "segments": null}'}, "", "wrote an unreadable transcript"),
], ids=["no-space-for-the-lines", "no-space-within-them", "cut-off", "empty", "a-list", "no-lines"])
def test_a_transcript_that_was_not_finished_is_an_error_and_the_earlier_one_stays(run, written, output, reason):
    before = files_of(run(Whisper(WORDS)))

    def broken(command, **_kwargs):
        for kind, content in written.items():
            (Path(command[command.index("--output_dir") + 1]) / f"audio.{kind}").write_text(content, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, output, "")

    with pytest.raises(RuntimeError, match=f"whisper failed: .*{reason}"):
        run(broken, **SMALL)
    assert len(before) == 4 and files_of(run.folder) == before


# --- the earlier transcript while a new one takes its place -------------------------------------------


def times_of(folder: Path) -> dict[str, int]:
    return {name: (folder / name).stat().st_mtime_ns for name in files_of(folder)}


def is_new(folder: Path) -> bool:
    found = files_of(folder)
    return all(mark in found.get(name, b"") for name, mark in MADE_NEW.items())


@pytest.fixture
def before_each_move(run, monkeypatch):
    """Call something before a file of the job's transcript is moved to its place or away from it. It can raise what the
    system does. The waiting between two tries takes no time."""

    @contextmanager
    def watching(call):
        move = os.replace

        def watched(source, target):
            if any(path.parent == run.folder and path.name in PUT for path in (Path(source), Path(target))):
                call(Path(source), Path(target))
            move(source, target)

        with monkeypatch.context() as patched:
            patched.setattr(os, "replace", watched)
            patched.setattr(time, "sleep", lambda _seconds: None)
            yield

    return watching


def failure(code: int) -> OSError:
    return OSError(code, os.strerror(code))


@pytest.fixture(params=["command", "faster-whisper"])
def make_new(request, run, run_faster):
    """Transcribe with the small model, which hears other lines, and return how often it was called."""

    def transcribe_with(force: bool = True) -> int:
        if request.param == "command":
            run(whisper := Whisper(NEW), force=force, **SMALL)
            return len(whisper.commands)
        run_faster(child := Child(segments=NEW), force=force, **SMALL)
        return len(child.models)

    return transcribe_with


def test_a_backup_that_is_refused_loses_nothing(run, make_new, before_each_move):
    """The earlier SRT is moved away first. Here only the place it goes to is refused: the file itself could be deleted."""
    before, tries = files_of(run(Whisper(WORDS))), []
    times = times_of(run.folder)

    def refused(_source, target):
        if target.parent.name == "earlier":
            tries.append(target.name)
            raise failure(errno.EACCES)

    with before_each_move(refused), pytest.raises(PermissionError):
        make_new()
    assert tries == ["transcript.srt"] * 12, "it is tried for some time"
    assert len(before) == 4 and (files_of(run.folder), times_of(run.folder)) == (before, times)
    assert [path.name for path in run.folder.glob("_whisper*")] == ["_whisper"]


@pytest.mark.parametrize(
    "had", [PUT, PUT[:3], ["transcript.json", "transcript.txt", "transcript.srt"], []],
    ids=["complete", "without-srt", "without-settings", "none"],
)
@pytest.mark.parametrize("failing", PUT)
@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOSPC], ids=["in-use", "disk-full"])
def test_a_file_that_cannot_be_put_in_place_leaves_the_earlier_ones(run, make_new, before_each_move, had, failing, code):
    run(Whisper(WORDS))
    for name in set(PUT) - set(had):
        (run.folder / name).unlink()
    before, times = files_of(run.folder), times_of(run.folder)

    def refused(source, target):
        if target == run.folder / failing and source.parent.name != "earlier":
            raise failure(code)

    with before_each_move(refused), pytest.raises(OSError, match=os.strerror(code)):
        make_new()
    assert sorted(before) == sorted(had) and files_of(run.folder) == before
    assert times_of(run.folder) == times, "a translation is not outdated by it"
    assert [path.name for path in run.folder.glob("_whisper*")] == ["_whisper"]
    assert make_new() == 1 and is_new(run.folder)


@pytest.mark.parametrize(("failing", "stuck"), [(PUT[n], name) for n in range(len(PUT)) for name in (*PUT[:n], PUT[-1])])
def test_what_cannot_be_put_back_is_kept(run, make_new, before_each_move, failing, stuck):
    """What went wrong with a new file can go wrong with the earlier ones too."""
    before = files_of(run(Whisper(WORDS)))

    def refused(source, target):
        if target == run.folder / (stuck if source.parent.name == "earlier" else failing):
            raise failure(errno.EACCES)

    with before_each_move(refused), pytest.raises(RuntimeError, match="could not be put back") as error:
        make_new()
    earlier, = run.folder.glob("_whisper-*/earlier")
    kept, live = files_of(earlier), files_of(run.folder)
    assert str(earlier) in str(error.value) and os.strerror(errno.EACCES) in str(error.value)
    assert all(content in (kept.get(name), live.get(name)) for name, content in before.items())
    assert "transcript.srt" not in live
    assert str(earlier) in saved(run.folder, "transcription_attempts.json")["attempts"][-1]["error"]
    assert make_new(force=False) == 1 and is_new(run.folder), "files of two runs are not taken as complete"
    assert files_of(earlier) == kept


@pytest.mark.parametrize("stopped_after", range(5))
def test_a_job_stopped_while_the_files_are_put_in_place_is_transcribed_again(run, make_new, before_each_move, stopped_after):
    """The app can be ended at any moment. What is there afterwards is all from one run, or not taken as complete."""
    before, moves = files_of(run(Whisper(WORDS))), []

    def stopped(source, target):
        if len(moves) == stopped_after:
            raise KeyboardInterrupt
        moves.append(target)

    with before_each_move(stopped), pytest.raises(KeyboardInterrupt):
        make_new()
    assert saved(run.folder)["segments"] in (WORDS, NEW), "never without its lines"
    kept = [files_of(folder) for folder in (run.folder, *run.folder.glob("_whisper-*/earlier"))]
    assert all(content in [files.get(name) for files in kept] for name, content in before.items())
    assert make_new(force=False) == (stopped_after > 0)
    assert is_new(run.folder) if stopped_after else files_of(run.folder) == before


@pytest.mark.parametrize("held", PUT)
def test_a_file_that_another_program_has_open(run, make_new, before_each_move, held):
    """Windows neither replaces nor moves a file that is open. Other systems do."""
    before = files_of(run(Whisper(WORDS)))
    with before_each_move(lambda *_: None), (run.folder / held).open("rb"), suppress(PermissionError):
        make_new()
    assert files_of(run.folder) == before if os.name == "nt" else is_new(run.folder)
    assert [path.name for path in run.folder.glob("_whisper*")] == ["_whisper"]


# --- word times -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("asked", [True, False])
def test_word_times_are_asked_for_only_when_they_are_wanted(run, asked):
    whisper = Whisper(WORDS if asked else LINES)
    transcript = saved(run(whisper, whisper_word_timestamps=asked))
    assert [command[-2:] == ["--word_timestamps", "True"] for command in whisper.commands] == [asked]
    assert transcript["word_timestamps"] is asked


def test_a_command_without_the_option_is_run_again_without_it(run):
    whisper = Whisper(LINES)
    usage = "usage: whisper [-h] ...\nwhisper: error: unrecognized arguments: --word_timestamps True"

    def older(command, **kwargs):
        if "--word_timestamps" in command:
            whisper.commands.append(command)
            return subprocess.CompletedProcess(command, 2, "", usage)
        return whisper(command, **kwargs)

    transcript = saved(run(older, whisper_word_timestamps=True))
    assert ["--word_timestamps" in command for command in whisper.commands] == [True, False]
    assert transcript["word_timestamps"] is False and transcript["segments"][0]["text"] == LINES[0]["text"]


@pytest.mark.parametrize("code, err", [
    (2, "whisper: error: unrecognized arguments: --initial_prompt x"), (1, "CUDA out of memory"), (2, "invalid --word_timestamps"),
])
def test_no_other_failure_is_run_again(run, code, err):
    whisper = Whisper(None, code=code, err=err)
    with pytest.raises(RuntimeError, match="whisper failed"):
        run(whisper, whisper_word_timestamps=True)
    assert len(whisper.commands) == 1


# --- what was asked for, what was sent, what came back ------------------------------------------------


@pytest.mark.parametrize("segments, timed", [(LINES, False), (WORDS, True), ([], False)], ids=["lines", "words", "nothing"])
def test_the_transcript_names_its_engine_and_whether_words_have_times(run, segments, timed):
    transcript = saved(run(Whisper(segments), whisper_word_timestamps=True))
    assert (transcript["backend"], transcript["model"], transcript["word_timestamps"]) == ("cli", "medium", timed)
    assert [segment["text"] for segment in transcript["segments"]] == [segment["text"] for segment in segments]


OTHER = {
    "whisper_model_fallbacks": ("tiny",), "whisper_no_speech_threshold": 0.1, "whisper_log_prob_threshold": -0.2,
    "faster_whisper_device": "cpu", "faster_whisper_compute_type": "float32", "faster_whisper_batch_size": 9,
}


def test_the_settings_named_as_unused_do_not_reach_the_command(run, settings):
    names = transcribe.unused_transcription_settings(replace(settings, whisper_backend="cli"))
    assert {"whisper_condition_on_previous_text", "whisper_vad_filter"} <= set(names)
    plain = Whisper(LINES)
    transcript = saved(run(plain))
    for name in names:
        changed = OTHER.get(name, not getattr(settings, name))
        assert changed != getattr(settings, name), name
        whisper = Whisper(LINES)
        assert saved(run(whisper, **{name: changed})) == transcript, name
        assert whisper.asked() == plain.asked(), name
    for name, changed in {"whisper_model": "small", "whisper_language": "en", "whisper_initial_prompt": "names"}.items():
        whisper = Whisper(LINES)
        run(whisper, **{name: changed})
        assert name not in names and changed in whisper.commands[0]


def test_the_saved_settings_say_what_was_not_used_and_keep_their_revision(run, settings):
    record = saved(run(Whisper(LINES)), "transcription_settings.json")
    assert record["settings"]["whisper_word_timestamps"] is True, "what was asked for"
    assert saved(run.folder)["word_timestamps"] is False, "what came back"
    assert "whisper_vad_filter" in record["unused"]
    assert set(record["unused"]) <= set(record["settings"])
    canonical = json.dumps(record["settings"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert record["revision"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- the saved settings are those of the transcript ---------------------------------------------------


def models_of(folder: Path) -> tuple[str, str]:
    """The model of the transcript and the one in the saved settings."""
    return saved(folder)["model"], saved(folder, "transcription_settings.json")["settings"]["whisper_model"]


@pytest.mark.parametrize("had", [PUT, [*PUT[:2], PUT[3]], []], ids=["made-again", "without-settings", "first-time"])
@pytest.mark.parametrize(
    "failing", [Whisper(None, code=1, err="no memory"), Whisper(None, out=SKIPPED), too_slow], ids=["failed", "skipped", "too-slow"]
)
def test_a_run_that_fails_does_not_change_the_saved_settings(run, had, failing):
    """What it was and why it failed is in the report of the attempts."""
    run(Whisper(LINES))
    for name in set(PUT) - set(had):
        (run.folder / name).unlink()
    before = files_of(run.folder)
    with pytest.raises((RuntimeError, subprocess.TimeoutExpired)):
        run(failing, **SMALL)
    assert sorted(before) == sorted(had) and files_of(run.folder) == before
    first, last = saved(run.folder, "transcription_attempts.json")["attempts"]
    assert (first["backend"], first["model"], first["status"]) == ("cli", "medium", "complete")
    assert (last["backend"], last["model"], last["status"]) == ("cli", "small", "failed") and last["error"]
    assert is_new(run(Whisper(NEW), **SMALL))


@pytest.mark.parametrize("had", [PUT, [*PUT[:2], PUT[3]]], ids=["with-settings", "without-settings"])
def test_a_complete_transcript_is_used_as_it_is(run, had):
    """Versions before 0.2.1 saved no settings. They are not made up later."""
    run(Whisper(LINES))
    for name in set(PUT) - set(had):
        (run.folder / name).unlink()
    before, times, whisper = files_of(run.folder), times_of(run.folder), Whisper(NEW)
    run(whisper, force=False, **SMALL)
    assert not whisper.commands and (files_of(run.folder), times_of(run.folder)) == (before, times)


def test_a_report_that_cannot_be_written_changes_nothing(run, monkeypatch):
    (run.folder / "transcription_attempts.json").mkdir()
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    before = files_of(run(Whisper(LINES)))
    with pytest.raises(RuntimeError, match="whisper failed: no memory"):
        run(Whisper(None, code=1, err="no memory"))
    assert len(before) == 4 and files_of(run.folder) == before


class Child:
    """Stands in for the process that runs Faster-Whisper or FunASR: writes a transcript, unless the model is one that fails.
    That one has written the first ``wrote`` files by then, and ends by itself or with the given error."""

    def __init__(self, *failing: str, wrote: int = 0, error: Exception | None = None, segments: Any = LINES):
        self.failing, self.wrote, self.error, self.segments, self.models, self.found = failing, wrote, error, segments, [], []

    def __call__(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        model = command[command.index("--model") + 1] if "--model" in command else "funasr"
        folder, fails = Path(command[command.index("--job-dir") + 1]), model in self.failing
        self.models.append(model)
        self.found.append(len(list(folder.glob("transcript.*"))))
        lines = self.segments or []
        files = {
            "txt": "\n".join(line["text"].strip() for line in lines), "srt": transcribe._segments_to_srt(lines),
            "json": json.dumps({"segments": self.segments, "backend": "funasr" if model == "funasr" else "faster-whisper", "model": model}),
        }
        for name in list(files)[:self.wrote if fails else 3]:
            write_text_atomic(folder / f"transcript.{name}", files[name])
        if fails and self.error:
            raise self.error
        return subprocess.CompletedProcess(command, int(fails), "", "CUDA out of memory" if fails else "")


class Worker:
    """Stands in for the process that keeps FunASR loaded. Only the model is replaced, by the last of the ``children``: what
    is sent to it and how it answers is the code of the real one."""

    def __init__(self, children: list[Child]):
        self.children, self.stdin, self.returncode = children, self, None

    def write(self, line: str) -> None:
        child = self.children[-1]

        def transcribe_with(_settings, _model, _audio_path, txt_path, *_paths):
            if (result := child(["--job-dir", str(txt_path.parent)])).returncode:
                raise RuntimeError(result.stderr)

        process_request(None, None, json.loads(line), transcribe=transcribe_with)
        if child.error:  # its answer does not come
            raise child.error

    def flush(self) -> None: ...

    def close(self) -> None: ...

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 1

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode


@pytest.fixture
def run_faster(run, settings, monkeypatch):
    """Transcribe with a stand-in for the process of Faster-Whisper or FunASR and return the folder of the job."""
    children: list[Child] = []
    worker = PersistentTranscriptionWorker(process_factory=lambda *_, **__: Worker(children), poll_interval=0)
    monkeypatch.setattr(transcribe, "_FUNASR_PERSISTENT_WORKER", worker)
    monkeypatch.setattr(transcribe, "GPU_EXECUTION_GATE", ExecutionGate())
    monkeypatch.setattr(transcribe, "_BACKEND_UNHEALTHY_UNTIL", {})
    monkeypatch.setattr(transcribe, "_backend_attempt_timeout", lambda *_: 60.0)

    def transcribe_with(child: Child, *, control=None, force: bool = True, **changes: Any) -> Path:
        children.append(child)
        monkeypatch.setattr(transcribe, "_run_transcription_process", child)
        used = replace(settings, **{"whisper_backend": "faster-whisper", "faster_whisper_device": "cuda", **changes})
        transcribe.transcribe_audio(used, run.folder / "audio.wav", run.folder, force=force, control_callback=control)
        return run.folder

    return transcribe_with


def test_with_faster_whisper_the_saved_settings_are_those_of_the_transcript_too(run_faster):
    folder = run_faster(Child())
    before = files_of(folder)
    assert models_of(folder) == ("medium", "medium")
    with pytest.raises(QueueControlRequested):
        run_faster(Child(), control=lambda: "canceled", **SMALL)
    assert files_of(folder) == before
    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        run_faster(Child("small"), whisper_model_fallbacks=(), **SMALL)
    assert files_of(folder) == before
    run_faster(Child(), **SMALL)
    assert models_of(folder) == ("small", "small")


@pytest.mark.parametrize("again", [False, True], ids=["first-time", "made-again"])
def test_the_settings_name_the_model_asked_for_and_the_transcript_the_one_that_made_it(run_faster, again):
    """A fallback model is used in a retry too, where there is an earlier transcript."""
    if again:
        run_faster(Child(), **SMALL)
    child = Child("large-v3")
    folder = run_faster(child, whisper_model="large-v3", whisper_model_fallbacks=("medium",))
    assert child.models == ["large-v3", "medium"] and models_of(folder) == ("medium", "large-v3")


@pytest.mark.parametrize("error", [None, WorkerInfrastructureError("no progress")], ids=["breaks-off", "hangs"])
@pytest.mark.parametrize(("backend", "worker"), [
    ("faster-whisper", False), ("funasr", False), ("funasr", True), ("funasr-whisper", False), ("funasr-whisper", True),
], ids=["faster-whisper", "funasr", "funasr-worker", "funasr-then-whisper", "funasr-worker-then-whisper"])
def test_a_failed_retry_is_an_error_and_leaves_the_earlier_transcript(run_faster, monkeypatch, backend, worker, error):
    """Complete files are there, but those of the earlier run: they are not its result, and not for it to remove."""
    folder = run_faster(Child())
    before, times = files_of(folder), times_of(folder)

    def request(**_kwargs):
        raise error or TranscriptionTaskError("CUDA out of memory")

    monkeypatch.setattr(transcribe._FUNASR_PERSISTENT_WORKER, "run", request)
    child = Child("small", "funasr", error=error)
    with pytest.raises(RuntimeError, match="no progress" if error else "CUDA out of memory"):
        run_faster(child, whisper_backend=backend, funasr_persistent_worker=worker, whisper_model_fallbacks=(), **SMALL)
    assert len(before) == 4 and (files_of(folder), times_of(folder)) == (before, times)
    if backend != "funasr":  # which reports its attempts only when there is another one to go on with
        assert child.models[-1] == "small" and saved(folder, "transcription_attempts.json")["attempts"][-1]["status"] == "failed"


def is_new_text(folder: Path) -> bool:
    return (saved(folder)["segments"], (folder / "transcript.txt").read_text(encoding="utf-8")) == (NEW, "new text\nand more") and (
        (folder / "transcript.srt").read_text(encoding="utf-8")
        == "1\n00:00:00,000 --> 00:00:01,000\n new text\n\n2\n00:00:01,000 --> 00:00:02,500\n and more\n"
    )


# The ways to transcribe with a model, and the models that are called if FunASR fails wherever there is another one to go on with.
MODELS = {
    "faster-whisper": ({"whisper_backend": "faster-whisper"}, ["small"]),
    "funasr": ({"whisper_backend": "funasr", "funasr_persistent_worker": False}, ["funasr"]),
    "funasr-worker": ({"whisper_backend": "funasr", "funasr_persistent_worker": True}, ["funasr"]),
    "funasr-then-whisper": ({"whisper_backend": "funasr-whisper", "funasr_persistent_worker": False}, ["funasr", "small"]),
    "funasr-worker-then-whisper": ({"whisper_backend": "funasr-whisper", "funasr_persistent_worker": True}, ["funasr", "small"]),
}
every_model = pytest.mark.parametrize(("backend", "called"), MODELS.values(), ids=MODELS)
ONE_TRY = {"whisper_model_fallbacks": (), "transcribe_backend_cooldown_seconds": 0}  # and FunASR is tried again each time


@every_model
@pytest.mark.parametrize("error", [
    None, WorkerInfrastructureError("no progress"), subprocess.TimeoutExpired("whisper", 60), QueueControlRequested("canceled"),
], ids=["breaks-off", "hangs", "takes-too-long", "canceled"])
@pytest.mark.parametrize("wrote", [1, 2, 3])
def test_a_retry_that_ends_while_it_writes(run_faster, backend, called, error, wrote):
    """Files of two runs are never taken for one transcript, and the saved settings are always those of the one that is there."""
    folder = run_faster(Child())
    before = files_of(folder)
    child = Child("small", "medium", "funasr", wrote=wrote, error=error, segments=NEW)
    options = {**backend, "whisper_model_fallbacks": ("medium",), **SMALL}
    # A process can fail or stand still on its way out, when its work is done. The one that keeps FunASR loaded says when it failed.
    says_so = error is None and called == ["funasr"] and backend["funasr_persistent_worker"]
    done = wrote == 3 and not says_so and (error is None or (isinstance(error, WorkerInfrastructureError) and called != ["funasr"]))
    with nullcontext() if done else pytest.raises((RuntimeError, subprocess.TimeoutExpired)):
        run_faster(child, **options)
    assert not any(child.found), "each of them begins without the files of the one before"
    assert not any("not saved" in attempt.get("error", "") for attempt in attempts_of(folder)), "nobody tries to save half of one"
    if wrote < 3 or says_so:
        assert files_of(folder) == before
    else:
        assert "medium" not in child.models and models_of(folder) == (child.models[-1], "small") and is_new_text(folder)
    assert folders_of_runs(folder) == []
    found = files_of(folder)
    resumed = Child()
    run_faster(resumed, force=False, **options)
    assert not resumed.models and len(found) == 4 and files_of(folder) == found


@every_model
@pytest.mark.parametrize("again", [False, True], ids=["first-time", "made-again"])
def test_a_file_without_the_lines_is_no_transcript(run, run_faster, backend, called, again):
    """A process that says it is done is not enough, and an earlier transcript is not its result."""
    if again:
        run_faster(Child())
    before = files_of(run.folder)
    with pytest.raises(RuntimeError, match="without complete output files"):
        run_faster(Child(segments=None), whisper_model_fallbacks=(), **backend)
    assert len(before) == 4 * again and files_of(run.folder) == before


def test_a_first_run_of_faster_whisper_that_fails_saves_no_settings(run, run_faster):
    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        run_faster(Child("medium"), whisper_model_fallbacks=())
    assert files_of(run.folder) == {}


# --- a transcript that was made, but cannot be saved ----------------------------------------------------


def everything(folder: Path) -> dict[str, tuple[bytes, int]]:
    """All files of a job with their times, but for the report of the attempts."""
    files = (path for path in folder.rglob("*") if path.is_file() and path.name != "transcription_attempts.json")
    return {path.relative_to(folder).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns) for path in files}


def full_disk(folder: Path, failing: str, refused: list[Path]):
    """For ``before_each_move``: the new file cannot take its place. The earlier ones can be put back."""

    def call(source: Path, target: Path) -> None:
        if target == folder / failing and source.parent.name != "earlier":
            refused.append(source)
            raise failure(errno.ENOSPC)

    return call


def attempts_of(folder: Path) -> list[dict[str, Any]]:
    return saved(folder, "transcription_attempts.json")["attempts"]


@every_model
@pytest.mark.parametrize("failing", PUT)
def test_a_retry_that_cannot_be_saved(run_faster, before_each_move, backend, called, failing):
    """The retry has failed, and the job goes on with the transcript it had, with the edits. Nothing is transcribed for that."""
    folder = run_faster(Child())
    for name, content in {**NOT_OURS, "transcript.txt": "edited text", "transcript.srt": "edited cues", "final.mp4": "video"}.items():
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text(content, encoding="utf-8")
    edited = {**saved(folder), "segments": [{**LINES[0], "text": "edited line"}]}
    (folder / "transcript.json").write_text(json.dumps(edited), encoding="utf-8")
    before, refused, options = everything(folder), [], {**backend, **ONE_TRY, **SMALL}

    child = Child(*called[:-1], wrote=2, segments=NEW)
    with before_each_move(full_disk(folder, failing, refused)), pytest.raises(OSError, match=os.strerror(errno.ENOSPC)):
        run_faster(child, **options)
    assert [(path.name, path.parent.parent) for path in refused] == [(failing, folder)] and child.models == called
    assert set(before) >= {*PUT, *NOT_OURS, "final.mp4"} and everything(folder) == before and not folders_of_runs(folder)
    report = attempts_of(folder)
    assert (report[-1]["status"], report[-1]["model"]) == ("failed", called[-1])
    assert "not saved" in report[-1]["error"] and os.strerror(errno.ENOSPC) in report[-1]["error"]

    resumed = Child(segments=NEW)
    run_faster(resumed, force=False, **options)
    assert resumed.models == [] and everything(folder) == before and attempts_of(folder) == report

    child = Child(*called[:-1], wrote=2, segments=NEW)
    run_faster(child, **options)
    made, asked = saved(folder), saved(folder, "transcription_settings.json")["settings"]
    assert child.models == called and is_new_text(folder)
    assert (made["model"], asked["whisper_model"], asked["whisper_backend"]) == (called[-1], "small", options["whisper_backend"])
    assert (made["backend"], made.get("fallback_from")) == (
        ("faster-whisper (fallback)", "funasr") if len(called) == 2 else (options["whisper_backend"], None)
    )
    new, resumed = everything(folder), Child()
    run_faster(resumed, force=False, **options)
    assert resumed.models == [] and everything(folder) == new and {name: new[name] for name in new if name not in PUT} == {
        name: before[name] for name in before if name not in PUT
    }


@every_model
@pytest.mark.parametrize("failing", PUT)
def test_a_first_transcript_that_cannot_be_saved(run, run_faster, before_each_move, backend, called, failing):
    options = {**backend, **ONE_TRY, **SMALL}
    with before_each_move(full_disk(run.folder, failing, [])), pytest.raises(OSError, match=os.strerror(errno.ENOSPC)):
        run_faster(Child(*called[:-1], segments=NEW), **options)
    assert files_of(run.folder) == {} and not folders_of_runs(run.folder)
    later = Child(*called[:-1], segments=NEW)
    run_faster(later, force=False, **options)
    assert later.models == called and is_new_text(run.folder) and len(files_of(run.folder)) == 4


@pytest.mark.parametrize("stuck", [False, True], ids=["put-back", "not-put-back"])
def test_a_canceled_run_whose_transcript_cannot_be_saved(run_faster, before_each_move, stuck):
    """It is canceled, not failed, unless the user has to know where the earlier transcript is."""
    folder = run_faster(Child())
    before, full = files_of(folder), full_disk(folder, "transcription_settings.json", [])

    def refused(source, target):
        full(source, target)
        if stuck and target == folder / "transcript.srt":
            raise failure(errno.ENOSPC)

    child = Child("small", wrote=3, error=QueueControlRequested("canceled"), segments=NEW)
    with before_each_move(refused), pytest.raises(RuntimeError) as error:
        run_faster(child, **SMALL)
    assert error.type is (RuntimeError if stuck else QueueControlRequested)
    kept = [path / "earlier" for path in folders_of_runs(folder)]
    assert files_of(folder) == {name: content for name, content in before.items() if not stuck or name != "transcript.srt"}
    assert [(files_of(path)["transcript.srt"], str(path) in str(error.value)) for path in kept] == [(before["transcript.srt"], True)] * stuck
    assert attempts_of(folder)[-1]["status"] == "failed" and "not saved" in attempts_of(folder)[-1]["error"]


def test_a_process_that_was_given_up_cannot_write_into_the_job(run_faster):
    """It is ended, but what it was about to write can still come, also when the next one is done."""
    folder = run_faster(Child())
    before, places = everything(folder), []

    class Hangs(Child):
        def __call__(self, command, **kwargs):
            places.append(Path(command[command.index("--job-dir") + 1]))
            return super().__call__(command, **kwargs)

    with pytest.raises(RuntimeError, match="no progress"):
        run_faster(Hangs("small", wrote=1, error=WorkerInfrastructureError("no progress")), **ONE_TRY, **SMALL)
    for name in ("transcript.txt", "transcript.srt", "transcript.json"):
        write_text_atomic(places[0] / name, "late")
    assert {name: content for name, content in everything(folder).items() if name in before} == before
    run_faster(Child(segments=NEW), **SMALL)
    assert is_new_text(folder) and models_of(folder) == ("small", "small")


@every_model
def test_the_paths_of_a_run_are_no_longer_than_they_were(run_faster, monkeypatch, backend, called):
    """Windows takes no path of more than 259 characters, and the folder of a job with a long name can have more than 170."""
    folder, move, written = run_faster(Child()), os.replace, []

    def watched(source, target):
        written.extend(len(str(Path(path).relative_to(folder))) for path in (source, target) if Path(path).is_relative_to(folder))
        move(source, target)

    monkeypatch.setattr(os, "replace", watched)
    run_faster(Child(*called[:-1], segments=NEW), **backend, **ONE_TRY, **SMALL)
    limit = len(f"..transcribe-heartbeat-{'0' * 32}.json.{os.getpid()}.{threading.get_ident()}.tmp")
    assert is_new_text(folder) and 40 < max(written) <= limit


def test_faster_whisper_uses_all_of_them(settings, tmp_path):
    assert settings.whisper_backend == "faster-whisper"
    assert transcribe.unused_transcription_settings(settings) == []
    assert "unused" not in transcribe._write_transcription_settings_snapshot(settings, tmp_path)


def test_the_settings_page_is_told_by_the_names_it_knows(settings):
    names = health._settings_payload(replace(settings, whisper_backend="cli"))["unused"]
    assert "WHISPER_WORD_TIMESTAMPS" not in names
    assert {"WHISPER_VAD_FILTER", "WHISPER_MODEL_FALLBACKS", "FASTER_WHISPER_DEVICE"} <= set(names)
    assert health._settings_payload(settings)["unused"] == []
    template = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    assert all(f"\n{name}=" in template for name in names)
