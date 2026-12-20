"""A short word that was said on its own keeps its caption at the default settings.

SUBTITLE_MIN_DURATION_SECONDS leaves out captions of less than 0.3 s, which removes noise but also "对。" or "Go." when
the recogniser was sure of them: those words are often timed at 0.18-0.28 s. They are now shown for the minimum, inside
the free time around them. What was not confidently recognised, is a sound marker or was cut out stays out. All results
are read back from the written ASS file, uncut and edited. Times marked as measured come from synthetic speech.
"""

from __future__ import annotations

import json
import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import subtitle_translation
from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles, prepare_subtitle_segments

from test_clipped_captions import MINIMUM, lasts, read_ass, shown

Word = tuple[float, float, str, float]  # start, end, text and probability


def write_job(job_dir: Path, words: list[Word], clips: list[Any], pauses: list[tuple[float, float]], duration: float) -> Path:
    job_dir.mkdir(parents=True)
    segments = [
        {"start": start, "end": end, "text": text, "words": [{"start": start, "end": end, "word": text, "probability": probability}]}
        for start, end, text, probability in words
    ]
    cuts = {
        "duration_seconds": duration,
        "invalid_segments": [{"start": start, "end": end, "reason": "silence"} for start, end in pauses],
        "clips": [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1], "keep": True} for clip in clips],
    }
    for name, payload in {"transcript.json": {"segments": segments}, "cuts.json": cuts, "manifest.json": {"duration_seconds": duration}}.items():
        (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    return job_dir


@pytest.fixture
def both(settings, tmp_path):
    """The captions of the uncut and of the edited video, each checked for order, overlap and the length of the video."""
    numbers = iter(range(10_000))

    def run(words, clips, pauses, *, used=settings, duration=40.0):
        job_dir = write_job(tmp_path / "jobs" / str(next(numbers)), words, clips, pauses, duration)
        results = []
        for make, length in (
            (generate_ass_subtitles, duration),
            (generate_clipped_ass_subtitles, sum(b - a for a, b in ((c["start"], c["end"]) if isinstance(c, dict) else c for c in clips))),
        ):
            events = read_ass(make(used, job_dir, force=True))
            previous_end = 0.0
            for start, end, _ in events:
                assert previous_end <= start < end
                previous_end = end
            assert previous_end <= round(length, 3) + 0.005
            results.append(events)
        return results

    return run


def texts(events) -> list[str]:
    return [text for _, _, text in events]


# --- confidently recognised words ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "sound"),
    [
        pytest.param((17.78, 18.0, "Go", 0.98), (17.69, 17.98), id="english-0.22s-measured"),
        pytest.param((4.86, 5.06, "对", 0.97), (4.83, 5.03), id="chinese-0.20s-measured"),
        pytest.param((10.84, 11.12, "对,", 0.64), (10.98, 11.15), id="chinese-unsure-but-likely-measured"),
        pytest.param((14.12, 14.3, "Yes.", 0.5), (14.0, 14.2), id="at-the-confidence-limit"),
        pytest.param((14.35, 14.55, "Yes.", 0.9), (14.0, 14.3), id="timed-in-the-pause-after-its-sound"),
    ],
)
def test_a_short_word_between_pauses_is_shown_once_with_its_sound(both, word, sound):
    before, after = (sound[0] - 2.5, sound[0]), (sound[1], sound[1] + 2.5)
    clip = (round(sound[0] - 0.175, 3), round(sound[1] + 0.175, 3))
    uncut, edited = both([(0.5, 1.5, "before", 0.9), word, (25.0, 26.0, "after", 0.9)], [(0.0, 2.0), clip, (24.0, 27.0)], [before, after])

    for events, offset in ((uncut, 0.0), (edited, 2.0 - clip[0])):
        assert texts(events) == ["before", word[2], "after"]
        [(start, end)] = shown(events, word[2])
        assert lasts((start, end)) >= MINIMUM
        heard = (sound[0] + offset, sound[1] + offset)
        assert min(end, heard[1]) - max(start, heard[0]) >= 0.5 * (heard[1] - heard[0]), "an unrelated time is a miss"
    [(start, end)] = shown(edited, word[2])
    assert 2.0 <= start and end <= round(2.0 + clip[1] - clip[0], 2) + 0.005, "never past a cut"


def test_exactly_the_minimum_needs_no_help_and_just_below_it_does(both):
    words = [(1.0, 1.3, "uh", 0.1), (5.0, 5.299, "right", 0.9), (9.0, 9.299, "er", 0.1), (12.2, 12.5, "ok", 0.9)]
    uncut, edited = both(words, [(0.0, 20.0)], [(2.0, 4.9), (5.4, 8.9)])
    assert uncut == edited
    assert uncut[0] == (1.0, 1.3, "uh")
    assert shown(uncut, "right") and lasts(shown(uncut, "right")[0]) >= MINIMUM
    assert uncut[2:] == [(12.2, 12.5, "ok")]


def test_the_word_at_the_very_start_and_end_of_the_video_stays_inside_it(both):
    uncut, edited = both([(0.0, 0.2, "Go.", 0.9), (9.8, 10.0, "Bye.", 0.9)], [(0.0, 0.4), (9.6, 10.0)], [(0.25, 9.75)], duration=10.0)
    assert texts(uncut) == texts(edited) == ["Go.", "Bye."]
    assert (uncut[0][0], uncut[1][1]) == (0.0, 10.0)
    assert all(lasts((start, end)) >= MINIMUM for start, end, _ in uncut + edited)


# --- too little room -------------------------------------------------------------------------------------


def test_the_caption_next_to_it_gives_up_only_spare_time(both):
    words = [(3.5, 5.0, "a whole sentence", 0.9), (5.0, 5.2, "now.", 0.9), (5.2, 6.9, "another sentence", 0.9)]
    uncut, edited = both(words, [(0.0, 9.0)], [(8.1, 12.0)])
    assert uncut == edited == [(3.5, 4.9, "a whole sentence"), (4.9, 5.2, "now."), (5.2, 6.9, "another sentence")]


@pytest.mark.parametrize(("texts_in", "joined"), [(("Yes", "go", "now"), "Yes go"), (("是", "走", "吧"), "是走")], ids=["english", "chinese"])
def test_without_any_spare_time_the_word_joins_the_caption_it_touches(both, texts_in, joined):
    # Three words in 0.8 s: no caption can give anything up, so the short one is read together with its neighbour.
    words = [(5.0, 5.3, texts_in[0], 0.9), (5.3, 5.5, texts_in[1], 0.9), (5.5, 5.8, texts_in[2], 0.9)]
    # Each word is a segment of its own here, so the recogniser's grouping does not join them first.
    uncut, edited = both(words, [(4.9, 5.9)], [(1.0, 4.95), (5.85, 9.0)])
    assert uncut == [(5.0, 5.5, joined), (5.5, 5.8, texts_in[2])]
    assert edited == [(0.1, 0.6, joined), (0.6, 0.9, texts_in[2])]


def test_two_short_words_in_a_row_are_both_shown(both):
    words = [(5.0, 5.2, "Yes.", 0.9), (6.1, 6.3, "No.", 0.9)]
    uncut, edited = both(words, [(4.8, 5.4), (5.9, 6.5)], [(2.0, 5.0), (5.22, 6.08), (6.32, 9.0)])
    assert texts(uncut) == texts(edited) == ["Yes.", "No."]
    assert all(lasts((start, end)) >= MINIMUM for start, end, _ in uncut + edited)


def test_alone_in_a_clip_shorter_than_the_minimum_it_fills_the_clip(both):
    _, edited = both([(1.0, 2.0, "before", 0.9), (5.02, 5.2, "Go!", 0.9)], [(0.0, 3.0), (5.0, 5.25), (9.0, 12.0)], [(3.0, 5.0), (5.2, 9.1)])
    assert edited == [(1.0, 2.0, "before"), (3.0, 3.25, "Go!")]


# --- what stays out --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "probability"),
    [("uh", 0.49), ("嗯", 0.2), ("uh", None), ("...", 0.99), ("。", 0.99), ("[Music]", 0.99), ("(cough)", 0.99), ("【掌声】", 0.99), ("♪", 0.99)],
)
def test_noise_and_sound_markers_stay_out(both, text, probability):
    for events in both([(1.0, 2.0, "before", 0.9), (5.0, 5.2, text, probability)], [(0.0, 6.0)], [(2.1, 4.9), (5.3, 9.0)]):
        assert texts(events) == ["before"]


def test_a_word_in_silence_without_a_sound_of_its_own_stays_out(both):
    # The nearest sounds are 2 s away or already captioned: nobody can hear this word.
    for events in both([(1.0, 2.0, "before", 0.9), (5.0, 5.2, "Thank", 0.9)], [(0.0, 8.0)], [(2.0, 8.0)]):
        assert texts(events) == ["before"]


@pytest.mark.parametrize("clips", [[(0.0, 4.0), (7.0, 9.0)], [(0.0, 5.05), (7.0, 9.0)]], ids=["cut-out", "mostly-cut-out"])
def test_a_removed_short_word_is_not_brought_back(both, clips):
    words = [(1.0, 2.0, "before", 0.9), (5.0, 5.2, "gone", 0.9), (7.5, 8.5, "after", 0.9)]
    uncut, edited = both(words, clips, [(2.1, 5.0), (5.2, 7.4)])
    assert (texts(uncut), texts(edited)) == (["before", "gone", "after"], ["before", "after"])


# --- settings --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("minimum", "expected"), [(0.0, 0.2), (0.2, 0.2), (0.3, 0.3), (0.7, 0.7)])
def test_the_configured_minimum_is_the_time_it_is_shown_for(both, settings, minimum, expected):
    used = replace(settings, subtitle_min_duration_seconds=minimum)
    for events in both([(5.0, 5.2, "Go.", 0.9), (9.0, 9.15, "uh", 0.1)], [(4.0, 7.0), (8.0, 10.0)], [(2.0, 5.0), (5.2, 8.5)], used=used):
        [(start, end)] = shown(events, "Go.")
        assert lasts((start, end)) == pytest.approx(expected, abs=0.011)
        assert texts(events) == (["Go.", "uh"] if minimum == 0 else ["Go."])


def test_replacements_still_apply(both, settings):
    used = replace(settings, subtitle_replacements=(("Go", "Start"),), profanity_words=("No",))
    for events in both([(5.0, 5.2, "Go.", 0.9), (9.0, 9.2, "No", 0.9)], [(4.0, 10.0)], [(2.0, 5.0), (5.2, 9.0)], used=used):
        assert texts(events) == ["Start.", settings.subtitle_censor_replacement]


# --- translated captions ------------------------------------------------------------------------------


@pytest.mark.parametrize(("translation", "expected"), [("Right.", ["before", "Right."]), ("", ["before"])], ids=["text", "left-blank"])
def test_a_translated_short_word_follows_its_source(settings, tmp_path, monkeypatch, translation, expected):
    job_dir = write_job(tmp_path / "job", [(1.0, 2.0, "之前", 0.9), (5.0, 5.2, "对。", 0.9), (8.0, 8.2, "呃", 0.1)], [(0.0, 9.0)], [(2.1, 5.0), (5.2, 8.0)], 9.0)
    answers = {"之前": "before", "对。": translation, "呃": "uh"}

    def translate(settings, *, user, **_: Any):
        return {"translations": [{"id": item["id"], "text": answers[item["text"]]} for item in json.loads(user)["segments"]]}

    monkeypatch.setattr(subtitle_translation, "call_structured_llm", translate)
    subtitle_translation.translate_subtitles(settings, job_dir, target_language="en", force=True)

    for name in ("subtitles_translated_en.ass", "subtitles_translated_en_clipped.ass"):
        events = read_ass(job_dir / name)
        assert texts(events) == expected
        assert all(lasts((start, end)) >= MINIMUM for start, end, _ in events)


# --- together -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(60))
def test_random_recordings_show_every_confident_word_once(both, settings, seed):
    # Words between pauses, many of them timed at 0.12-0.29 s, in clips cut like the planner does (0.175 s of pause kept).
    rng = random.Random(seed)
    time, sounds, pauses, words = 0.0, [], [], []
    for number in range(rng.randint(2, 12)):
        pause_end = round(time + rng.uniform(0.8, 3.0), 3)
        pauses.append((time, pause_end))
        time = round(pause_end + rng.uniform(0.15, 0.6), 3)
        sounds.append((pause_end, time))
        start = round(pause_end + rng.uniform(0.0, 0.12), 3)
        words.append((start, round(start + rng.uniform(0.12, 0.45), 3), f"word{number}", rng.choice([0.95, 0.95, 0.1])))
    pauses.append((time, time + 3.0))
    clips = [(round(start - 0.175, 3), round(end + 0.175, 3)) for start, end in sounds]
    uncut, edited = both(words, clips, pauses, duration=time + 3.0)

    expected = [text for start, end, text, probability in words if probability > 0.5 or round(end - start, 3) >= MINIMUM]
    assert texts(uncut) == texts(edited) == expected
    offset = 0.0
    places = {}
    for (start, end), word in zip(clips, words, strict=True):
        places[word[2]] = (offset, offset + end - start)
        offset += end - start
    for start, end, text in edited:
        assert places[text][0] - 0.006 <= start and end <= places[text][1] + 0.006, "inside its own clip"
        assert lasts((start, end)) >= MINIMUM


def test_captions_can_still_be_prepared_without_a_job(settings):
    """Nothing but the settings decides then, as before: no pauses and no end of the video are known."""
    used = replace(settings, subtitle_replacements=(("wrong", "right"),))
    segments = [{"start": 0.0, "end": 0.1, "text": "too short"}, {"start": 1.0, "end": 2.0, "text": "wrong word"}]
    assert prepare_subtitle_segments(used, segments) == [{"start": 1.0, "end": 2.0, "text": "right word"}]
