"""Transcription with the external whisper command (WHISPER_BACKEND=cli).

The command itself is replaced; what it does here was seen with openai-whisper 20250625: a file it cannot transcribe is
skipped with a line on its standard output, exit code 0 and no file, and a recording without speech gives a JSON file
without segments.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import transcribe

LINES = [{"start": 0.0, "end": 2.0, "text": "今天我们来看一下新的地图"}]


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


@pytest.fixture
def run(settings, tmp_path, monkeypatch):
    """Transcribe with a stand-in for the command and return the folder of the job."""
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "audio.wav").write_bytes(b"")
    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)

    def transcribe_with(whisper: Whisper, **changes: Any) -> Path:
        monkeypatch.setattr(transcribe.subprocess, "run", whisper)
        used = replace(settings, whisper_backend="cli", **changes)
        transcribe.transcribe_audio(used, folder / "audio.wav", folder, force=True)
        return folder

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
