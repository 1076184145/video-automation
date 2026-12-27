"""The pure-Python fallback behind the optional native extension.

These tests run with and without the extension. CI runs them twice: once with it installed
(VA_EXPECT_NATIVE=1) and once in a clean job without it (VA_EXPECT_NATIVE=0), and the first test
makes sure each run really exercises the path it claims to.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import struct
import wave
from pathlib import Path

import pytest

from video_automation import cuts, media, native_cuts, native_waveform

EXPECT_NATIVE_ENV = "VA_EXPECT_NATIVE"

CUT_INPUTS = {
    "silence.json": {
        "silences": [{"start": 2.0, "end": 4.5}, {"start": 20.0, "end": 23.0}, {"start": 41.0, "end": 41.2}],
        "min_gap_seconds": 0.35,
    },
    "freeze.json": {"freezes": [{"start": 1.5, "end": 5.0}, {"start": 19.0, "end": 22.0}]},
    "scene.json": {"scenes": [{"time": 10.0}, {"time": 30.0}]},
    "transcript.json": {"segments": [
        {"start": 0.0, "end": 9.0, "text": "opening words before the first pause"},
        {"start": 9.0, "end": 30.0, "text": "the main part of the synthetic recording", "words": [
            {"start": 9.0, "end": 9.4, "word": "the"}, {"start": 9.5, "end": 10.0, "word": "main"},
        ]},
        {"start": 30.0, "end": 60.0, "text": "a closing remark"},
    ]},
}


def test_the_run_exercises_the_expected_path():
    installed = importlib.util.find_spec("video_automation_native") is not None
    assert (native_cuts.cuts is not None) is installed, "native_cuts must bind the extension exactly when it is installed"
    expected = os.environ.get(EXPECT_NATIVE_ENV, "").strip()
    if expected:
        assert installed is (expected == "1"), f"{EXPECT_NATIVE_ENV}={expected} but the extension installed={installed}"


def write_cut_inputs(job_dir: Path) -> Path:
    job_dir.mkdir(parents=True)
    for name, payload in CUT_INPUTS.items():
        (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    return job_dir


def test_cut_planning_without_the_extension_matches_the_python_path(settings, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    reference = cuts.generate_cuts(write_cut_inputs(tmp_path / "python"), 60.0, force=True)

    # Native enabled, extension missing: every native step raises and the plan falls back to Python.
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "true")
    monkeypatch.setattr(native_cuts, "cuts", None)
    with caplog.at_level(logging.WARNING, logger="video_automation.cuts"):
        plan = cuts.generate_cuts(write_cut_inputs(tmp_path / "fallback"), 60.0, force=True)

    assert plan["clips"] == reference["clips"]
    assert plan["invalid_segments"] == reference["invalid_segments"]
    warnings = [record.getMessage() for record in caplog.records]
    assert any("Falling back to Python" in message for message in warnings), "the fallback must be logged"


def test_editor_rescoring_without_the_extension_matches_the_python_path(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    job_dir = write_cut_inputs(tmp_path / "job")
    plan = cuts.generate_cuts(job_dir, 60.0, force=True)
    edited = [{"start": clip["start"], "end": clip["end"], "keep": True} for clip in plan["clips"]]
    reference = cuts.update_cuts_from_editor(job_dir, edited)["clips"]

    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "true")
    monkeypatch.setattr(native_cuts, "cuts", None)
    assert cuts.update_cuts_from_editor(job_dir, edited)["clips"] == reference


def write_wav(path: Path, *, rate: int = 8000, frames: int = 4000) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        samples = [((index * 37) % 65536) - 32768 for index in range(frames)]
        handle.writeframes(struct.pack(f"<{frames}h", *samples))
    return path


@pytest.mark.parametrize(
    "native_error",
    [native_waveform.NativeWaveformUnavailable("not installed"), ValueError("invalid WAV header")],
    ids=["extension-missing", "extension-error"],
)
def test_waveform_falls_back_to_python(tmp_path, monkeypatch, native_error):
    path = write_wav(tmp_path / "audio.wav")
    reference = media._generate_waveform_fallback(path, reason="test", tool="none", native_enabled=False)

    def failing_native(*args, **kwargs):
        raise native_error

    monkeypatch.setattr(native_waveform, "generate_waveform", failing_native)
    payload = media._generate_waveform_fallback(path, reason="test", tool="none", native_enabled=True)

    assert payload["source"] == "python_wave_fallback"
    assert payload == reference


def test_waveform_with_native_disabled_never_calls_the_extension(tmp_path, monkeypatch):
    path = write_wav(tmp_path / "audio.wav")

    def unexpected(*args, **kwargs):
        raise AssertionError("NATIVE_WAVEFORM_ENABLED=false must not call the extension")

    monkeypatch.setattr(native_waveform, "generate_waveform", unexpected)
    payload = media._generate_waveform_fallback(path, reason="test", tool="none", native_enabled=False)

    assert payload["status"] == "ready"
    assert payload["duration"] == 0.5
    assert len(payload["data"]) == 2 * 10
