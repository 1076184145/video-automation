"""An empty or cut off audio.wav is named as what is wrong, before any model is started.

Reading its length raised a bare EOFError. Its text is empty, so the job failed without saying anything at all. A file cut
off after its header still said how long it should be: the model was given what was left of it, and the little it found
there replaced a good transcript.
"""

from __future__ import annotations

import json
import struct
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import media, pipeline_executor, transcribe
from video_automation.error_advisor import advise_error
from video_automation.resources import ExecutionGate
from video_automation.transcribe_runtime import _wav_duration_seconds

from pipeline_support import PROCESS_OPTIONS

LINES = [{"start": 0.0, "end": 1.0, "text": "a line"}]
EMPTY, CUT_OFF = "The extracted audio file is empty.", "The extracted audio file is cut off."
WHAT_TO_DO = " Re-run audio extraction, then retry transcription."


@pytest.fixture
def sound(tmp_path) -> bytes:
    """A whole WAV file: one second of silence but for one sample. (A retry without any sound is not begun, see test_silent_retry.)"""
    path = tmp_path / "silence.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(2 * 15999) + b"\1\0")
    return path.read_bytes()


@pytest.mark.parametrize(("size", "message"), [(0, EMPTY), (4, CUT_OFF), (20, CUT_OFF)], ids=["empty", "cut-off", "cut-off-later"])
def test_a_file_that_ends_before_its_sound_begins_is_an_error(tmp_path, sound, size, message):
    path = tmp_path / "audio.wav"
    path.write_bytes(sound[:size])
    with pytest.raises(RuntimeError) as error:
        _wav_duration_seconds(path)
    assert str(error.value) == message + WHAT_TO_DO


def chunks(*parts: tuple[bytes, bytes, int | None], riff: int | None = None) -> bytes:
    """A WAV file of these chunks. A size is the length of the chunk, unless one is given."""
    body = b"".join(name + struct.pack("<I", len(data) if size is None else size) + data + b"\0" * (len(data) % 2) for name, data, size in parts)
    return b"RIFF" + struct.pack("<I", 4 + len(body) if riff is None else riff) + b"WAVE" + body


TONE = b"".join(struct.pack("<h", 3000 if i % 40 < 20 else -3000) for i in range(16000))
FORMAT = (b"fmt ", struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16), None)
# FFmpeg writes a chunk with its name in front of the sound; one of odd length is followed by a byte that does not count.
LIST = (b"LIST", b"INFOISFT" + struct.pack("<I", 13) + b"Lavf62.3.100", None)
ODD = (b"LIST", LIST[1] + b"\0", None)


@pytest.mark.parametrize(("content", "message"), [
    (chunks(FORMAT, (b"data", TONE, None))[:44], CUT_OFF),
    (chunks(FORMAT, (b"data", TONE, None))[:-1], CUT_OFF),
    (chunks(FORMAT, LIST, (b"data", TONE, None))[:-1], CUT_OFF),
    (chunks(FORMAT, ODD, (b"data", TONE, None))[:9000], CUT_OFF),
    (chunks(FORMAT, (b"data", b"", None)), EMPTY),
], ids=["header-only", "one-byte-missing", "one-byte-missing-with-a-list", "much-missing", "no-samples"])
def test_the_length_in_the_header_is_not_believed_when_the_sound_is_missing(tmp_path, content, message):
    path = tmp_path / "audio.wav"
    path.write_bytes(content)
    with pytest.raises(RuntimeError) as error:
        _wav_duration_seconds(path)
    assert str(error.value) == message + WHAT_TO_DO


@pytest.mark.parametrize("content", [
    chunks(FORMAT, (b"data", TONE, None)),
    chunks(LIST, FORMAT, ODD, (b"data", TONE, None), LIST),
    chunks((b"fmt ", FORMAT[1] + b"\0\0", None), (b"data", TONE + b"\1", None)),
    chunks(FORMAT, (b"data", TONE, None), LIST)[:-9],
], ids=["plain", "with-other-chunks", "with-an-odd-byte", "only-a-later-chunk-is-cut"])
def test_a_whole_file_has_its_length_whatever_else_is_in_it(tmp_path, content):
    path = tmp_path / "audio.wav"
    path.write_bytes(content)
    assert _wav_duration_seconds(path) == 1.0


def test_silence_is_a_whole_file_and_what_cannot_be_read_is_left_to_the_engine(tmp_path, sound):
    path = tmp_path / "audio.wav"
    path.write_bytes(sound)
    assert _wav_duration_seconds(path) == 1.0
    path.write_bytes(b"a sound file of another kind, which FFmpeg may know")
    assert _wav_duration_seconds(path) == 0.0
    path.write_bytes(chunks(FORMAT, (b"data", TONE, 0xFFFFFFFF), riff=0xFFFFFFFF))  # written to a pipe, so its size was never known
    assert _wav_duration_seconds(path) == 0.0
    path.unlink()
    assert _wav_duration_seconds(path) == 0.0
    path.mkdir()
    assert _wav_duration_seconds(path) == 0.0


@pytest.mark.parametrize("message", [EMPTY, CUT_OFF])
def test_the_page_has_advice_for_it(message):
    advice = advise_error(message + WHAT_TO_DO, "transcribe")
    assert advice["code"] == "audio_damaged"
    assert [(action["type"], action["stage"]) for action in advice["actions"]] == [("rerun_stage", "extract_audio")]
    assert advise_error("transcription returned empty")["code"] == "empty_transcript", "a recording without speech is no damaged one"


# ----- a job -----

SAVED = {
    "transcript.txt": "earlier", "transcript.srt": "1\n00:00:00,000 --> 00:00:01,000\nearlier\n",
    "transcript.json": json.dumps({"segments": [{"start": 0, "end": 1, "text": "earlier"}]}),
    "transcription_settings.json": json.dumps({"settings": {"whisper_model": "medium"}}), "final.mp4": "the video of the earlier transcript",
}
BACKENDS = ["cli", "faster-whisper", "funasr", "funasr-whisper"]


@pytest.fixture
def engine(monkeypatch):
    """Stands in for every program that would transcribe, and counts how often one is started."""
    started: list[str] = []

    def write(folder: Path, name: str) -> None:
        started.append(name)
        for file, content in {"txt": "a line", "srt": "1\n", "json": json.dumps({"segments": LINES})}.items():
            (folder / f"transcript.{file}").write_text(content, encoding="utf-8")

    def command(_settings: Any, _audio: Path, command: list[str]) -> Any:
        folder = Path(command[command.index("--output_dir") + 1])
        started.append("cli")
        (folder / "audio.json").write_text(json.dumps({"segments": LINES}), encoding="utf-8")
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(transcribe, "_run_whisper_command", command)
    monkeypatch.setattr(transcribe, "_run_faster_whisper_subprocess", lambda _settings, _audio, folder, **_: write(folder, "faster-whisper"))
    monkeypatch.setattr(transcribe, "_run_funasr_subprocess", lambda _settings, _audio, folder, **_: write(folder, "funasr"))
    monkeypatch.setattr(transcribe, "GPU_EXECUTION_GATE", ExecutionGate())
    monkeypatch.setattr(transcribe, "_BACKEND_UNHEALTHY_UNTIL", {})
    return started


@pytest.fixture
def stage(settings, fake_media, make_job, monkeypatch):
    """Run one stage of a job again, as the page does, with the real transcription step."""
    monkeypatch.setattr(pipeline_executor, "transcribe_audio", transcribe.transcribe_audio)
    job = make_job(status="needs_review")

    def run(name: str, backend: str, **options: Any) -> Any:
        job.set_status("queued")
        return pipeline_executor.process_job(replace(settings, whisper_backend=backend), job, **{
            **PROCESS_OPTIONS, "force": True, "selected_stages": [name], "expand_selected_dependencies": False,
            "completion_status": "needs_review", **options})

    run.job = job
    return run


def saved(folder: Path) -> dict[str, str]:
    return {name: (folder / name).read_text(encoding="utf-8") for name in SAVED if (folder / name).exists()}


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(("size", "message"), [(0, EMPTY), (4, CUT_OFF), (44, CUT_OFF), (20000, CUT_OFF), (-1, CUT_OFF)],
                         ids=["empty", "cut-off", "header-only", "much-missing", "one-byte-missing"])
def test_a_retry_says_what_is_wrong_starts_no_model_and_changes_nothing(stage, engine, fake_media, sound, backend, size, message):
    job, audio = stage.job, stage.job.job_dir / "audio.wav"
    for name, content in SAVED.items():
        (job.job_dir / name).write_text(content, encoding="utf-8", newline="")
    audio.write_bytes(sound[:size])
    assert stage("transcribe", backend).status == "failed"
    assert job.error == message + WHAT_TO_DO and job.error_advice["code"] == "audio_damaged"
    assert engine == [] and not (job.job_dir / "transcription_attempts.json").exists() and not list(job.job_dir.glob("_whisper*"))
    assert saved(job.job_dir) == SAVED

    fake_media.hooks["extract_audio_outputs"] = lambda *_, **__: audio.write_bytes(sound)
    assert stage("extract_audio", backend).status == "needs_review"
    assert saved(job.job_dir) == SAVED
    assert stage("transcribe", backend).status == "needs_review" and not job.error
    assert engine == [{"funasr-whisper": "funasr"}.get(backend, backend)]
    assert json.loads(saved(job.job_dir)["transcript.json"])["segments"] == LINES


def test_a_job_that_goes_on_uses_the_transcript_it_has_and_one_without_speech_needs_no_sound(stage, engine):
    folder = stage.job.job_dir
    (folder / "audio.wav").write_bytes(b"")
    assert stage("transcribe", "cli", skip_transcribe=True).status == "needs_review"
    assert json.loads((folder / "transcript.json").read_text(encoding="utf-8")) == {"segments": []}
    for name, content in SAVED.items():
        (folder / name).write_text(content, encoding="utf-8", newline="")
    assert stage("transcribe", "cli", force=False).status == "needs_review"
    assert saved(folder) == SAVED and engine == []


def test_a_silent_recording_is_transcribed(stage, engine, sound):
    (stage.job.job_dir / "audio.wav").write_bytes(sound)
    assert stage("transcribe", "cli").status == "needs_review"
    assert engine == ["cli"]


@pytest.mark.parametrize("size", [0, 4], ids=["empty", "cut-off"])
def test_the_waveform_of_a_damaged_file_is_missing_and_no_error(settings, tmp_path, sound, size):
    """It is only a picture for the page. The transcription, which needs the sound, names the problem."""
    (tmp_path / "audio.wav").write_bytes(sound[:size])
    used = replace(settings, audiowaveform_path=tmp_path / "not-installed", native_waveform_enabled=False)
    waveform = media.generate_waveform(used, tmp_path / "audio.wav", tmp_path / "waveform.json")
    assert (waveform["status"], waveform["data"]) == ("failed", [])
