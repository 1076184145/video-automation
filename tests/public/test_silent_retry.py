"""Transcribing a job again does not replace its text by nothing.

A recording without any sound is transcribed like any other the first time. When it was tried again, whatever the model said
replaced the text the job had, corrections included: nothing at all, or a line it made up ("You", "Thank you"). A retry with
no sound at all is not begun now, and one that finds no speech leaves the earlier files as they are. Both are failures the
page explains, and not a new transcript.
"""

from __future__ import annotations

import json
import struct
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import pipeline_executor, transcribe, transcribe_runtime
from video_automation.api_job_utils import update_transcript_from_editor
from video_automation.resources import ExecutionGate
from video_automation.task_queue import QueueControlRequested

from pipeline_support import PROCESS_OPTIONS

EARLIER = {
    "transcript.txt": "a correction", "transcript.srt": "1\n00:00:00,000 --> 00:00:01,000\na correction\n",
    "transcript.json": json.dumps({"segments": [{"start": 0, "end": 1, "text": "a correction"}]}),
    "transcription_settings.json": json.dumps({"settings": {"whisper_model": "medium"}}), "final.mp4": "the last good video",
}
WORD = [{"start": 0.0, "end": 1.0, "text": "You"}]
NOTHING = [[], [{"start": 0.0, "end": 1.0, "text": " "}], [{"start": 1.0, "end": 1.0, "text": ""}]]
BACKENDS = ["cli", "faster-whisper", "funasr", "funasr-whisper"]


class Engine:
    """Stands in for every program that transcribes: counts how often one is started, and says what it is told to."""

    def __init__(self) -> None:
        self.runs, self.says, self.ends = 0, WORD, None

    def write(self, folder: Path, name: str) -> None:
        self.runs += 1
        text = "".join(f"{line['text'].strip()}\n" for line in self.says)
        srt = f"1\n00:00:00,000 --> 00:00:01,000\n{text}" if text.strip() else ""
        for kind, content in {"txt": text, "srt": srt, "json": json.dumps({"segments": self.says})}.items():
            (folder / f"{name}.{kind}").write_text(content, encoding="utf-8")
        if self.ends:
            raise self.ends


@pytest.fixture
def engine(monkeypatch) -> Engine:
    engine = Engine()

    def command(_settings: Any, _audio: Path, command: list[str]) -> Any:
        engine.write(Path(command[command.index("--output_dir") + 1]), "audio")
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(transcribe, "_run_whisper_command", command)
    for name in ("_run_faster_whisper_subprocess", "_run_funasr_subprocess"):
        monkeypatch.setattr(transcribe, name, lambda _settings, _audio, folder, **_: engine.write(folder, "transcript"))
    monkeypatch.setattr(transcribe, "GPU_EXECUTION_GATE", ExecutionGate())
    monkeypatch.setattr(transcribe, "_BACKEND_UNHEALTHY_UNTIL", {})
    return engine


@pytest.fixture
def retry(settings, fake_media, make_job, monkeypatch):
    """Transcribe a job again as the page does, and return the job."""
    monkeypatch.setattr(pipeline_executor, "transcribe_audio", transcribe.transcribe_audio)
    job = make_job(status="needs_review")

    def run(backend: str = "cli", **options: Any) -> Any:
        job.set_status("queued")
        return pipeline_executor.process_job(replace(settings, whisper_backend=backend), job, **{
            **PROCESS_OPTIONS, "force": True, "selected_stages": ["transcribe"], "expand_selected_dependencies": False,
            "completion_status": "needs_review", **options})

    run.folder = job.job_dir
    return run


def record(folder: Path, *samples: int, width: int = 2, silent: int = 200_000) -> None:
    """The sound of the job: a dozen seconds of digital silence, and then these samples."""
    with wave.open(str(folder / "audio.wav"), "wb") as handle:
        handle.setparams((1, width, 16000, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(width * silent) + b"".join(struct.pack("<h", sample) for sample in samples))


def had(folder: Path) -> None:
    for name, content in EARLIER.items():
        (folder / name).write_text(content, encoding="utf-8", newline="")


def files(folder: Path) -> dict[str, str]:
    return {name: (folder / name).read_text(encoding="utf-8") for name in EARLIER if (folder / name).exists()}


def lines(folder: Path) -> list[dict[str, Any]]:
    return json.loads((folder / "transcript.json").read_text(encoding="utf-8"))["segments"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_retry_without_any_sound_starts_no_model_and_keeps_what_the_job_has(retry, engine, backend):
    had(retry.folder)
    record(retry.folder)
    for _ in ("the first retry", "another one"):
        job = retry(backend)
        assert (job.status, job.error_advice["code"]) == ("failed", "silent_retry")
        assert job.error == "The extracted audio is completely silent, so the transcription was not started. The earlier transcript was kept."
        assert files(retry.folder) == EARLIER and engine.runs == 0
    assert not list(retry.folder.glob("_whisper*")) and not (retry.folder / "transcription_attempts.json").exists()
    assert retry(backend, force=False).status == "needs_review", "the job goes on with the transcript it has"
    assert files(retry.folder) == EARLIER and engine.runs == 0


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("nothing", NOTHING, ids=["no-lines", "a-blank-line", "a-line-without-length"])
def test_a_retry_that_finds_no_speech_keeps_what_the_job_has(retry, engine, backend, nothing):
    had(retry.folder)
    record(retry.folder, 900, -900)
    engine.says = nothing
    job = retry(backend)
    assert (job.status, job.error_advice["code"]) == ("failed", "no_speech_retry")
    assert job.error == "The transcription found no speech this time. The earlier transcript was kept."
    assert files(retry.folder) == EARLIER and engine.runs == 1 and not list(retry.folder.glob("_whisper*"))
    last = json.loads((retry.folder / "transcription_attempts.json").read_text(encoding="utf-8"))["attempts"][-1]
    assert last["status"] == "failed" and "found no speech this time" in last["error"]

    engine.says = WORD
    job = retry(backend)
    assert job.status == "needs_review" and not job.error
    assert lines(retry.folder) == WORD and files(retry.folder)["transcription_settings.json"] != EARLIER["transcription_settings.json"]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("says", [WORD, []], ids=["a-made-up-line", "nothing"])
def test_the_first_transcription_of_a_silent_recording_is_a_transcript(retry, engine, backend, says):
    record(retry.folder)
    engine.says = says
    assert retry(backend).status == "needs_review"
    assert lines(retry.folder) == says and engine.runs == 1


@pytest.mark.parametrize("sample", [1, -1])
def test_the_quietest_sound_is_a_sound(retry, engine, sample):
    had(retry.folder)
    record(retry.folder, sample)
    assert retry().status == "needs_review"
    assert lines(retry.folder) == WORD and engine.runs == 1


def test_text_whose_lines_were_cleared_in_the_editor_can_be_replaced_by_nothing(retry, engine):
    """This is how somebody gets rid of text that does not belong to the recording."""
    had(retry.folder)
    record(retry.folder)
    engine.says = []
    update_transcript_from_editor(retry.folder, [{"start": 0, "end": 1, "text": ""}])
    assert retry().status == "needs_review"
    assert lines(retry.folder) == [] and engine.runs == 1


def test_text_without_lines_is_kept_too(retry, engine):
    """A command that writes no JSON leaves its text in the TXT."""
    had(retry.folder)
    record(retry.folder)
    (retry.folder / "transcript.json").write_text('{"segments": []}', encoding="utf-8")
    assert retry().status == "failed" and engine.runs == 0


def test_an_incomplete_transcript_is_made_again(retry, engine):
    had(retry.folder)
    record(retry.folder)
    (retry.folder / "transcript.srt").unlink()
    assert retry(force=False).status == "needs_review"
    assert lines(retry.folder) == WORD and engine.runs == 1


@pytest.mark.parametrize("backend", BACKENDS[1:])
def test_a_canceled_run_is_not_reported_as_one_without_speech(retry, engine, backend):
    had(retry.folder)
    record(retry.folder, 900)
    engine.says, engine.ends = [], QueueControlRequested("canceled")
    with pytest.raises(QueueControlRequested, match="canceled"):
        retry(backend)
    assert files(retry.folder) == EARLIER


def test_only_a_retry_reads_the_sound_and_only_up_to_the_first_sample(retry, engine, monkeypatch):
    read: list[int] = []
    frames = wave.Wave_read.readframes
    monkeypatch.setattr(wave.Wave_read, "readframes", lambda self, count: read.append(count) or frames(self, count))
    record(retry.folder, 1, silent=3_000_000)
    retry()
    assert set(read) <= {1}, "the length check reads no more than one frame, and nothing else is read the first time"
    read.clear()
    record(retry.folder, *[5] * 3_000_000, silent=0)
    retry()
    assert len([count for count in read if count > 1]) == 1


def test_what_cannot_be_read_or_has_other_samples_is_not_called_silent(tmp_path):
    silent, audio = transcribe_runtime._is_digital_silence, tmp_path / "audio.wav"
    record(tmp_path)
    assert silent(audio)
    record(tmp_path, width=1)
    assert not silent(audio), "the middle of 8-bit samples is 128"
    record(tmp_path, silent=0)
    assert not silent(audio)
    for content in (b"", b"another kind of file"):
        audio.write_bytes(content)
        assert not silent(audio)
    audio.unlink()
    assert not silent(audio)
