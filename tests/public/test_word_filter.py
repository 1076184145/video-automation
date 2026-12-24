"""The built-in word filter hides swearing and leaves ordinary Chinese alone.

The filter replaces listed words wherever they occur. The built-in list had 退 in it, which .env.example never had, so a
packaged app without that file turned 我要退款 into 我要[哔]款. Both lists have 操, which is also in 操作. The results
are read back from the files a creator gets: the transcript, the captions and the exported SRT.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from video_automation import config, transcribe
from video_automation.config import DEFAULT_PROFANITY_WORDS, Settings
from video_automation.llm_evaluator import normalize_sentences
from video_automation.profanity import censor_text
from video_automation.project_exports import generate_project_exports
from video_automation.subtitles import (
    _visual_width,
    generate_ass_subtitles,
    generate_clipped_ass_subtitles,
    prepare_subtitle_segments,
    segments_from_transcript,
    write_highlight_ass,
)

from mp4_files import mp4
from test_clipped_captions import read_ass
from test_exported_srt_text import read_srt

ROOT = Path(__file__).resolve().parents[2]
BUILT_IN = tuple(DEFAULT_PROFANITY_WORDS.split(","))

ORDINARY = [
    "我要退款", "先退出游戏", "他退休了", "操作系统", "这波操作太帅了", "我操作失误了", "操场上做体操", "操控手感很好",
    "别操心", "妈妈的手机",
]
HIDDEN = [
    ("操", "[哔]"),
    ("操你大爷", "[哔]你大爷"),
    ("这事情操蛋", "这事情[哔]蛋"),
    ("我操", "[哔]"),
    ("我操这操作", "[哔]这操作"),
    ("我操操作系统坏了", "[哔]操作系统坏了"),
    ("卧槽他妈的", "[哔][哔]"),
    ("真他妈的牛逼", "真[哔][哔]"),
    ("妈的又退出了", "[哔]又退出了"),
]


@pytest.fixture(params=["packaged", "template"])
def installed(request, settings, tmp_path, monkeypatch) -> Settings:
    """The settings of an app without any env file, as the Windows package has it, and of a source checkout."""
    if request.param == "packaged":
        assert not (config.PROJECT_ROOT / ".env").exists() and not (config.PROJECT_ROOT / ".env.example").exists()
        return settings
    project = tmp_path / "checkout"
    project.mkdir()
    shutil.copy(ROOT / ".env.example", project)
    monkeypatch.setattr(config, "PROJECT_ROOT", project)
    with patch.dict(os.environ, {}, clear=True):
        return Settings.load()


def transcribed(settings: Settings, folder: Path, texts: list[str], monkeypatch) -> dict[str, Any]:
    """Run the transcription stage on a stand-in for the Whisper program that hears the given lines, 2 s each."""
    segments = [{"start": 2.0 * i, "end": 2.0 * i + 2, "text": text} for i, text in enumerate(texts)]

    def whisper(command, **_kwargs):
        work = Path(command[command.index("--output_dir") + 1])
        (work / "audio.json").write_text(json.dumps({"text": "\n".join(texts), "segments": segments}), encoding="utf-8")
        for name in ("audio.txt", "audio.srt"):
            (work / name).write_text("\n".join(texts), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    folder.mkdir(parents=True)
    audio = folder / "audio.wav"
    audio.write_bytes(b"")
    monkeypatch.setattr(transcribe.subprocess, "run", whisper)
    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)
    transcribe.transcribe_audio(replace(settings, whisper_backend="cli"), audio, folder)
    return json.loads((folder / "transcript.json").read_text(encoding="utf-8"))


def words_of(settings: Settings, folder: Path, texts: list[str], monkeypatch) -> list[list[str]]:
    """The lines as the transcript, its text file, the captions and the exported SRT have them."""
    transcript = transcribed(settings, folder, texts, monkeypatch)
    length = 2.0 * len(texts)
    (folder / "manifest.json").write_text(json.dumps({"duration_seconds": length}), encoding="utf-8")
    (folder / "cuts.json").write_text(json.dumps({
        "duration_seconds": length, "invalid_segments": [], "clips": [{"start": 0.0, "end": length, "keep": True}],
    }), encoding="utf-8")
    (folder / "final.mp4").write_bytes(mp4())
    quiet = replace(settings, subtitle_music_vocal_filter_enabled=False)  # these lines are short on purpose
    captions = [text for _, _, text in read_ass(generate_ass_subtitles(quiet, folder, force=True))]
    generate_project_exports(quiet, folder)
    exported = [text for _, _, text in read_srt(next(folder.glob("project_exports/**/*.srt")), length)]
    return [
        [segment["text"] for segment in transcript["segments"]],
        (folder / "transcript.txt").read_text(encoding="utf-8").split("\n"),
        captions,
        exported,
    ]


def test_ordinary_text_reaches_the_transcript_the_captions_and_the_srt(installed, tmp_path, monkeypatch):
    assert words_of(installed, tmp_path / "job", ORDINARY, monkeypatch) == [ORDINARY] * 4


def test_swearing_is_still_hidden_everywhere(installed, tmp_path, monkeypatch):
    spoken, shown = [text for text, _ in HIDDEN], [text for _, text in HIDDEN]
    assert words_of(installed, tmp_path / "job", spoken, monkeypatch) == [shown] * 4


def test_both_installations_use_one_list(installed):
    assert installed.profanity_words == BUILT_IN
    assert "\u9000" not in BUILT_IN and "\u64cd" in BUILT_IN


@pytest.mark.parametrize(("words", "text", "expected"), [
    (("退",), "我要退款", "我要*款"),
    (("操",), "这个操作", "这个*作"),
    ((*BUILT_IN, "退款"), "我要退款", "我要*"),
    ((*BUILT_IN, "操作"), "这个操作", "这个*"),
    (("款", "退款"), "退款和存款", "*和存*"),
    ((), "操作", "操作"),
], ids=["a-single-character", "one-of-the-built-in-words", "one-more-word", "an-ordinary-word", "the-longest-first", "no-words"])
def test_a_list_of_the_users_own_is_followed_to_the_letter(settings, words, text, expected, monkeypatch):
    assert censor_text(text, words, replacement="*") == expected
    if words:
        with patch.dict(os.environ, {"PROFANITY_WORDS": ",".join(words), "SUBTITLE_CENSOR_REPLACEMENT": "*"}, clear=True):
            loaded = Settings.load()
        assert loaded.profanity_words == words and loaded.subtitle_censor_replacement == "*"


def test_the_list_a_transcription_process_gets_is_still_the_built_in_one(settings):
    with patch.dict(os.environ, transcribe._transcription_child_env(settings), clear=True):
        words = Settings.load().profanity_words
    assert censor_text("我操这操作", words) == "[哔]这操作"


# --- words that were timed in parts, in the captions of highlight clips ----------------------------------

WHOLE = [{"start": 0.0, "end": 60.0, "output_start": 0.0}]


def karaoke(settings: Settings, folder: Path, parts: list[tuple[str, float, float]], *, text: str = "", spans=WHOLE) -> list[Any]:
    """The captions of a clip: for each the time it is shown and its words with the time each is lit up, in seconds."""
    words = [{"word": word, "start": start, "end": end} for word, start, end in parts]
    transcript = {"segments": [{"start": 0.0, "end": parts[-1][2], "text": text or "".join(word for word, _, _ in parts), "words": words}]}
    sentences = normalize_sentences(transcript["segments"])
    assert all(sentence["words"] for sentence in sentences), "these are shown word by word"
    write_highlight_ass(settings, sentences, spans, folder / "h.ass", transcript)
    captions = []
    for line in (folder / "h.ass").read_text(encoding="utf-8").splitlines():
        if line.startswith("Dialogue:"):
            start, end = (sum(float(value) * unit for value, unit in zip(time.split(":"), (3600, 60, 1), strict=True)) for time in line.split(",")[1:3])
            lit, now = [], start
            for kind, length, word in re.findall(r"\{\\(kf?)(\d+)\}([^{]*)", line):
                if kind == "kf":
                    lit.append((word, round(now, 2), round(now + int(length) / 100, 2)))
                now += int(length) / 100
            assert round(now, 2) == round(end, 2)
            captions.append(((start, end), lit))
    return captions


def evenly(*parts: str, length: float = 0.2) -> list[tuple[str, float, float]]:
    return [(part, round(i * length, 2), round((i + 1) * length, 2)) for i, part in enumerate(parts)]


@pytest.mark.parametrize(("parts", "shown"), [
    ("我的操作操", [("我", 0, .2), ("的", .2, .4), ("操", .4, .6), ("作", .6, .8), ("[哔]", .8, 1)]),
    ("真牛逼啊", [("真", 0, .2), ("[哔]", .2, .6), ("啊", .6, .8)]),
    (["真牛", "逼啊"], [("真[哔]", 0, .2), ("啊", .2, .4)]),
    ("他妈的好", [("[哔]", 0, .6), ("好", .6, .8)]),
    ("卧槽牛逼", [("[哔]", 0, .4), ("[哔]", .4, .8)]),
    (["妈妈", "的", "手机"], [("妈妈", 0, .2), ("的", .2, .4), ("手机", .4, .6)]),
    ("我操操作", [("[哔]", 0, .4), ("操", .4, .6), ("作", .6, .8)]),
], ids=["ordinary", "two", "with-its-neighbours", "three", "one-after-the-other", "ordinary-2", "beside-an-ordinary-one"])
def test_a_word_that_was_timed_in_parts_is_hidden_as_one(settings, tmp_path, parts, shown):
    """Recognisers often time Chinese character by character. All other words keep their times."""
    (_, lit), = karaoke(settings, tmp_path, evenly(*parts))
    assert lit == [(word, pytest.approx(start), pytest.approx(end)) for word, start, end in shown]


def test_a_list_of_the_users_own_counts_for_words_in_parts_too(settings, tmp_path):
    def words(listed: tuple[str, ...], parts: list[str], text: str = "") -> list[str]:
        used = replace(settings, profanity_words=listed, subtitle_censor_replacement="*")
        return [word.strip() for word, _, _ in karaoke(used, tmp_path, evenly(*parts), text=text)[0][1]]

    assert words(("操",), ["操", "作"]) == ["*", "作"], "followed to the letter"
    assert words(("操作",), ["操", "作"]) == ["*"]
    assert words(("ass",), ["was", "so", "good"], "was so good") == ["was", "so", "good"], "no word is made of two others"
    assert words(("holy cow",), ["holy", "cow", "yes"], "holy cow yes") == ["*", "yes"]
    assert words((), ["牛", "逼"]) == ["牛", "逼"]


def test_without_a_replacement_only_the_word_is_missing(settings, tmp_path):
    quiet = replace(settings, subtitle_censor_replacement="")
    assert karaoke(quiet, tmp_path, evenly(*"真牛逼啊"))[0][1] == [("真", 0, .2), ("啊", .6, .8)]


@pytest.mark.parametrize(("spans", "shown"), [
    ([{"start": 0.0, "end": .4, "output_start": 0.0}, {"start": 1.4, "end": 2.0, "output_start": .4}],
     [[("真", 0, .2), ("[哔]", .2, .6), ("啊", .6, .8)]]),
    ([{"start": 1.4, "end": 2.0, "output_start": 0.0}], [[("[哔]", 0, .2), ("啊", .2, .4)]]),
    ([{"start": 0.0, "end": .4, "output_start": 0.0}], [[("真", 0, .2), ("[哔]", .2, .4)]]),
    ([{"start": 0.0, "end": 2.0, "output_start": 0.0}],
     [[("真", 0, .2), ("[哔]", .2, .4)], [("[哔]", 1.4, 1.6), ("啊", 1.6, 1.8)]]),
], ids=["the-pause-within-is-cut", "its-beginning-is-cut", "its-end-is-cut", "a-long-pause-within"])
def test_no_part_of_a_hidden_word_shows_up_at_a_cut_or_a_pause(settings, tmp_path, spans, shown):
    parts = [("真", 0.0, .2), ("牛", .2, .4), ("逼", 1.4, 1.6), ("啊", 1.6, 1.8)]
    captions = [lit for _, lit in karaoke(settings, tmp_path, parts, spans=spans)]
    assert captions == [[(word, pytest.approx(start), pytest.approx(end)) for word, start, end in caption] for caption in shown]


def test_a_hidden_word_at_the_end_of_a_full_caption(settings, tmp_path):
    captions = karaoke(settings, tmp_path, evenly(*"今天我们来看看这张新的地图牛逼不牛逼"))
    assert "".join(word for _, lit in captions for word, _, _ in lit) == "今天我们来看看这张新的地图[哔]不[哔]"
    assert captions[-1][0][1] == pytest.approx(3.6), "the caption stays until the word is over"


# --- the same words in ordinary captions, which are divided by length and pauses -------------------------

FULL = "今天我们一起来看看这一张新的地图"  # one more character fits into a caption of this length


@pytest.mark.parametrize("edited", [False, True], ids=["recognised", "corrected-by-hand"])
@pytest.mark.parametrize(("parts", "shown"), [
    (evenly(*f"{FULL}牛逼不牛逼"), [f"{FULL}[哔]", "不[哔]"]),
    ([("真", 0.0, .4), ("牛", .4, .8), ("逼", 1.5, 1.9), ("啊", 1.9, 2.3)], ["真[哔]啊"]),
    (evenly(*f"{FULL}的操作"), [f"{FULL}的", "操作"]),
], ids=["at-a-full-line", "around-a-pause", "ordinary"])
def test_no_caption_ends_within_a_listed_word(settings, tmp_path, parts, shown, edited):
    """With word times a long line becomes several captions."""
    text, length = "".join(word for word, _, _ in parts), parts[-1][2]
    words = [{"word": word, "start": start, "end": end} for word, start, end in parts]
    for name, content in {
        "transcript.json": {"segments": [{"start": 0.0, "end": length, "text": text, "words": words}], "edited_in_web": edited},
        "cuts.json": {"duration_seconds": length, "invalid_segments": [], "clips": [{"start": 0.0, "end": length, "keep": True}]},
    }.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    (tmp_path / "final.mp4").write_bytes(mp4())
    quiet = replace(settings, subtitle_music_vocal_filter_enabled=False)
    for make in (generate_ass_subtitles, generate_clipped_ass_subtitles):
        captions = read_ass(make(quiet, tmp_path, force=True))
        assert [caption for _, _, caption in captions] == shown
        assert (captions[0][0], captions[-1][1]) == (0.0, pytest.approx(length))
    generate_project_exports(quiet, tmp_path)
    assert [text for _, _, text in read_srt(next(tmp_path.glob("project_exports/**/*.srt")), length)] == shown


# --- words at the border of two recognised segments --------------------------------------------------


def lines(*texts: str, gap: float = 0.0, timed: bool = True) -> list[dict[str, Any]]:
    """Recognised segments of 1 s each, one after the other."""
    segments = []
    for number, text in enumerate(texts):
        start, parts = number * (1.0 + gap), text.split() if " " in text else list(text)
        times = [round(start + index / len(parts), 3) for index in range(len(parts) + 1)]
        words = [{"word": part, "start": begin, "end": end} for part, begin, end in zip(parts, times, times[1:], strict=False)]
        segments.append({"start": times[0], "end": times[-1], "text": text, **({"words": words} if timed else {})})
    return segments


@pytest.fixture
def shown(settings, tmp_path):
    """Make the captions of the recording, those of the edit and the exported SRT, and return the captions of each."""

    def made(segments: list[dict[str, Any]], clips: list[Any] | None = None, edited: bool = False, **changes: Any) -> list[list[tuple[float, float, str]]]:
        length = segments[-1]["end"]
        clips = [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1]} for clip in clips or [(0.0, length)]]
        for name, content in {
            "transcript.json": {"segments": segments, "edited_in_web": edited},
            "cuts.json": {"duration_seconds": length, "invalid_segments": [], "clips": [{"keep": True, **clip} for clip in clips]},
        }.items():
            (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
        (tmp_path / "final.mp4").write_bytes(mp4())
        used = replace(settings, subtitle_music_vocal_filter_enabled=False, **changes)
        generate_project_exports(used, tmp_path, force=True)
        return [
            read_ass(generate_ass_subtitles(used, tmp_path, force=True)),
            read_ass(generate_clipped_ass_subtitles(used, tmp_path, force=True)),
            read_srt(next(tmp_path.glob("project_exports/**/*.srt")), sum(clip["end"] - clip["start"] for clip in clips)),
        ]

    return made


@pytest.fixture
def highlight(settings, tmp_path):
    """Make the captions of a highlight clip of some parts of the recording."""

    def made(segments: list[dict[str, Any]], *parts: tuple[float, float], **changes: Any) -> list[tuple[float, float, str]]:
        spans, now = [], 0.0
        for start, end in parts or [(0.0, 60.0)]:
            spans.append({"start": start, "end": end, "output_start": now})
            now += end - start
        used = replace(settings, subtitle_music_vocal_filter_enabled=False, **changes)
        write_highlight_ass(used, normalize_sentences(segments), spans, tmp_path / "h.ass", {"segments": segments})
        return sorted((start, end, re.sub(r"\{.*?\}", "", text)) for start, end, text in read_ass(tmp_path / "h.ass"))

    return made


def at_their_times(*texts: str, gap: float = 0.0) -> list[tuple[float, float, str]]:
    """The captions of ``lines``, without those that have no text left."""
    starts = [round(number * (1.0 + gap), 2) for number in range(len(texts))]
    return [(start, round(start + 1.0, 2), text) for start, text in zip(starts, texts, strict=True) if text]


@pytest.mark.parametrize("timed", [True, False], ids=["with-word-times", "without"])
@pytest.mark.parametrize(("spoken", "expected"), [
    (["真牛", "逼啊"], ["真[哔]", "啊"]),
    (["真牛", "逼不牛", "逼啊"], ["真[哔]", "不[哔]", "啊"]),
    (["这只草", "泥", "马呢"], ["这只[哔]", "", "呢"]),
    (["真牛", "逼"], ["真[哔]", ""]),
    (["真牛，", "逼啊"], ["真牛，", "逼啊"]),
    (["今天很好", "我们走吧"], ["今天很好", "我们走吧"]),
    (["我", "操作一下"], ["我", "操作一下"]),
    (["去做体操", "作业写完了"], ["去做体操", "作业写完了"]),
    (["我操", "心态崩了"], ["[哔]", "心态崩了"]),
    (["注意身体", "操这都行"], ["注意身体", "[哔]这都行"]),
], ids=["two", "twice", "three", "nothing-else", "a-comma-within", "unrelated", "操作", "体操", "我操-心", "身体-操"])
def test_a_listed_word_that_goes_over_a_border_is_hidden_once(shown, highlight, spoken, expected, timed):
    """Its replacement is where it begins, and every caption that is left keeps its time. What one segment on its own hides
    stays hidden: 操心 and 体操 are ordinary words, but here they are made of two sentences."""
    segments = lines(*spoken, timed=timed)
    assert shown(segments) == [at_their_times(*expected)] * 3
    assert highlight(segments) == at_their_times(*expected)


@pytest.mark.parametrize(("listed", "spoken", "expected"), [
    (("我操",), ["我", "操作一下"], ["[哔]", "作一下"]),
    (("good boy",), ["you are a good", "boy indeed"], ["you are a [哔]", "indeed"]),
    (("ass",), ["it was", "so good"], ["it was", "so good"]),
    (("哔", "牛逼"), ["哔真牛", "逼啊"], ["[哔]真[哔]", "啊"]),
    ((), ["真牛", "逼啊"], ["真牛", "逼啊"]),
], ids=["to-the-letter", "with-a-space", "no-word-of-two-others", "also-in-the-replacement", "no-words"])
def test_a_list_of_the_users_own_counts_at_a_border_too(shown, highlight, listed, spoken, expected):
    assert shown(lines(*spoken), profanity_words=listed) == [at_their_times(*expected)] * 3
    assert highlight(lines(*spoken), profanity_words=listed) == at_their_times(*expected)


@pytest.mark.parametrize(("gap", "expected"), [(0.5, ["真[哔]", "啊"]), (0.6, ["真牛", "逼啊"])], ids=["short", "long"])
def test_a_pause_that_ends_a_caption_ends_the_word_too(shown, highlight, gap, expected):
    assert shown(lines("真牛", "逼啊", gap=gap)) == [at_their_times(*expected, gap=gap)] * 3
    assert highlight(lines("真牛", "逼啊", gap=gap)) == at_their_times(*expected, gap=gap)


@pytest.mark.parametrize("timed", [True, False], ids=["with-word-times", "without"])
@pytest.mark.parametrize(("speakers", "hidden"), [
    (("A", "B"), False), ((0, 1), False), (("A", "A"), True), ((0, None), True), (("", "B"), True),
], ids=["two", "two-numbers", "one", "the-second-is-not-known", "the-first-is-not-known"])
def test_two_speakers_do_not_say_one_word(shown, highlight, speakers, hidden, timed):
    segments = [{**line, "speaker": speaker} for line, speaker in zip(lines("真牛", "逼啊", timed=timed), speakers, strict=True)]
    expected = at_their_times(*(["真[哔]", "啊"] if hidden else ["真牛", "逼啊"]))
    assert shown(segments) == [expected] * 3
    assert highlight(segments) == expected


SHORT = {"start": 0.8, "end": 1.0, "text": "牛", "words": [{"word": "牛", "start": 0.8, "end": 1.0, "probability": 0.99}]}


@pytest.mark.parametrize(("segments", "clips", "texts"), [
    (lines("我说真牛", "逼啊"), [(0.5, 2.0)], ["真牛", "逼啊"]),
    ([SHORT, lines("啊", "逼啊")[1]], None, ["牛", "逼啊"]),
], ids=["a-part-is-cut-out", "short-and-given-more-time"])
def test_a_caption_that_was_changed_still_has_its_speaker(shown, segments, clips, texts):
    for hidden, speakers in ((False, "AB"), (True, "AA")):
        _, *edited = shown([{**line, "speaker": speaker} for line, speaker in zip(segments, speakers, strict=True)], clips)
        for captions in edited:
            assert ("牛逼" not in "".join(text for _, _, text in captions)) is hidden
            assert hidden or [text for _, _, text in captions] == texts


@pytest.mark.parametrize(("spoken", "clips", "hidden"), [
    (["真牛", "逼啊"], [(0, 1), (1, 2)], True),
    (["真牛", "逼啊"], [{"start": 0, "end": 1, "subtitle_override": True, "subtitle_text": "真牛"}, (1, 2)], True),
    (["真牛", "我说", "逼啊"], [(0, 1), (2, 3)], False),
    (["逼啊", "真牛"], [(1, 2), (0, 1)], False),
], ids=["divided-only", "own-caption", "cut-out-in-between", "in-another-order"])
def test_what_was_not_said_together_is_not_read_together(shown, spoken, clips, hidden):
    _, clipped, exported = shown(lines(*spoken), clips)
    assert clipped == exported == at_their_times(*(["真[哔]", "啊"] if hidden else ["真牛", "逼啊"]))


@pytest.mark.parametrize("timed", ["first", "second"])
def test_a_highlight_of_words_and_sentences_is_read_as_one(highlight, tmp_path, timed):
    """A segment that has not a time for each of its words is shown as a sentence. Other words are lit up when they are said."""
    first, second = lines("真牛", "逼啊")
    del (second if timed == "first" else first)["words"]
    assert highlight([first, second]) == at_their_times("真[哔]", "啊")
    left = "}真{\\kf50}[哔]" if timed == "first" else "}{\\k50}{\\kf50}啊"
    assert f"{left}\n" in (tmp_path / "h.ass").read_text(encoding="utf-8")


@pytest.mark.parametrize(("spoken", "frames", "hidden"), [
    ([(0, 1), (1, 2)], [(0, 30), (30, 900)], True),
    ([(0, 1), (2, 3)], [(0, 30), (60, 900)], False),
    ([(0, 1.2), (2, 3)], [(0, 31), (61, 900)], False),
    ([(3.333, 4.5), (6.8, 7.8)], [(0, 12), (70, 130), (207, 900)], False),
], ids=["divided-only", "cut-out-in-between", "between-two-milliseconds", "times-that-do-not-add-up-exactly"])
def test_a_highlight_reads_together_what_was_said_together(highlight, spoken, frames, hidden):
    """It is cut at frames, 30 to the second."""
    segments = [{**line, "start": start, "end": end, "words": [
        {**word, "start": round(start + index * (end - start) / 2, 3), "end": round(start + (index + 1) * (end - start) / 2, 3)}
        for index, word in enumerate(line["words"])
    ]} for line, (start, end) in zip(lines("真牛", "逼啊"), spoken, strict=True)]
    captions = highlight(segments, *((first / 30, last / 30) for first, last in frames))
    assert [text for _, _, text in captions] == (["真[哔]", "啊"] if hidden else ["真牛", "逼啊"])


def test_a_translation_is_made_from_the_same_text_and_shown_filtered(settings):
    source = segments_from_transcript({"segments": lines("真牛", "逼啊")})
    assert [line["text"] for line in source] == ["真牛", "逼啊"]
    quiet = replace(settings, subtitle_music_vocal_filter_enabled=False)
    assert [caption["text"] for caption in prepare_subtitle_segments(quiet, source)] == ["真[哔]", "啊"]


def test_the_text_a_translation_is_made_from_is_divided_as_before():
    """Saved translations are recognised by that text."""
    words = [{"word": word, "start": start, "end": end} for word, start, end in evenly(*f"{FULL}牛逼")]
    lines = segments_from_transcript({"segments": [{"start": 0.0, "end": 3.6, "text": f"{FULL}牛逼", "words": words}]})
    assert [line["text"] for line in lines] == [f"{FULL}牛", "逼"]


# --- ordinary words where a long line is divided -------------------------------------------------------

LINE = "今天我们就来一起看看这个按钮怎么"  # two more characters do not fit into a caption of this length


@pytest.mark.parametrize("edited", [False, True], ids=["recognised", "corrected-by-hand"])
@pytest.mark.parametrize(("parts", "divided"), [
    (evenly(*f"{LINE}操作才能完成", length=.1), [LINE, "操作才能完成"]),
    (evenly(*f"{LINE}体操才能完成", length=.1), [LINE, "体操才能完成"]),
    (evenly(*f"{LINE}妈妈的手机", length=.1), [LINE, "妈妈的手机"]),
    (evenly(*f"{LINE[1:]}妈妈的手机", length=.1), [LINE[1:], "妈妈的手机"]),
    (evenly(*LINE[:-1], "么操", "作才", *"能完成", length=.1), [LINE[:-1], "么操作才能完成"]),
    (evenly(*"我们现在看看怎么操作才能完成", length=.6), ["我们现在看看怎么", "操作才能完成"]),
    (evenly(*f"{LINE}使用才能完成", length=.1), [f"{LINE}使", "用才能完成"]),
    (evenly(*f"{LINE[1:]}操作才能完成", length=.1), [f"{LINE[1:]}操作", "才能完成"]),
], ids=["操作", "体操", "妈妈的", "妈妈的-one-earlier", "timed-with-its-neighbours", "at-the-longest-time", "no-such-word", "it-fits"])
def test_no_caption_ends_within_an_ordinary_word_that_would_be_hidden_in_part(shown, highlight, parts, divided, edited):
    """The first half of 操作 on its own is a listed word. The word goes to the next caption as a whole."""
    timed = [{"word": word, "start": round(start, 3), "end": round(end, 3)} for word, start, end in parts]
    segments = [{"start": 0.0, "end": timed[-1]["end"], "text": "".join(word for word, _, _ in parts), "words": timed}]
    begins = [0.0]
    for number in range(len(timed)):
        if "".join(word["word"] for word in timed[:number]) == divided[0]:
            begins.append(timed[number]["start"])
    expected = [(begins[0], pytest.approx(begins[1]), divided[0]), (pytest.approx(begins[1]), pytest.approx(timed[-1]["end"]), divided[1])]
    assert shown(segments, edited=edited) == [expected] * 3
    assert "哔" not in "".join(text for _, _, text in highlight(segments))
    captions = segments_from_transcript({"segments": segments}, whole=BUILT_IN)
    assert [word["text"] for caption in captions for word in caption["words"]] == [word["word"] for word in timed]
    assert all(_visual_width(caption["text"]) <= 34 and caption["end"] - caption["start"] <= 5.5 for caption in captions)


@pytest.mark.parametrize(("gap", "expected"), [(0.6, ["这个[哔]", "作很好"]), (0.5, ["这个操作很好"])], ids=["pause", "short-pause"])
def test_a_pause_within_an_ordinary_word_still_ends_the_caption(shown, gap, expected):
    """Then it may be the end of one sentence and the beginning of the next, and what is hidden stays hidden."""
    timed = evenly(*"这个操")
    timed += [(word, start + timed[-1][2] + gap, end + timed[-1][2] + gap) for word, start, end in evenly(*"作很好")]
    segments = [{"start": 0.0, "end": timed[-1][2], "text": "这个操作很好", "words": [{"word": word, "start": start, "end": end} for word, start, end in timed]}]
    assert [[text for _, _, text in captions] for captions in shown(segments)] == [expected] * 3


@pytest.mark.parametrize(("clips", "expected"), [
    ([(0.0, 0.6), (0.6, 1.2)], ["这个操作很好"]),
    ([(0.0, 0.6), (0.8, 1.2)], ["这个[哔]很好"]),
], ids=["divided-only", "the-rest-of-it-is-cut-out"])
def test_an_ordinary_word_at_a_cut(shown, clips, expected):
    [segment] = lines("这个操作很好")
    segment.update(end=1.2, words=[{"word": word, "start": start, "end": end} for word, start, end in evenly(*"这个操作很好")])
    _, clipped, exported = shown([segment], clips)
    assert [text for _, _, text in clipped] == [text for _, _, text in exported] == expected


def test_a_list_of_the_users_own_knows_no_ordinary_words(shown):
    """Nothing is known about their words, so the captions are divided as ever and the list is followed to the letter."""
    timed = [{"word": word, "start": start, "end": end} for word, start, end in evenly(*f"{LINE}操作才能完成", length=.1)]
    segments = [{"start": 0.0, "end": timed[-1]["end"], "text": f"{LINE}操作才能完成", "words": timed}]
    for listed, expected in ((("操",), [f"{LINE}[哔]", "作才能完成"]), ((*BUILT_IN, "操作"), [f"{LINE}[哔]", "才能完成"]), ((), [f"{LINE}操", "作才能完成"])):
        assert [[text for _, _, text in captions] for captions in shown(segments, profanity_words=listed)] == [expected] * 3


def test_random_lines_lose_no_word_and_hide_only_what_is_listed(settings):
    """Every caption shows its part of what the filter leaves of the whole line, with the times the words were said."""
    chance = random.Random(240)
    for _ in range(400):
        pieces = chance.choices(["操作", "体操", "妈妈的", "操心", "我操", "牛逼", "他妈的", "操", "妈", "的", "作", "今天", "我们", "看", "好", "地图"], k=chance.randint(8, 40))
        text, length = "".join(pieces), chance.choice([.1, .2, .4])
        words = [{"word": word, "start": start, "end": end} for word, start, end in evenly(*text, length=length)]
        captions = segments_from_transcript({"segments": [{"start": 0.0, "end": words[-1]["end"], "text": text, "words": words}]}, whole=BUILT_IN)
        assert [(word["text"], word["start"], word["end"]) for caption in captions for word in caption["words"]] == [(word["word"], word["start"], word["end"]) for word in words]
        assert "".join(censor_text(caption["text"], BUILT_IN) for caption in captions) == censor_text(text, BUILT_IN)
        for caption in captions:
            assert (caption["start"], caption["end"]) == (caption["words"][0]["start"], caption["words"][-1]["end"])
