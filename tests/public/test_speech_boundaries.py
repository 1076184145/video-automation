"""The automatic rough cut may shorten pauses, never the speech beside them.

v0.2.37 and earlier widened every detected pause by half of SILENCE_MIN_GAP_SECONDS on both sides, so each
cut removed up to 175 ms of speech per side and short words between two pauses disappeared. The setting is
the room to keep: a cut lies inside its pause and leaves that much of it.

Every planning test goes through generate_cuts twice: once with the Python planner and once with the Rust one
(``native`` marker). Neither can silently stand in for the other, see ``plan``. Inputs are synthetic times.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Callable

import pytest

from video_automation import cuts, native_cuts
from video_automation.clip_evaluator import ExcludedWindow, WordWindow, evaluate_clip_windows
from video_automation.clip_refinement import refine_clip_boundaries
from video_automation.clip_state import ClipWindow

Range = tuple[float, float]
Plan = Callable[..., list[dict[str, Any]]]

DURATION = 30.0
MIN_GAP = 0.35  # the defaults of SILENCE_MIN_GAP_SECONDS, CUT_MIN_CLIP_SECONDS and CUT_MERGE_GAP_SECONDS
MIN_CLIP = 2.0
MERGE_GAP = 1.5


def ranges(items: list[Range]) -> list[dict[str, float]]:
    return [{"start": start, "end": end, "duration": round(end - start, 3)} for start, end in items]


def write_job(
    job_dir: Path, silences: list[Range], freezes: list[Range] | None, min_gap: float, words: list[tuple[float, float, str]] | None = None
) -> Path:
    job_dir.mkdir(parents=True)
    payloads: dict[str, Any] = {"silence.json": {"silences": ranges(silences), "min_gap_seconds": min_gap}}
    if freezes is not None:
        payloads["freeze.json"] = {"freezes": ranges(freezes)}
    if words:
        segment = {"start": words[0][0], "end": words[-1][1], "text": "".join(text for _, _, text in words),
                   "words": [{"start": start, "end": end, "word": text} for start, end, text in words]}
        payloads["transcript.json"] = {"segments": [segment]}
    for name, payload in payloads.items():
        (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    return job_dir


@pytest.fixture(params=["python", pytest.param("native", marks=pytest.mark.native)])
def plan(request, settings, tmp_path, monkeypatch) -> Plan:
    """Plan a job with exactly the requested planner; a fallback to the other one fails the test."""
    def wrong_planner(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"the {request.param} planner was requested, but the other one ran")

    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "true" if request.param == "native" else "false")
    if request.param == "native":
        if native_cuts.cuts is None:
            pytest.skip("video_automation_native is not installed (CI forbids this skip in its native run)")
        monkeypatch.setattr(cuts, "_clips_from_invalid_segments", wrong_planner)
        monkeypatch.setattr(cuts, "_merge_ranges", wrong_planner)
    else:
        monkeypatch.setattr(native_cuts, "generate_and_stabilize_clips", wrong_planner)
        monkeypatch.setattr(native_cuts, "merge_invalid_ranges", wrong_planner)
    numbers = iter(range(10_000))

    def run(silences: list[Range], *, freezes: list[Range] | None = None, duration: float = DURATION, min_gap: float = MIN_GAP,
            min_clip: float = MIN_CLIP, merge_gap: float = MERGE_GAP) -> list[dict[str, Any]]:
        job_dir = write_job(tmp_path / "plans" / str(next(numbers)), silences, freezes, min_gap)
        return cuts.generate_cuts(job_dir, duration, force=True, min_clip_seconds=min_clip, merge_gap_seconds=merge_gap)["clips"]

    return run


def bounds(clips: list[dict[str, Any]]) -> list[Range]:
    return [(clip["start"], clip["end"]) for clip in clips]


def removed(clips: list[dict[str, Any]], duration: float = DURATION) -> list[Range]:
    edges = [0.0, *(time for clip in bounds(clips) for time in clip), duration]
    return [(start, end) for start, end in zip(edges[::2], edges[1::2], strict=True) if end > start]


def assert_speech_is_kept(clips: list[dict[str, Any]], pauses: list[Range], duration: float = DURATION) -> None:
    """Clips are in order, apart and inside the media, and everything removed lies inside one detected pause."""
    assert clips
    previous_end = 0.0
    for clip in clips:
        assert previous_end <= clip["start"] < clip["end"] <= duration
        assert clip["duration"] == round(clip["end"] - clip["start"], 3)
        previous_end = clip["end"]
    for start, end in removed(clips, duration):
        assert any(pause[0] <= start and end <= pause[1] for pause in pauses), f"{start}-{end} is not inside a pause"


# --- one pause ---------------------------------------------------------------------------------------


def test_a_pause_is_shortened_without_touching_the_speech_beside_it(plan):
    # The worked example: v0.2.37 kept 0-1.825 and 3.175-30 here.
    clips = plan([(2.0, 3.0)], min_clip=0.0, merge_gap=0.0)
    assert bounds(clips) == [(0.0, 2.175), (2.825, 30.0)]


@pytest.mark.parametrize(
    ("pause", "is_cut"),
    [(0.8, False), (1.149, False), (1.15, False), (1.151, True), (2.0, True), (12.0, True)],
)
def test_the_same_pauses_are_cut_as_before_and_each_leaves_the_room_to_keep(plan, pause, is_cut):
    # "Join segments closer than 1.5 s" is compared with the pause plus the 0.35 s of room, as it always was.
    silence = (9.2, round(9.2 + pause, 3))
    clips = plan([silence])
    assert_speech_is_kept(clips, [silence])
    if is_cut:
        assert bounds(clips) == [(0.0, 9.375), (round(silence[1] - 0.175, 3), 30.0)]
    else:
        assert bounds(clips) == [(0.0, 30.0)]


@pytest.mark.parametrize(
    ("min_gap", "min_clip", "merge_gap"), [(0.5, 2.5, 2.0), (0.35, 2.0, 1.5), (0.25, 1.5, 1.0)], ids=["gentle", "normal", "tight"]
)
def test_long_pauses_are_still_shortened_with_every_preset(plan, min_gap, min_clip, merge_gap):
    pauses = [(5.0, 8.0), (13.0, 15.5), (21.0, 26.0)]
    clips = plan(pauses, min_gap=min_gap, min_clip=min_clip, merge_gap=merge_gap)
    assert_speech_is_kept(clips, pauses)
    left = [round(pause[1] - pause[0] - (gone[1] - gone[0]), 3) for pause, gone in zip(pauses, removed(clips), strict=True)]
    assert left == [min_gap] * 3


@pytest.mark.parametrize("min_gap", [0.0, 0.333, 2.0, 5.0])
def test_unusual_room_settings_stay_inside_the_pause(plan, min_gap):
    pauses = [(0.0, 1.0), (6.0, 9.0), (14.0, 14.6), (20.0, 23.5)]
    clips = plan(pauses, min_gap=min_gap, min_clip=0.0, merge_gap=0.0)
    assert_speech_is_kept(clips, pauses)
    if min_gap == 0.0:
        assert removed(clips) == pauses
    if min_gap == 0.333:  # half of it is not a whole millisecond; both planners round up to keep no less than asked
        assert removed(clips)[1] == (6.167, 8.833)
    if min_gap == 5.0:  # more room than any pause between sounds has: nothing between sounds is cut
        assert bounds(clips) == [(0.0, 30.0)]


# --- short utterances --------------------------------------------------------------------------------


@pytest.mark.parametrize("pause", [2.0, 3.4], ids=["pauses-2.0s", "pauses-3.4s"])
@pytest.mark.parametrize("word", [0.165, 0.3, 0.6], ids=["word-0.165s", "word-0.3s", "word-0.6s"])
def test_a_short_word_between_two_pauses_is_kept(plan, word, pause):
    # 0.165 s is how long a spoken "dui" (Chinese "right") stays above the silence threshold.
    start, end = 10.0 + pause, round(10.0 + pause + word, 3)
    pauses = [(10.0, start), (end, round(end + pause, 3))]
    clips = plan(pauses)
    assert_speech_is_kept(clips, pauses)
    assert any(clip["start"] <= start and end <= clip["end"] for clip in clips)
    assert removed(clips), "a pause this long must still be shortened"


def test_a_click_between_two_pauses_does_not_split_them(plan):
    # Up to 0.12 s of sound between two pauses counts as a click and goes with them.
    clips = plan([(10.0, 12.0), (12.1, 14.0)])
    assert bounds(clips) == [(0.0, 10.175), (13.825, 30.0)]


# --- leading and trailing silence --------------------------------------------------------------------


def test_leading_and_trailing_silence_are_removed_up_to_the_room(plan):
    pauses = [(0.0, 2.0), (27.0, 30.0)]
    clips = plan(pauses)
    assert bounds(clips) == [(1.825, 27.175)]


@pytest.mark.parametrize(("sound", "is_kept"), [(0.1, False), (0.3, True)], ids=["click", "word"])
def test_a_sound_at_the_very_start_or_end(plan, sound, is_kept):
    pauses = [(sound, 4.0), (26.0, round(30.0 - sound, 3))]
    clips = plan(pauses)
    if is_kept:
        assert_speech_is_kept(clips, pauses)
    else:
        assert bounds(clips) == [(3.825, 26.175)]


def test_media_without_silence_is_kept_whole(plan):
    assert bounds(plan([])) == [(0.0, 30.0)]


# --- silence and freeze detections -------------------------------------------------------------------


def test_overlapping_silence_detections_count_as_one_pause(plan):
    clips = plan([(10.0, 13.0), (12.0, 15.0), (15.05, 16.0)])
    assert bounds(clips) == [(0.0, 10.175), (15.825, 30.0)]


def test_speech_over_a_frozen_picture_is_kept(plan):
    assert bounds(plan([], freezes=[(5.0, 15.0)])) == [(0.0, 30.0)]


def test_with_both_detections_only_their_overlap_is_shortened(plan):
    silences = [(5.0, 8.0), (14.0, 18.0), (22.0, 25.0)]
    freezes = [(3.0, 7.0), (14.5, 20.0)]  # speech before 5.0 and after 18.0 is over a still picture
    overlap = [(5.0, 7.0), (14.5, 18.0)]
    clips = plan(silences, freezes=freezes)
    assert_speech_is_kept(clips, overlap)
    assert bounds(clips) == [(0.0, 5.175), (6.825, 14.675), (17.825, 30.0)]


# --- any layout --------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(30))
def test_random_layouts_never_lose_speech(plan, seed):
    rng = random.Random(seed)

    def ms(low: float, high: float) -> float:
        return rng.randint(round(low * 1000), round(high * 1000)) / 1000

    pauses: list[Range] = []
    time = 0.0 if rng.random() < 0.5 else ms(0.13, 4.0)
    for _ in range(rng.randint(1, 40)):
        end = round(time + ms(0.35, 6.0), 3)
        pauses.append((time, end))
        time = round(end + ms(0.13, 5.0), 3)
    duration = pauses[-1][1] if rng.random() < 0.5 else time
    clips = plan(pauses, duration=duration, min_gap=ms(0.0, 1.0), min_clip=ms(0.0, 3.0), merge_gap=ms(0.0, 2.0))
    assert_speech_is_kept(clips, pauses, duration)


# --- boundary refinement on word times ---------------------------------------------------------------


def test_refinement_keeps_words_whose_times_run_into_the_pause(settings, tmp_path, monkeypatch):
    # Speech recognisers often time the last word before a pause too late and the first one after it too early.
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    words = [(7.0, 9.5, " check the left"), (9.5, 10.6, " tire."), (12.4, 13.4, " First"), (13.4, 20.0, " we park.")]
    job_dir = write_job(tmp_path / "job", [(10.0, 13.0)], None, MIN_GAP, words)
    planned = cuts.generate_cuts(job_dir, DURATION, force=True)

    state = refine_clip_boundaries(settings, job_dir)

    refined = json.loads((job_dir / "cuts.json").read_text(encoding="utf-8"))
    assert bounds(refined["clips"]) == bounds(planned["clips"]) == [(0.0, 10.175), (12.825, 30.0)]
    assert state["status"] == "accepted"


@pytest.mark.parametrize(
    ("window", "words", "expected"),
    [
        pytest.param((0.0, 10.175), [(9.5, 10.6)], [], id="end-in-the-pause-after-the-word"),
        pytest.param((12.825, 30.0), [(12.4, 13.4)], [], id="start-in-the-pause-before-the-word"),
        # Still repaired: the boundary is in the sound itself, or the word lies in the silence altogether.
        pytest.param((0.0, 9.8), [(9.5, 9.95)], [("end_inside_word", None, 9.95)], id="end-in-the-sound"),
        pytest.param((13.2, 30.0), [(13.05, 13.4)], [("start_inside_word", 13.05, None)], id="start-in-the-sound"),
        pytest.param((0.0, 10.175), [(10.05, 10.6)], [("end_inside_word", None, 10.05)], id="word-in-the-silence"),
    ],
)
def test_only_boundaries_that_cut_into_sound_need_repair(window, words, expected):
    report = evaluate_clip_windows(
        (ClipWindow(index=0, start=window[0], end=window[1]),),
        tuple(WordWindow(start, end, "word") for start, end in words),
        excluded_windows=(ExcludedWindow(10.0, 13.0, "silence"),),
        duration_seconds=DURATION,
        min_clip_seconds=MIN_CLIP,
        boundary_tolerance_seconds=0.08,
        max_boundary_shift_seconds=0.75,
    )
    assert [(issue.code, issue.suggested_start, issue.suggested_end) for issue in report.issues] == expected
