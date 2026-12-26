"""A chosen transcription language reaches every engine as the code it knows.

New Job and "Bring back your edit" send "English". The app wrote it in small letters, and the whisper command, which knows
"en" and "English", refused "english" and with it every job for which English was chosen.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from video_automation import api, pipeline_executor, transcribe, transcribe_runner
from video_automation.config import Settings
from video_automation.resources import ExecutionGate
from video_automation.transcribe_runtime import _language_code

WEB = Path(__file__).resolve().parents[2] / "web" / "js"
LINES = [{"start": 0.0, "end": 2.0, "text": "a line"}]


@pytest.mark.parametrize(("chosen", "code"), [
    *((name, "en") for name in ("English", "english", "ENGLISH", " English\t", "en", "EN", " en ", "en-US", "en-GB")),
    *((name, "zh") for name in ("Chinese", "chinese", " CHINESE ", "zh", "zh-CN", "cn")),
    ("ja", "ja"), ("ko", "ko"), ("JA", "ja"),
    *((name, None) for name in ("auto", "Auto", " auto ", "", "  ")),
])
def test_the_code_of_a_language(chosen, code):
    assert _language_code(chosen) == code


def test_every_language_the_page_offers_has_a_code_the_engines_know():
    form = re.search(r'<select id="whisper-language">(.*?)</select>', (WEB / "new-job-view.js").read_text(encoding="utf-8"), re.S)
    offered = set(re.findall(r'<option value="([^"]*)"', form[1]))
    bring = re.search(r"const languages = \[(.*?)\];", (WEB / "stage-path.js").read_text(encoding="utf-8"))
    offered |= set(re.findall(r'\["([^"]*)", t\(', bring[1]))
    settings = re.search(r'env: "WHISPER_LANGUAGE".*?options: \[(.*?)\]', (WEB / "settings.js").read_text(encoding="utf-8"))
    offered |= set(re.findall(r'"([^"]+)"', settings[1]))
    assert {name: _language_code(name) for name in offered} == {
        "English": "en", "en": "en", "Chinese": "zh", "zh": "zh", "ja": "ja", "ko": "ko", "auto": None, "": None}


# ----- what each engine is asked for -----


@pytest.fixture
def folder(tmp_path) -> Path:
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "audio.wav").write_bytes(b"")
    return folder


def asked_for(command: list[str]) -> str | None:
    assert command.count("--language") <= 1
    return command[command.index("--language") + 1] if "--language" in command else None


@pytest.mark.parametrize(("chosen", "code"), [("English", "en"), ("en", "en"), ("Chinese", "zh"), ("auto", None), ("", None)])
def test_the_command_is_asked_for_the_code_and_the_record_says_what_was_chosen(settings, folder, monkeypatch, chosen, code):
    asked: list[str | None] = []

    def whisper(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        asked.append(asked_for(command))
        (Path(command[command.index("--output_dir") + 1]) / "audio.json").write_text(json.dumps({"segments": LINES}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)
    monkeypatch.setattr(transcribe.subprocess, "run", whisper)
    transcribe.transcribe_audio(replace(settings, whisper_backend="cli", whisper_language=chosen), folder / "audio.wav", folder)
    assert asked == [code]
    record = json.loads((folder / "transcription_settings.json").read_text(encoding="utf-8"))
    assert record["settings"]["whisper_language"] == chosen


@pytest.mark.parametrize(("chosen", "code"), [("English", "en"), ("Chinese", "zh"), ("auto", None)])
def test_faster_whisper_gets_the_code(settings, folder, monkeypatch, chosen, code):
    asked: list[Any] = []

    class Model:
        def __init__(self, *_: Any, **__: Any) -> None: ...

        def transcribe(self, _audio: str, **options: Any) -> tuple[list[Any], Any]:
            asked.append(options["language"])
            return [], SimpleNamespace(language="en", duration=1.0)

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    # The process for it is started with the language as it was chosen.
    used = replace(settings, faster_whisper_device="cpu", faster_whisper_batch_size=1)
    monkeypatch.setattr(transcribe_runner.Settings, "load", lambda: used)
    monkeypatch.setattr(transcribe_runner.os, "_exit", lambda _code: None)
    transcribe_runner.main(["--audio", str(folder / "audio.wav"), "--job-dir", str(folder), "--language", chosen])
    assert asked == [code]


@pytest.mark.parametrize("backend", ["faster-whisper", "funasr-whisper"])
def test_the_processes_of_the_models_are_told_what_was_chosen(settings, folder, monkeypatch, backend):
    """Also Faster-Whisper when it stands in for FunASR, which does not use the language."""
    asked: list[tuple[str, str | None, str]] = []

    def process(command: list[str], *, env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        engine = command[command.index("--backend") + 1]
        asked.append((engine, asked_for(command), env["WHISPER_LANGUAGE"]))
        if engine == "funasr":
            return subprocess.CompletedProcess(command, 1, "", "no model")
        work = Path(command[command.index("--job-dir") + 1])
        for name, content in {"txt": "a line", "srt": "", "json": json.dumps({"segments": LINES})}.items():
            (work / f"transcript.{name}").write_text(content, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(transcribe, "_run_transcription_process", process)
    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)
    monkeypatch.setattr(transcribe, "_backend_attempt_timeout", lambda *_: 60.0)
    monkeypatch.setattr(transcribe, "GPU_EXECUTION_GATE", ExecutionGate())
    monkeypatch.setattr(transcribe, "_BACKEND_UNHEALTHY_UNTIL", {})
    used = replace(settings, whisper_backend=backend, funasr_persistent_worker=False, whisper_language="English")
    transcribe.transcribe_audio(used, folder / "audio.wav", folder)
    engines = ["funasr", "faster-whisper"] if backend == "funasr-whisper" else ["faster-whisper"]
    assert asked == [(engine, "English", "English") for engine in engines]


# ----- from the request to the engine -----


@pytest.mark.parametrize("default", ["auto", "zh"])
@pytest.mark.parametrize(("sent", "used"), [
    ({"whisper_language": "English"}, "en"), ({"whisper_language": " english "}, "en"), ({"whisper_language": "auto"}, None),
    ({"whisper_language": "Chinese"}, "zh"), ({"whisper_language": ""}, "default"), ({"whisper_language": "  "}, "default"),
    ({"whisper_language": None}, "default"), ({}, "default"),
], ids=["English", "spaces", "auto", "Chinese", "blank", "only-spaces", "null", "not-sent"])
def test_a_request_without_a_language_takes_the_one_in_the_settings(settings, fake_media, make_job, default, sent, used):
    """New jobs, the files of a batch and retries of saved jobs all come through here. "Auto" is a choice too: it is not
    replaced by the language in the settings."""
    given: list[Settings] = []
    fake_media.hooks["transcribe_audio"] = lambda settings, *_, **__: given.append(settings)
    settings = replace(settings, whisper_language=default)
    job_settings, options = api._queued_process_config(settings, {"path": "video.mp4", **sent})
    pipeline_executor.process_job(job_settings, make_job(), **options)
    assert len(given) == 1
    assert _language_code(given[0].whisper_language) == (_language_code(default) if used == "default" else used)
