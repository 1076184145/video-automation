"""The Rust extension (video_automation_native) and the pure-Python code must give identical results.

Every test here needs the extension and carries the ``native`` marker. CI's fallback run deselects
them with ``-m "not native"``; the native run executes them with skips forbidden, so a missing
extension fails instead of passing green.

Inputs are seeded, synthetic and on a millisecond grid. Known divergences are pinned below with
strict xfails: fixing one turns its test into a failure, so the pin has to be removed with the fix.
"""

from __future__ import annotations

import json
import random
import struct
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from video_automation import cuts, media, native_cuts

pytestmark = pytest.mark.native

WORDS = ["hello", "world", "today", "clip", "review", "精彩", "片段", "测试", "🙂", "ok", "the", "highlight"]


@pytest.fixture(scope="module", autouse=True)
def native_extension():
    try:
        import video_automation_native
    except ImportError:
        pytest.skip("video_automation_native is not installed (CI forbids this skip in its native run)")
    assert native_cuts.cuts is not None, "native_cuts did not bind the extension's cuts module"
    return video_automation_native


def ms(rng: random.Random, low: float, high: float) -> float:
    """A random time on the millisecond grid."""
    return rng.randint(round(low * 1000), round(high * 1000)) / 1000


def random_ranges(rng: random.Random, duration: float, count: int) -> list[dict[str, float]]:
    # Starts are never negative: media.py's FFmpeg parsers cannot produce one (see the pinned divergence).
    ranges = []
    for _ in range(count):
        start = ms(rng, 0.0, duration)
        ranges.append({"start": start, "end": round(start + ms(rng, 0.0, 6.0), 3)})
    return ranges


def random_transcript(rng: random.Random, duration: float) -> dict[str, Any]:
    segments = []
    cursor = 0.0
    while cursor < duration:
        length = ms(rng, 0.2, 7.0)
        start, end = round(cursor, 3), round(min(duration, cursor + length), 3)
        words = []
        word_cursor = start
        while word_cursor < end and rng.random() < 0.9:
            word_end = round(min(end, word_cursor + ms(rng, 0.05, 0.9)), 3)
            words.append({"start": word_cursor, "end": word_end, "word": rng.choice(WORDS)})
            word_cursor = round(word_end + ms(rng, 0.0, 0.3), 3)
        text = " ".join(word["word"] for word in words) or rng.choice(WORDS) * rng.randint(1, 80)
        segment = {"start": start, "end": end, "text": text}
        if words and rng.random() < 0.7:
            segment["words"] = words
        segments.append(segment)
        cursor = round(end + ms(rng, 0.0, 2.0), 3)
    return {"segments": segments}


def python_invalid_segments(duration: float, silences: list, freezes: list) -> list[dict[str, Any]]:
    return cuts.build_invalid_segments(duration, {"silences": silences}, {"freezes": freezes}, native_enabled=False)


def python_scored(clips: list[dict[str, Any]], segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return cuts._score_content_value(cuts._attach_transcript_to_clips(clips, segments))


# --- cut planning --------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_invalid_range_merging_matches(seed):
    rng = random.Random(seed)
    duration = ms(rng, 0.5, 900.0)
    silences = random_ranges(rng, duration, rng.randint(0, 60))
    freezes = random_ranges(rng, duration, rng.randint(0, 60)) if rng.random() < 0.7 else []

    expected = python_invalid_segments(duration, silences, freezes)
    actual = native_cuts.merge_invalid_ranges(duration, silences, freezes)

    assert actual == expected


@pytest.mark.parametrize("seed", range(40))
def test_clip_generation_and_stabilization_matches(seed):
    rng = random.Random(1000 + seed)
    duration = ms(rng, 0.5, 900.0)
    invalid = python_invalid_segments(duration, random_ranges(rng, duration, rng.randint(0, 60)), [])
    # An even number of milliseconds keeps the min_gap / 2 padding on the millisecond grid (odd values are pinned below).
    min_gap = rng.randint(0, 500) * 2 / 1000
    min_clip = ms(rng, 0.0, 4.0)
    merge_gap = ms(rng, 0.0, 3.0)

    expected = cuts._clips_from_invalid_segments(
        duration, invalid, min_gap, min_clip_seconds=min_clip, merge_gap_seconds=merge_gap
    )
    actual = native_cuts.generate_and_stabilize_clips(duration, invalid, min_gap, min_clip, merge_gap)

    assert actual == expected


@pytest.mark.parametrize("seed", range(40))
def test_transcript_attachment_and_scoring_matches(seed):
    rng = random.Random(2000 + seed)
    duration = ms(rng, 1.0, 600.0)
    invalid = python_invalid_segments(duration, random_ranges(rng, duration, rng.randint(0, 40)), [])
    clips = cuts._clips_from_invalid_segments(duration, invalid, 0.35, min_clip_seconds=1.0, merge_gap_seconds=1.5)
    scenes = cuts._summarize_scenes({"scenes": [{"time": ms(rng, 0.0, duration)} for _ in range(rng.randint(0, 30))]}, duration)
    clips = cuts._attach_scenes_to_clips(clips, scenes)
    segments = cuts._summarize_segments(random_transcript(rng, duration))

    expected = python_scored(clips, segments)
    actual = native_cuts.attach_transcript_and_score(clips, segments)

    assert actual == expected


def test_generate_cuts_writes_the_same_plan_with_and_without_the_extension(settings, tmp_path, monkeypatch):
    rng = random.Random(77)
    duration = 180.0
    inputs = {
        "silence.json": {"silences": random_ranges(rng, duration, 25), "min_gap_seconds": 0.35},
        "freeze.json": {"freezes": random_ranges(rng, duration, 25)},
        "scene.json": {"scenes": [{"time": ms(rng, 0.0, duration)} for _ in range(12)]},
        "transcript.json": random_transcript(rng, duration),
    }
    native_calls: list[str] = []
    for name in ("merge_invalid_ranges", "generate_and_stabilize_clips", "attach_transcript_and_score"):
        original = getattr(native_cuts, name)
        monkeypatch.setattr(native_cuts, name, lambda *a, _o=original, _n=name: native_calls.append(_n) or _o(*a))

    plans = {}
    for toggle in ("true", "false"):
        job_dir = tmp_path / f"native-{toggle}"
        job_dir.mkdir()
        for name, payload in inputs.items():
            (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setenv("NATIVE_CUTS_ENABLED", toggle)
        native_calls.clear()
        plans[toggle] = cuts.generate_cuts(job_dir, duration, force=True)
        # NATIVE_CUTS_ENABLED really selects the path: all three native steps, or none.
        assert len(native_calls) == (3 if toggle == "true" else 0), native_calls

    assert plans["true"]["clips"] == plans["false"]["clips"]
    assert plans["true"]["invalid_segments"] == plans["false"]["invalid_segments"]
    assert len(plans["true"]["clips"]) > 1


# --- waveform ------------------------------------------------------------------------------------


def write_wav(path: Path, *, rate: int, frames: int, channels: int, width: int, rng: random.Random) -> None:
    extremes = [-32768, 32767, 0, 128, -128, 384, -384] if width == 2 else [0, 255, 128, 127, 129]
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        values = [rng.choice(extremes) if rng.random() < 0.05 else None for _ in range(frames * channels)]
        if width == 2:
            samples = [value if value is not None else rng.randint(-32768, 32767) for value in values]
            handle.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        else:
            handle.writeframes(bytes(value if value is not None else rng.randint(0, 255) for value in values))


def waveform(path: Path, *, native: bool) -> dict[str, Any]:
    payload = media._generate_waveform_fallback(path, reason="parity", tool="none", native_enabled=native)
    assert payload["source"] == ("rust_wave_fallback" if native else "python_wave_fallback")
    return payload


def is_half_millisecond_tie(frames: int, rate: int) -> bool:
    return (Fraction(frames, rate) * 1000).denominator == 2


@pytest.mark.parametrize("rate", [8000, 11025, 16000, 22050, 44100, 48000])
@pytest.mark.parametrize(("channels", "width"), [(1, 2), (2, 2), (3, 2), (1, 1), (2, 1)])
def test_waveform_matches(tmp_path, rate, channels, width):
    rng = random.Random(rate * 10 + channels * 3 + width)
    frames = rng.randint(1, rate * 3)
    while is_half_millisecond_tie(frames, rate):
        frames += 1
    path = tmp_path / "synthetic.wav"
    write_wav(path, rate=rate, frames=frames, channels=channels, width=width, rng=rng)

    python, native = waveform(path, native=False), waveform(path, native=True)

    for key in ("status", "sample_rate", "channels", "bits", "pixels_per_second", "duration", "data"):
        assert native[key] == python[key], key


# --- known divergences (open follow-ups) ---------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="known: Rust round_3 rounds half away from zero, Python round() half to even")
@pytest.mark.parametrize(
    ("duration", "invalid", "min_gap"),
    [
        # A clip ending exactly on a half millisecond.
        (10.0625, [], 0.35),
        # SILENCE_MIN_GAP_SECONDS with an odd number of milliseconds puts every padded boundary on a half millisecond.
        (60.0, [{"start": 10.0, "end": 12.0, "duration": 2.0, "drop": True, "reason": "silence"}], 0.333),
    ],
    ids=["clip-end-tie", "odd-ms-min-gap"],
)
def test_known_divergence_half_millisecond_rounding(duration, invalid, min_gap):
    expected = cuts._clips_from_invalid_segments(duration, invalid, min_gap, min_clip_seconds=0.0, merge_gap_seconds=0.0)
    actual = native_cuts.generate_and_stabilize_clips(duration, invalid, min_gap, 0.0, 0.0)
    assert actual == expected


@pytest.mark.xfail(strict=True, reason="known: the waveform duration uses the same half-away round_3")
def test_known_divergence_waveform_duration_on_a_half_millisecond_tie(tmp_path):
    path = tmp_path / "tie.wav"
    assert is_half_millisecond_tie(1000, 16000)
    write_wav(path, rate=16000, frames=1000, channels=1, width=2, rng=random.Random(5))
    assert waveform(path, native=True)["duration"] == waveform(path, native=False)["duration"]


@pytest.mark.xfail(strict=True, reason="known: a whitespace-only overlapping word gives Python empty text, Rust segment text")
def test_known_divergence_whitespace_only_word():
    clip = [{"start": 1.0, "end": 3.0, "duration": 2.0, "keep": True, "reason": "test", "scene_count": 0, "scene_times": []}]
    segments = cuts._summarize_segments({"segments": [{
        "start": 0.0, "end": 4.0, "text": "fallback text",
        "words": [
            {"start": 0.2, "end": 0.8, "word": "before"},
            {"start": 1.2, "end": 1.6, "word": " "},
            {"start": 3.2, "end": 3.6, "word": "after"},
        ],
    }]})
    assert native_cuts.attach_transcript_and_score(clip, segments) == python_scored(clip, segments)


@pytest.mark.xfail(strict=True, reason="found 2026-12-08: Python clamps a negative range start to 0, Rust drops the range")
@pytest.mark.parametrize(
    ("silences", "freezes"),
    [
        ([{"start": -0.448, "end": 5.252}], []),
        ([{"start": 3.07, "end": 4.889}], [{"start": -0.534, "end": 4.776}]),
    ],
    ids=["leading-silence", "leading-freeze"],
)
def test_known_divergence_negative_range_start(silences, freezes):
    duration = 120.0
    assert native_cuts.merge_invalid_ranges(duration, silences, freezes) == python_invalid_segments(duration, silences, freezes)
