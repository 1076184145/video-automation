"""The SRT in a project export says each kept word once, where it is heard, and nothing that was cut out.

The recogniser returns segments of up to half a minute. The export used to repeat the whole text of a segment for every
clip that touched it. All results are read back from the files in the written packages; the parser below accepts only
consecutive numbers and intervals that are positive, in order, free of overlaps and inside the edited video.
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
from video_automation.subtitles import generate_clipped_ass_subtitles

from mp4_files import mp4
from test_clipped_captions import read_ass

Range = tuple[float, float]
Word = tuple[float, float, str]
Cue = tuple[float, float, str]
Export = Callable[..., list[Cue]]


def words_of(text: str, start: float = 0.0, each: float = 0.5) -> list[Word]:
    """One word after the other, ``each`` seconds long; Chinese text is split into characters."""
    tokens = text.split() if text.isascii() else re.findall(r"[^\W_]+[^\w\s]*" if " " in text else r"\w\W*", text)
    return [(round(start + i * each, 3), round(start + (i + 1) * each, 3), token) for i, token in enumerate(tokens)]


def segment(words: list[Word], text: str | None = None, *, timed: bool = True) -> dict[str, Any]:
    separator = " " if all(word.isascii() for _, _, word in words) else ""
    result: dict[str, Any] = {"start": words[0][0], "end": words[-1][1]}
    result["text"] = separator.join(word for _, _, word in words) if text is None else text
    if timed:
        result["words"] = [{"start": start, "end": end, "word": word, "probability": 0.9} for start, end, word in words]
    return result


def seconds(text: str) -> float:
    found = re.fullmatch(r"(\d\d):(\d\d):(\d\d),(\d{3})", text)
    assert found, text
    hours, minutes, rest, milliseconds = map(int, found.groups())
    return round(hours * 3600 + minutes * 60 + rest + milliseconds / 1000, 3)


def read_srt(path: Path, length: float) -> list[Cue]:
    cues: list[Cue] = []
    content = path.read_text(encoding="utf-8")
    for number, block in enumerate(content.strip("\n").split("\n\n") if content.strip() else [], start=1):
        index, times, *lines = block.split("\n")
        assert index == str(number), "numbers follow each other"
        start, end = map(seconds, times.split(" --> "))
        assert (cues[-1][1] if cues else 0.0) <= start < end <= length + 0.0011
        assert len(lines) == 1 and lines[0].strip() == lines[0] != ""
        cues.append((start, end, lines[0]))
    return cues


@pytest.fixture
def export(settings, tmp_path) -> Export:
    numbers = iter(range(10_000))

    def run(segments, clips, pauses=(), *, used=settings) -> list[Cue]:
        job_dir = tmp_path / "jobs" / str(next(numbers))
        job_dir.mkdir(parents=True)
        clips = [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1], "keep": True} for clip in clips]
        cuts = {"clips": clips, "invalid_segments": [{"start": a, "end": b, "reason": "silence"} for a, b in pauses]}
        (job_dir / "transcript.json").write_text(json.dumps({"segments": segments}), encoding="utf-8")
        (job_dir / "cuts.json").write_text(json.dumps(cuts), encoding="utf-8")
        (job_dir / "final.mp4").write_bytes(mp4(text="video"))  # copied into the export; nothing says which clips it shows
        result = generate_project_exports(used, job_dir, force=True)
        assert result["errors"] == []
        files = [job_dir / "project_exports" / name for name in ("jianying_package/subtitles.srt", "premiere/premiere_subtitles.srt")]
        assert files[0].read_bytes() == files[1].read_bytes()
        run.job_dir = job_dir
        return read_srt(files[0], sum(clip["end"] - clip["start"] for clip in clips if clip["keep"]))

    return run


def said(cues: list[Cue]) -> list[str]:
    return " ".join(text for _, _, text in cues).split()


ALPHABET = "Alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa quebec romeo sierra tango."


# --- one long segment over several clips -------------------------------------------------------------


def test_every_kept_word_is_there_once_and_the_removed_phrase_is_not(export):
    # 20 words in 10 s; "golf hotel india juliet" (3.0-5.0 s) was cut out of the middle.
    words = words_of(ALPHABET)
    clips = [(0.0, 1.5), (1.5, 3.0), (5.0, 7.5), (7.5, 10.0)]
    cues = export([segment(words)], clips)

    assert said(cues) == [word for start, end, word in words if end <= 3.0 or start >= 5.0]
    for start, end, text in cues:
        for word in text.split():
            [source] = [(a, b) for a, b, w in words if w == word]
            heard = source if source[1] <= 3.0 else (source[0] - 2.0, source[1] - 2.0)
            assert start <= heard[0] and heard[1] <= end, f"{word!r} is heard while its caption is shown"


def test_chinese_text_keeps_its_punctuation_and_gets_no_spaces(export):
    text = "先把车停好，再检查一下轮胎。请从前面的十字路口出发！"
    words = words_of(text)
    kept = [word for start, end, word in words if end <= 2.5 or start >= 6.0]
    cues = export([segment(words, text)], [(0.0, 2.5), (6.0, words[-1][1])])
    assert "".join(text for _, _, text in cues) == "".join(kept) == "先把车停好，请从前面的十字路口出发！"


def test_the_text_keeps_the_spacing_and_spelling_of_the_transcript(export):
    text = "Well, we can't stop: the café—open till 9.30—is full, isn't it? “Yes,” she said."
    tokens = ["Well,", "we", "can't", "stop:", "the", "café—open", "till", "9.30—is", "full,", "isn't", "it?", "“Yes,”", "she", "said."]
    words = [(i * 0.5, (i + 1) * 0.5, token) for i, token in enumerate(tokens)]
    assert " ".join(text for _, _, text in export([segment(words, text)], [(0.0, 7.0)])) == text
    cues = export([segment(words, text)], [(0.0, 2.0), (5.5, 7.0)])
    assert " ".join(text for _, _, text in cues) == "Well, we can't stop: “Yes,” she said."


def test_uncut_control(export):
    words = words_of(ALPHABET, start=1.0)
    cues = export([segment(words)], [(0.0, 12.0)])
    assert " ".join(text for _, _, text in cues) == ALPHABET
    assert (cues[0][0], cues[-1][1]) == (1.0, 11.0)
    for start, end, text in cues:
        spoken = [(a, b) for a, b, word in words if word in text.split()]
        assert (start, end) == (spoken[0][0], spoken[-1][1])


def test_pauses_that_were_cut_out_do_not_change_the_text(export):
    # "Stop." is timed 0.1 s into the pause after it and "Go." altogether in it, as recognisers do.
    words = [*words_of("We can leave now.", 1.0), (5.2, 5.5, "Stop."), (9.35, 9.8, "Go."), *words_of("That was it.", 14.0)]
    pauses = [(0.0, 1.0), (3.0, 5.0), (5.3, 9.0), (9.3, 14.0), (15.5, 20.0)]
    clips = [(0.825, 3.175), (4.825, 5.475), (8.825, 9.475), (13.825, 15.675)]
    cues = export([segment(words)], clips, pauses)
    assert [text for _, _, text in cues] == ["We can leave now.", "Stop.", "Go.", "That was it."]
    offsets = [0.0, 2.35, 3.0, 3.65, 5.5]
    for (start, end, _), first, last in zip(cues, offsets[:-1], offsets[1:], strict=True):
        assert first <= start < end <= last + 0.001, "each inside its own clip"


def test_reordered_clips_are_captioned_in_their_new_order(export):
    words = words_of(ALPHABET)
    cues = export([segment(words)], [(5.0, 10.0), (0.0, 3.0)])
    assert said(cues) == ALPHABET.split()[10:] + ALPHABET.split()[:6]


def test_a_phrase_cut_in_two_and_moved_is_split_between_its_places(export):
    cues = export([segment(words_of("one two three four"))], [(1.0, 2.0), (0.0, 1.0)])
    assert cues == [(0.0, 1.0, "three four"), (1.0, 2.0, "one two")]


def test_an_intentionally_repeated_clip_repeats_its_words(export):
    words = words_of(ALPHABET)
    cues = export([segment(words)], [(0.0, 3.0), (8.0, 10.0), (0.0, 3.0)])
    first = ALPHABET.split()[:6]
    assert said(cues) == first + ALPHABET.split()[16:] + first


def test_a_word_said_twice_stays_twice(export):
    cues = export([segment(words_of("no no no that is very very good"))], [(0.0, 1.5), (1.5, 4.0)])
    assert said(cues) == "no no no that is very very good".split()


def test_a_word_split_by_moving_clips_is_not_said_twice(export):
    # The clips meet in the middle of "three" (1.0-1.5 s) and were swapped.
    for cut in (1.1, 1.25, 1.4):
        assert sorted(said(export([segment(words_of("one two three four"))], [(cut, 2.0), (0.0, cut)]))) == ["four", "one", "three", "two"]


# --- segments without word times ---------------------------------------------------------------------


def between(clips: list[Range], end: float) -> list[Range]:
    """What the clips leave out, for a recording where that is only pauses."""
    edges = sorted(set(clips))
    gaps = zip([0.0, *(stop for _, stop in edges)], [*(start for start, _ in edges), end], strict=True)
    return [(stop, start) for stop, start in gaps if start > stop]


def test_without_word_times_the_text_is_shown_once_for_the_time_that_was_kept(export):
    whole = segment(words_of(ALPHABET), timed=False)
    clips = [(0.0, 1.5), (2.0, 4.0), (6.0, 10.0)]
    assert export([whole], clips, between(clips, 10.0)) == [(0.0, 7.5, ALPHABET)]
    assert export([whole], [(0.0, 12.0)]) == [(0.0, 10.0, ALPHABET)]
    # Moved apart: with the longer part, not with both.
    clips = [(6.0, 8.0), (0.0, 5.0)]
    assert export([whole], clips, between(clips, 10.0)) == [(2.0, 7.0, ALPHABET)]
    # Repeated on purpose: each time.
    clips = [(0.0, 5.0), (12.0, 14.0), (0.0, 5.0)]
    assert export([whole], clips, between(clips, 14.0)) == [(0.0, 5.0, ALPHABET), (7.0, 12.0, ALPHABET)]


def test_without_word_times_every_segment_keeps_its_own_place(export):
    segments = [segment(words_of(text, at), timed=False) for text, at in (("First sentence.", 0.0), ("Second one.", 2.0), ("Third one.", 5.0))]
    cues = export(segments, [(0.0, 2.5), (2.7, 3.5), (5.0, 6.0)], [(2.5, 2.7)])
    assert cues == [(0.0, 1.0, "First sentence."), (2.0, 2.8, "Second one."), (3.3, 4.3, "Third one.")]


def test_a_click_that_was_cut_out_does_not_take_a_line_without_word_times_with_it(export):
    whole = segment(words_of(ALPHABET), timed=False)
    assert said(export([whole], [(0.0, 3.0), (3.1, 10.0)])) == ALPHABET.split()


SPOKEN = "We open the hood PIN 4711 ZEBRA and check the oil."


def files_of(job_dir: Path) -> str:
    files = [path for path in (job_dir / "project_exports").rglob("*") if path.is_file() and path.suffix != ".mp4"]
    assert len(files) == 6, files
    return "\n".join(path.read_text(encoding="utf-8") for path in [*files, job_dir / "project_export_manifest.json"])


@pytest.mark.parametrize("clips", [[(0.0, 2.0), (3.5, 12.0)], [(3.5, 12.0), (0.0, 2.0)], [(3.5, 12.0)]], ids=["cut out", "reordered", "start cut off"])
def test_a_line_is_left_out_when_nobody_can_tell_which_words_were_cut_out_of_it(export, clips):
    lines = [segment(words_of(SPOKEN), timed=False), segment(words_of("That is all.", 7.0), timed=False)]
    assert [text for _, _, text in export(lines, clips)] == ["That is all."]
    files = files_of(export.job_dir)
    assert not re.search(r"\b(PIN|4711|ZEBRA)\b", files)  # whole words: a file time in the manifest can contain 4711

    # Both packages say which line it is by its time, and not what it said.
    records = json.loads((export.job_dir / "project_export_manifest.json").read_text(encoding="utf-8"))["exports"]
    assert [record["subtitles_left_out"] for record in records.values()] == [[{"start": 0.0, "end": 5.5}]] * 2
    for folder in ("premiere", "jianying_package"):
        note = (export.job_dir / "project_exports" / folder / "README_IMPORT.txt").read_text(encoding="utf-8")
        assert "Lines left out of the subtitle file: 1\n" in note and "00:00:00,000 - 00:00:05,500" in note
        assert note.count("Burned-in captions may still show these lines in full, including words you cut.") == 1


def test_several_lines_are_listed_and_the_next_export_writes_nothing(settings, export):
    lines = [segment(words_of(SPOKEN, start), timed=False) for start in (0.0, 6.0)]
    assert export(lines, [(0.0, 2.0), (3.5, 8.0), (9.5, 12.0)]) == []
    records = json.loads((export.job_dir / "project_export_manifest.json").read_text(encoding="utf-8"))["exports"]
    assert [[line["start"] for line in record["subtitles_left_out"]] for record in records.values()] == [[0.0, 6.0]] * 2
    note = (export.job_dir / "project_exports" / "premiere" / "README_IMPORT.txt").read_text(encoding="utf-8")
    assert "Lines left out of the subtitle file: 2\n" in note and "00:00:06,000 - 00:00:11,500" in note

    def written() -> dict[Path, int]:
        return {path: path.stat().st_mtime_ns for path in export.job_dir.rglob("*") if path.is_file()}

    before = written()
    generate_project_exports(settings, export.job_dir)
    assert written() == before


def test_nothing_is_said_about_lines_that_were_cut_out_as_a_whole(export):
    lines = [segment(words_of(SPOKEN), timed=False), segment(words_of("That is all.", 7.0), timed=False)]
    assert [text for _, _, text in export(lines, [(6.0, 12.0)])] == ["That is all."]
    files = files_of(export.job_dir)
    assert "ZEBRA" not in files and "left out" not in files and "left_out" not in files and "Burned-in" not in files


def test_removed_words_without_a_duration_do_not_go_to_the_word_before_them(export):
    line = segment(words_of(SPOKEN))
    for word in line["words"]:
        if word["word"] in ("PIN", "4711", "ZEBRA", "check"):
            word["end"] = word["start"]
    assert said(export([line], [(0.0, 1.9), (3.6, 12.0)])) == "We open the hood and check the oil.".split()


def test_words_that_share_a_time_are_left_out_when_a_part_of_it_was_cut(export):
    line = segment(words_of(SPOKEN))
    # Written anew in the editor: these five words have one time together, see transcript_edits.
    line["words"][3:8] = [{"start": 1.5, "end": 4.0, "word": "hood PIN 4711 ZEBRA and", "approximate": True}]
    assert said(export([line], [(0.0, 12.0)])) == SPOKEN.split()
    assert said(export([line], [(0.0, 2.0), (3.5, 12.0)])) == "We open the check the oil.".split()


# --- edited text -------------------------------------------------------------------------------------


def test_a_corrected_word_keeps_the_place_of_the_word_it_replaces(export):
    words = words_of("park the truck by the stop and wait here")
    edited = segment(words, "Park the red lorry by the stop, and wait here.")
    assert " ".join(text for _, _, text in export([edited], [(0.0, 9.0)])) == edited["text"]
    assert said(export([edited], [(0.0, 1.5), (3.0, 4.5)])) == "Park the red lorry and wait here.".split()


def test_a_rewritten_segment_is_shown_once(export):
    rewritten = segment(words_of("park the truck by the stop"), "XYZ 123")
    assert export([rewritten], [(0.0, 1.0), (2.0, 3.0)], [(1.0, 2.0)]) == [(0.0, 2.0, "XYZ 123")]
    assert export([rewritten], [(0.0, 1.0), (2.0, 3.0)]) == [], "nobody can tell whether it still says what was cut out"


def test_a_blanked_segment_stays_blank_and_the_numbers_have_no_gap(export, settings):
    segments = [segment(words_of("first line")), segment(words_of("not this", 2.0), ""), segment(words_of("um", 4.0)), segment(words_of("last line", 6.0))]
    used = replace(settings, subtitle_replacements=(("um", ""),))
    assert [text for _, _, text in export(segments, [(0.0, 8.0)], used=used)] == ["first line", "last line"]


@pytest.mark.parametrize("own_text", ["My own words", ""], ids=["text", "blank"])
@pytest.mark.parametrize("timed", [True, False], ids=["word-times", "segment-only"])
def test_the_users_own_caption_replaces_the_words_under_it(export, own_text, timed):
    own = {"start": 1.0, "end": 2.0, "keep": True, "subtitle_override": True, "subtitle_text": own_text}
    cues = export([segment(words_of("one two three four five six"), timed=timed)], [(0.0, 1.0), own, (2.0, 3.5)])
    mine = [(1.0, 2.0, own_text)] if own_text else []
    rest = [(0.0, 1.0, "one two"), (2.0, 3.0, "five six")] if timed else [(0.0, 1.0, "one two three four five six")]
    assert cues == sorted(rest + mine)


# --- the burned-in captions of the same job ----------------------------------------------------------


def burned_in(settings, job_dir: Path) -> str:
    events = read_ass(generate_clipped_ass_subtitles(settings, job_dir, force=True))
    return " ".join(text.replace(r"\N", " ") for _, _, text in events)


@pytest.mark.parametrize("timed", [True, False], ids=["word-times", "segment-only"])
@pytest.mark.parametrize(
    "clips", [[(0.0, 10.0)], [(0.0, 3.0), (5.0, 10.0)], [(0.0, 1.7), (2.3, 4.1), (7.2, 10.0)], [(5.0, 10.0), (0.0, 3.0)]],
    ids=["uncut", "phrase-removed", "cut-inside-words", "reordered"],
)
def test_the_export_and_the_video_say_the_same(export, settings, clips, timed):
    cues = export([segment(words_of(ALPHABET), timed=timed)], clips, () if timed else between(clips, 10.0))
    assert burned_in(settings, export.job_dir).split() == said(cues)
    assert len(said(cues)) == len(set(said(cues))), "nothing twice"


def test_a_clip_shorter_than_a_caption_does_not_start_the_text_again(export, settings):
    whole = segment(words_of(ALPHABET), timed=False)
    cues = export([whole], [(0.0, 3.0), (4.0, 4.2), (6.0, 10.0)], [(3.0, 4.0), (4.2, 6.0)])
    assert cues == [(0.0, 7.2, ALPHABET)]
    assert burned_in(settings, export.job_dir) == ALPHABET


@pytest.mark.parametrize("sung", [False, True], ids=["words-between-pauses", "one-long-sound"])
def test_text_over_several_clips_is_judged_by_the_time_it_was_spoken(export, settings, sung):
    # Ten characters in 12 s are background singing for the filter, unless most of the time is pauses.
    sounds = [(0.0, 12.0)] if sung else [(0.0, 0.8), (4.0, 4.8), (8.0, 8.8), (11.0, 12.0)]
    pauses = [(left[1], right[0]) for left, right in zip(sounds, sounds[1:], strict=False)]
    text = "好对停走左右快慢来去"
    cues = export([{"start": 0.0, "end": 12.0, "text": text}], [(0.0, 3.0), (3.5, 7.0), (7.5, 12.0)], pauses)
    assert cues == ([] if sung else [(0.0, 11.0, text)]), "the export leaves out only what speech was cut out of"
    assert burned_in(settings, export.job_dir) == ("" if sung else text)


# --- together ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(80))
def test_random_edits_export_exactly_the_kept_words(export, settings, seed):
    # Distinct words in long segments, gaps between some, cut anywhere between two words, clips dropped, moved, repeated.
    rng = random.Random(seed)
    words, segments, pauses, time = [], [], [], 0.0
    for _ in range(rng.randint(1, 3)):
        group = []
        for _ in range(rng.randint(3, 40)):
            gap = rng.choice([0.0, 0.0, 0.0, 0.1, rng.uniform(0.8, 3.0)])
            start = round(time + gap, 3)
            if gap > 0.5:
                pauses.append((time, start))
            time = round(start + rng.uniform(0.12, 0.6), 3)
            group.append((start, time, f"w{len(words) + len(group)}"))
        words += group
        segments.append(segment(group))
    edges = sorted(rng.sample([start for start, _, _ in words[1:]], min(len(words) - 1, rng.randint(0, 8))))
    clips = [clip for clip in zip([0.0, *edges], [*edges, time], strict=True) if rng.random() < 0.75] or [(0.0, time)]
    if rng.random() < 0.3:
        rng.shuffle(clips)
    if rng.random() < 0.3:
        clips.append(rng.choice(clips))

    cues = export(segments, clips, pauses)
    expected = [word for clip in clips for start, end, word in words if clip[0] <= start and end <= clip[1]]
    assert said(cues) == expected
    offset, places = 0.0, []
    for clip in clips:
        places += [(word, offset + start - clip[0], offset + end - clip[0]) for start, end, word in words if clip[0] <= start and end <= clip[1]]
        offset += clip[1] - clip[0]
    shown = [(word, start, end) for start, end, text in cues for word in text.split()]
    for (word, start, end), (_, heard_from, heard_to) in zip(shown, places, strict=True):
        assert start <= heard_from + 0.002 and heard_to <= end + 0.002, f"{word} is heard while its caption is shown"
