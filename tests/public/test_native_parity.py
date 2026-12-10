"""The Rust extension (video_automation_native) and the pure-Python code must give identical results.

Every test here needs the extension and carries the ``native`` marker. CI's fallback run deselects
them with ``-m "not native"``; the native run executes them with skips forbidden, so a missing
extension fails instead of passing green.

Inputs are seeded, synthetic and on a millisecond grid. Known divergences are recorded, not
unified: each is a strict xfail (raises=AssertionError) whose reason states the contract (the
Python result, which the fallback produces) and the actual Rust result. Fixing one turns its test
into a failure, so the record has to be removed with the fix.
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


def known_divergence(reason: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


@pytest.mark.parametrize(
    ("duration", "invalid", "min_gap"),
    [
        pytest.param(
            10.0625, [], 0.35, id="clip-end-tie",
            marks=known_divergence(
                "contract: clip boundaries rounded like Python round(x, 3) (half to even on the binary value); "
                "actual: Rust round_3 rounds half away from zero, so a clip ending at 10.0625 s ends at 10.063 "
                "(Python 10.062)"
            ),
        ),
        pytest.param(
            # SILENCE_MIN_GAP_SECONDS with an odd number of milliseconds puts every padded boundary on a half millisecond.
            60.0, [{"start": 10.0, "end": 12.0, "duration": 2.0, "drop": True, "reason": "silence"}], 0.333,
            id="odd-ms-min-gap",
            marks=known_divergence(
                "contract: padded boundaries rounded like Python round(x, 3); actual: with min_gap 0.333 the clip "
                "after a 10-12 s silence starts at 12.167 in Rust (Python 12.166)"
            ),
        ),
    ],
)
def test_known_divergence_half_millisecond_rounding(duration, invalid, min_gap):
    expected = cuts._clips_from_invalid_segments(duration, invalid, min_gap, min_clip_seconds=0.0, merge_gap_seconds=0.0)
    actual = native_cuts.generate_and_stabilize_clips(duration, invalid, min_gap, 0.0, 0.0)
    assert actual == expected


@known_divergence(
    "contract: waveform duration = Python round(frames / rate, 3); actual: 1000 frames at 16 kHz (0.0625 s) "
    "give 0.063 in Rust (Python 0.062), the same half-away round_3"
)
def test_known_divergence_waveform_duration_on_a_half_millisecond_tie(tmp_path):
    path = tmp_path / "tie.wav"
    assert is_half_millisecond_tie(1000, 16000)
    write_wav(path, rate=16000, frames=1000, channels=1, width=2, rng=random.Random(5))
    assert waveform(path, native=True)["duration"] == waveform(path, native=False)["duration"]


@known_divergence(
    "contract: a clip whose only overlapping word is whitespace gets empty transcript_text and speech_density 0 "
    "(Python); actual: Rust falls back to the segment text, so transcript_text 'fallback text', "
    "speech_density 0.464 and content_score 29.3 (Python 3.8)"
)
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


@pytest.mark.parametrize(
    ("silences", "freezes"),
    [
        pytest.param(
            [{"start": -0.448, "end": 5.252}], [], id="leading-silence",
            marks=known_divergence(
                "found 2026-12-08. contract: a range with a negative start is clamped to 0 and kept (Python: "
                "0-5.252 dropped as silence); actual: Rust drops the range, so no invalid segment at all"
            ),
        ),
        pytest.param(
            [{"start": 3.07, "end": 4.889}], [{"start": -0.534, "end": 4.776}], id="leading-freeze",
            marks=known_divergence(
                "found 2026-12-08. contract: the freeze is clamped to 0-4.776 and intersected with the silence "
                "(Python: 3.07-4.776 silence+freeze); actual: Rust drops the freeze, leaving 3.07-4.889 silence"
            ),
        ),
    ],
)
def test_known_divergence_negative_range_start(silences, freezes):
    duration = 120.0
    assert native_cuts.merge_invalid_ranges(duration, silences, freezes) == python_invalid_segments(duration, silences, freezes)
