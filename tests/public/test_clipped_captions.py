"""A short word that survives the cut keeps its caption; a word that was cut out does not get one.

Speech recognisers time short words late, into the pause after them. The edit cuts that pause, so the caption kept a
fraction of its time and fell under SUBTITLE_MIN_DURATION_SECONDS although the word was still heard. All results are
read back from the written ASS or SRT file. Inputs are synthetic times, except where a comment says they were measured.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from video_automation.project_exports import generate_project_exports
from video_automation.subtitle_translation import _write_translated_ass_outputs
from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles

Range = tuple[float, float]
Event = tuple[float, float, str]
Captions = Callable[..., list[Event]]

MINIMUM = 0.3  # the default of SUBTITLE_MIN_DURATION_SECONDS


def write_job(job_dir: Path, cues: list[Event], clips: list[Any], pauses: list[Range], **word: Any) -> Path:
    job_dir.mkdir(parents=True)
    segments = [{"start": start, "end": end, "text": text} for start, end, text in cues]
    if word:
        for segment in segments:
            segment["words"] = [{"start": segment["start"], "end": segment["end"], "word": segment["text"], **word}]
    cuts = {
        "invalid_segments": [{"start": start, "end": end, "reason": "silence"} for start, end in pauses],
        "clips": [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1], "keep": True} for clip in clips],
    }
    (job_dir / "transcript.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")
    (job_dir / "cuts.json").write_text(json.dumps(cuts), encoding="utf-8")
    return job_dir


def read_ass(path: Path) -> list[Event]:
    def seconds(text: str) -> float:
        hours, minutes, rest = text.split(":")
        return round(int(hours) * 3600 + int(minutes) * 60 + float(rest), 2)

    rows = [line.split(",", 9) for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue:")]
    return [(seconds(row[1]), seconds(row[2]), row[9]) for row in rows]


@pytest.fixture
def captions(settings, tmp_path) -> Captions:
    """Write the ASS file for an edit and return its events, checked for order, overlap and length of the video."""
    numbers = iter(range(10_000))

    def run(cues: list[Event], clips: list[Any], pauses: list[Range], *, used=settings, **word: Any) -> list[Event]:
        job_dir = write_job(tmp_path / "jobs" / str(next(numbers)), cues, clips, pauses, **word)
        events = read_ass(generate_clipped_ass_subtitles(used, job_dir, force=True))
        previous_end = 0.0
        for start, end, _ in events:
            assert previous_end <= start < end
            previous_end = end
        assert previous_end <= round(sum(end - start for start, end in map(bounds, clips)), 3) + 0.005
        return events

    return run


def bounds(clip: Any) -> Range:
    return (clip["start"], clip["end"]) if isinstance(clip, dict) else clip


def shown(events: list[Event], text: str) -> list[Range]:
    return [(start, end) for start, end, caption in events if caption == text]


def lasts(event: Range) -> float:
    return round(event[1] - event[0], 2)


# --- the reported case, with its measured times ------------------------------------------------------


def test_the_chinese_word_that_lost_its_caption_is_shown_once_in_its_place(captions):
    # Whisper: "dui" 11.140-11.720 s, probability 0.9662. The word is heard at 10.982-11.147 s and was kept, but the
    # pause after it was cut at 11.322 s, so 182 ms of the caption were left: 8.713-8.895 s on the edited timeline.
    cues = [(1.2, 5.0, "先把车停好"), (6.52, 9.2, "请从前面的十字路口出发"), (11.14, 11.72, "对。"), (13.44, 16.6, "这条路特别安静")]
    clips = [(1.342, 4.938), (6.023, 11.322), (13.211, 16.384)]
    pauses = [(0.0, 1.517), (4.763, 6.198), (8.76, 10.982), (11.147, 13.386), (16.209, 19.634)]
    events = captions(cues, clips, pauses, probability=0.9662)

    assert [text for _, _, text in events] == [text for _, _, text in cues]
    [(start, end)] = shown(events, "对。")
    assert end == pytest.approx(8.895, abs=0.006), "it ends with the clip, the cut stays where it is"
    assert start <= 8.713, "it is there when the word is heard (8.555 s) and not only after the late recogniser time"
    assert lasts((start, end)) == pytest.approx(0.58, abs=0.011), "the duration it was spoken with, not more"


# --- recogniser times that miss the sound ------------------------------------------------------------


@pytest.mark.parametrize(
    ("cue", "sound", "clip"),
    [
        # Measured on synthetic speech with Whisper medium: the cue starts after the sound has ended.
        pytest.param((9.26, 9.8, "Yes."), (8.787, 9.257), (8.612, 9.432), id="english-0.17s-of-the-cue-left"),
        pytest.param((5.7, 6.34, "好。"), (5.209, 5.473), (5.034, 5.648), id="chinese-nothing-of-the-cue-left"),
        pytest.param((57.26, 58.26, "再见。"), (59.551, 59.936), (59.395, 60.104), id="chinese-timed-before-the-sound"),
        pytest.param((7.74, 8.22, "对。"), (7.618, 7.783), (7.443, 7.958), id="chinese-0.04s-of-sound-under-the-cue"),
    ],
)
def test_a_word_timed_beside_its_sound_is_shown_with_the_sound(captions, cue, sound, clip):
    pauses = [(sound[0] - 2.3, sound[0]), (sound[1], sound[1] + 2.3)]
    events = captions([cue], [(sound[0] - 4.0, sound[0] - 2.1), clip], pauses)
    [(start, end)] = shown(events, cue[2])
    heard = (1.9 + sound[0] - clip[0], 1.9 + sound[1] - clip[0])
    assert min(end, heard[1]) - max(start, heard[0]) >= 0.5 * (heard[1] - heard[0])
    assert lasts((start, end)) >= MINIMUM


def test_a_caption_in_the_pause_after_captioned_speech_stays_out(captions):
    # Something the recogniser heard in the silence: the sound beside it is already captioned.
    events = captions([(2.0, 5.0, "We can go"), (5.05, 5.6, "Thank you.")], [(1.9, 5.175), (8.0, 10.0)], [(5.0, 8.1)])
    assert [text for _, _, text in events] == ["We can go"]


@pytest.mark.parametrize("sound_start", [1.0, 6.6], ids=["long-sound", "far-away"])
def test_a_caption_in_a_pause_is_not_put_on_any_other_sound(captions, sound_start):
    # 5 s of music have no caption either, and a sound 1.6 s away is not the word.
    sound = (sound_start, 6.0) if sound_start == 1.0 else (sound_start, 6.9)
    pauses = [(sound[1], 12.0)] if sound_start == 1.0 else [(0.0, 6.6), (6.9, 12.0)]
    cue = (6.1, 6.6, "Thank you.") if sound_start == 1.0 else (4.5, 5.0, "Thank you.")
    assert captions([cue], [(sound[0] - 0.1, sound[1] + 0.175)], pauses) == []


def test_two_captions_never_claim_the_same_sound(captions):
    events = captions([(5.35, 5.8, "Yes."), (6.0, 6.5, "Thank you.")], [(4.825, 5.475)], [(2.0, 5.0), (5.3, 9.0)])
    assert [text for _, _, text in events] == ["Yes."]


# --- either edge, first and last caption, both languages ---------------------------------------------


@pytest.mark.parametrize("text", ["Stop.", "停。"], ids=["english", "chinese"])
def test_clipped_at_the_start_the_caption_grows_to_the_right(captions, text):
    # The recogniser times the word too early; 0.2 s of the cue are left after the cut at 4.9 s.
    events = captions([(4.6, 5.1, text), (7.0, 8.0, "later")], [(4.9, 9.0)], [(2.0, 5.0)])
    assert shown(events, text) == [(0.0, 0.5)]


@pytest.mark.parametrize("text", ["Stop.", "停。"], ids=["english", "chinese"])
def test_clipped_at_the_end_the_caption_grows_to_the_left(captions, text):
    events = captions([(1.0, 2.0, "earlier"), (5.1, 5.6, text)], [(0.0, 5.3)], [(5.2, 9.0)])
    assert shown(events, text) == [(4.8, 5.3)]


def test_the_first_and_the_last_caption_stay_inside_the_video(captions):
    cues = [(0.6, 1.1, "Yes."), (3.0, 5.0, "in between"), (8.1, 8.6, "Bye.")]
    events = captions(cues, [(0.9, 8.3)], [(0.0, 1.0), (8.2, 10.0)])
    assert [text for _, _, text in events] == ["Yes.", "in between", "Bye."]
    assert (events[0][0], events[-1][1]) == (0.0, 7.4)
    assert all(lasts((start, end)) >= MINIMUM for start, end, _ in events)


# --- too little room ---------------------------------------------------------------------------------


def test_without_free_time_the_neighbour_gives_up_only_what_is_missing(captions):
    events = captions([(1.0, 5.1, "a whole sentence"), (5.1, 5.6, "now.")], [(0.0, 5.3)], [(5.25, 9.0)])
    assert events == [(1.0, 5.0, "a whole sentence"), (5.0, 5.3, "now.")]
    events = captions([(4.6, 5.1, "Now"), (5.1, 8.0, "a whole sentence")], [(4.9, 9.0)], [(2.0, 4.85)])
    assert events == [(0.0, 0.3, "Now"), (0.3, 3.1, "a whole sentence")]


def test_a_neighbour_without_time_to_spare_keeps_all_of_it(captions):
    # 0.5 s for two captions: the second one is shown for the 0.2 s there are, not over the first one or the next clip.
    events = captions([(4.8, 5.1, "Yes"), (5.1, 5.6, "now.")], [(4.8, 5.3), (9.0, 12.0)], [(5.25, 9.1)])
    assert events == [(0.0, 0.3, "Yes"), (0.3, 0.5, "now.")]


def test_a_neighbour_left_with_exactly_the_minimum_is_still_shown(captions):
    # 3.34 - 3.04 is 0.2999... in floating point.
    cues = [(1.34, 1.95, "One."), (7.88, 8.6, "Two."), (8.6, 8.97, "Three.")]
    events = captions(cues, [(0.0, 2.046), (6.335, 7.025), (8.305, 8.909)], [(1.871, 6.51), (6.85, 8.48), (8.734, 12.0)])
    assert events == [(1.34, 1.95, "One."), (2.74, 3.04, "Two."), (3.04, 3.34, "Three.")]


def test_in_a_clip_shorter_than_the_minimum_the_caption_fills_the_clip(captions):
    events = captions([(1.0, 2.0, "before"), (5.1, 5.6, "Go!")], [(0.0, 3.0), (5.0, 5.25), (9.0, 12.0)], [(3.0, 5.05), (5.2, 9.1)])
    assert events == [(1.0, 2.0, "before"), (3.0, 3.25, "Go!")]


# --- speech that was cut out -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "clips",
    [
        pytest.param([(0.0, 4.0), (6.0, 9.0)], id="word-cut-out"),
        pytest.param([(0.0, 5.15), (6.0, 9.0)], id="only-its-beginning-kept"),
        pytest.param([(0.0, 4.0), (5.4, 9.0)], id="only-its-end-kept"),
    ],
)
def test_a_word_that_was_removed_gets_no_caption(captions, clips):
    # "gone" is heard at 5.0-5.5 s. Less than half of it is left, so it was removed on purpose.
    cues = [(1.0, 3.0, "before"), (5.0, 5.6, "gone"), (7.0, 8.0, "after")]
    for pauses in ([(3.5, 5.0), (5.5, 6.5)], []):
        assert [text for _, _, text in captions(cues, clips, pauses)] == ["before", "after"]


def test_a_sentence_across_a_cut_is_not_shown_a_second_time(captions):
    # It is shown for 2.5 s before the cut; the 0.2 s after it stay without caption, as before.
    events = captions([(2.0, 7.0, "one long sentence")], [(0.0, 4.5), (6.8, 9.0)], [(4.4, 6.9)])
    assert events == [(2.0, 4.5, "one long sentence")]


def test_a_repeated_clip_repeats_the_restored_caption(captions):
    events = captions([(5.1, 5.6, "Stop.")], [(4.0, 5.3), (0.0, 1.0), (4.0, 5.3)], [(5.2, 9.0)])
    assert shown(events, "Stop.") == [(0.8, 1.3), (3.1, 3.6)]


# --- settings and the user's own text ----------------------------------------------------------------


def test_a_cue_below_the_minimum_before_the_edit_stays_out(captions, settings, tmp_path):
    cues = [(1.0, 3.0, "a sentence"), (5.1, 5.35, "uh")]
    unedited = read_ass(generate_ass_subtitles(settings, write_job(tmp_path / "unedited", cues, [], []), force=True))
    assert [text for _, _, text in unedited] == ["a sentence"]
    assert [text for _, _, text in captions(cues, [(0.0, 5.3)], [(5.2, 9.0)])] == ["a sentence"]


def test_the_configured_minimum_decides(captions, settings):
    cues, clips, pauses = [(5.1, 5.9, "Stop.")], [(0.0, 5.3)], [(5.2, 9.0)]
    long = captions(cues, clips, pauses, used=replace(settings, subtitle_min_duration_seconds=0.7))
    assert lasts(shown(long, "Stop.")[0]) == 0.8
    assert captions(cues, clips, pauses, used=replace(settings, subtitle_min_duration_seconds=0.9)) == []
    none = captions(cues, clips, pauses, used=replace(settings, subtitle_min_duration_seconds=0.0))
    assert shown(none, "Stop.") == [(5.1, 5.3)], "without a minimum nothing has to be restored"


def test_the_background_vocal_filter_sees_the_original_duration(captions, settings):
    # 2 s for two characters is sung, not spoken; a cut that leaves 0.2 s of it does not turn it into a short word.
    cues, clips, pauses = [(5.1, 7.1, "啊啊")], [(0.0, 5.3)], [(5.2, 9.0)]
    assert captions(cues, clips, pauses) == []
    without = captions(cues, clips, pauses, used=replace(settings, subtitle_music_vocal_filter_enabled=False))
    assert len(without) == 1


@pytest.mark.parametrize("own_text", ["My own words", ""], ids=["text", "blank"])
def test_the_users_own_caption_replaces_the_recognised_one(captions, own_text):
    clip = {"start": 4.8, "end": 5.3, "keep": True, "subtitle_override": True, "subtitle_text": own_text}
    events = captions([(1.0, 2.0, "before"), (5.1, 5.6, "Stop.")], [(0.0, 3.0), clip], [(3.0, 5.0), (5.2, 9.0)])
    assert [text for _, _, text in events] == ["before", own_text][: 2 if own_text else 1]


# --- nothing else changes ----------------------------------------------------------------------------


def test_without_an_edit_the_captions_are_the_unedited_ones(settings, tmp_path):
    cues = [(1.0, 3.0, "a sentence"), (3.0, 3.2, "uh"), (4.9, 5.4, "Stop."), (9.6, 10.0, "end")]
    for number, clips in enumerate(([], [(0.0, 10.0)])):
        job_dir = write_job(tmp_path / str(number), cues, clips, [(3.3, 5.0), (5.3, 9.0)])
        clipped = generate_clipped_ass_subtitles(settings, job_dir, force=True).read_text(encoding="utf-8")
        assert clipped == generate_ass_subtitles(settings, job_dir, force=True).read_text(encoding="utf-8")


def test_the_translated_captions_follow_the_same_rule(settings, tmp_path):
    cues = [(1.0, 2.0, "before"), (5.1, 5.6, "Right.")]
    job_dir = write_job(tmp_path / "job", cues, [(0.0, 5.3)], [(5.2, 9.0)])
    transcript = {"segments": [{"start": start, "end": end, "text": text} for start, end, text in cues]}
    _write_translated_ass_outputs(settings, job_dir, "en", transcript)
    assert shown(read_ass(job_dir / "subtitles_translated_en_clipped.ass"), "Right.") == [(4.8, 5.3)]


def test_the_exported_srt_keeps_its_times_and_gains_only_a_word_without_any(settings, tmp_path):
    # The export has no minimum duration: "Stop." keeps its 0.2 s. "Yes." is timed behind the cut altogether.
    cues = [(1.0, 2.0, "before"), (5.1, 5.6, "Stop."), (9.6, 10.1, "Yes.")]
    job_dir = write_job(tmp_path / "job", cues, [(0.0, 5.3), (8.9, 9.4)], [(5.2, 9.0), (9.225, 12.0)])
    generate_project_exports(settings, job_dir, targets=["jianying"], force=True)
    srt = (job_dir / "project_exports" / "jianying_package" / "subtitles.srt").read_text(encoding="utf-8")
    found = re.findall(r"(\S+) --> (\S+)\n(.*)", srt)
    assert found[:2] == [("00:00:01,000", "00:00:02,000", "before"), ("00:00:05,100", "00:00:05,300", "Stop.")]
    assert [text for _, _, text in found] == ["before", "Stop.", "Yes."]
    assert "00:00:05,300" <= found[2][0] < found[2][1] == "00:00:05,800"


@pytest.mark.parametrize("seed", range(60))
def test_random_edits_show_every_kept_word_once_and_no_removed_one(captions, settings, seed):
    # Words between pauses, timed up to 0.3 s late or 0.1 s early, cut like the planner does (0.175 s of each pause is
    # kept) or removed altogether. The vocal filter is off because one made-up word may last for seconds here.
    rng = random.Random(seed)
    time, sounds, pauses, cues = 0.0, [], [], []
    for number in range(rng.randint(2, 12)):
        pause_end = round(time + rng.uniform(0.8, 3.0), 3)
        pauses.append((time, pause_end))
        time = round(pause_end + rng.choice([rng.uniform(0.15, 0.6), rng.uniform(1.0, 4.0)]), 3)
        sounds.append((pause_end, time))
        start = round(pause_end + rng.uniform(-0.1, 0.3), 3)
        cues.append((start, round(max(start + 0.31, time + rng.uniform(0.1, 0.7)), 3), f"word{number}"))
    pauses.append((time, time + 3.0))
    kept = [rng.random() < 0.8 for _ in sounds]
    if not any(kept):
        kept[0] = True
    clips = [(round(start - 0.175, 3), round(end + 0.175, 3)) for (start, end), keep in zip(sounds, kept, strict=True) if keep]
    events = captions(cues, clips, pauses, used=replace(settings, subtitle_music_vocal_filter_enabled=False))

    offset, mapped = 0.0, {}
    for number, ((start, end), keep) in enumerate(zip(sounds, kept, strict=True)):
        if not keep:
            continue
        clip = (round(start - 0.175, 3), round(end + 0.175, 3))
        mapped[f"word{number}"] = (offset, offset + clip[1] - clip[0])
        offset += clip[1] - clip[0]
    assert [text for _, _, text in events] == list(mapped)
    for start, end, text in events:
        assert mapped[text][0] - 0.006 <= start and end <= mapped[text][1] + 0.006, "inside its own clip"
        assert lasts((start, end)) >= MINIMUM
