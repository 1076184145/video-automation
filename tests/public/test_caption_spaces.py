"""Captions in the video have the spaces the transcript has: "Good morning, everyone.", not "Good morning,everyone.".

Words are stored without the space before them, and saved translations are recognised by the text these words gave so far.
So only the captions of the video get their spaces back: not one caption is timed or divided differently, and what
translations are made from and compared with stays the same, letter by letter.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from video_automation import subtitle_translation, subtitles
from video_automation.project_exports import _transcript_fingerprint
from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles, segments_from_transcript, write_highlight_ass

from test_clipped_captions import read_ass

TALK = "Good morning, everyone. First, we park the truck; then we check it: $5, (or less). It's 9.30 now, isn't it?"


def segment(text: str, *, words: list[str] | None = None, start: float = 0.0, each: float = 0.4) -> dict[str, Any]:
    words = text.split() if words is None else words
    timed = [{"start": round(start + i * each, 3), "end": round(start + i * each + 0.3, 3), "word": word, "probability": 0.9} for i, word in enumerate(words)]
    return {"start": start, "end": timed[-1]["end"], "text": text, "words": timed}


@pytest.fixture
def job(tmp_path):
    def make(*segments: dict[str, Any], clips=((0.0, 60.0),), **transcript: Any) -> Path:
        folder = tmp_path / "talk"
        folder.mkdir(exist_ok=True)
        (folder / "transcript.json").write_text(json.dumps({"segments": segments, **transcript}), encoding="utf-8")
        (folder / "cuts.json").write_text(json.dumps({"clips": [{"start": a, "end": b, "keep": True} for a, b in clips]}), encoding="utf-8")
        return folder

    return make


def shown(path: Path) -> str:
    return " ".join(text.replace(r"\N", " ") for _, _, text in read_ass(path))


# --- what the video shows ------------------------------------------------------------------------------


def test_both_caption_files_have_the_spaces_of_the_transcript(settings, job):
    folder = job(segment(TALK))
    assert shown(generate_ass_subtitles(settings, folder, force=True)) == TALK
    assert shown(generate_clipped_ass_subtitles(settings, folder, force=True)) == TALK


def test_a_cut_line_keeps_them_too(settings, job):
    folder = job(segment("Well, we stop, then turn left, and wait."), clips=((0.0, 1.15), (2.0, 60.0)))
    assert shown(generate_clipped_ass_subtitles(settings, folder, force=True)) == "Well, we stop, left, and wait."


@pytest.mark.parametrize("text, words, expected", [
    ("先把车停好，再检查轮胎。", [*"先把车停好，再检查轮胎。"], "先把车停好，再检查轮胎。"),
    ("我们去 NASA 参观， 好吗？", ["我们", "去", "NASA", "参观，", "好吗？"], "我们去NASA参观，好吗？"),
    ("今日は 車を 止めます。", ["今日は", "車を", "止めます。"], "今日は車を止めます。"),
], ids=["Chinese", "Chinese with a name", "Japanese"])
def test_chinese_and_japanese_captions_stay_as_they_were(settings, job, text, words, expected):
    assert shown(generate_ass_subtitles(settings, job(segment(text, words=words)), force=True)).replace(" ", "") == expected
    assert " " not in read_ass(generate_ass_subtitles(settings, job(segment(text, words=words)), force=True))[0][2]


@pytest.mark.parametrize("text", ["“Yes,” she said. The café is open.", "안녕하세요, 여러분. 시작합니다."], ids=["accents and quotes", "Korean"])
def test_other_words_that_are_written_apart_are_shown_apart(settings, job, text):
    assert shown(generate_ass_subtitles(settings, job(segment(text)), force=True)) == text


def test_no_space_is_made_up(settings, job):
    parts = segment("It costs $9.30, not 9,300.", words=["It", "costs", "$9", ".30,", "not", "9", ",300."])
    assert shown(generate_ass_subtitles(settings, job(parts), force=True)) == "It costs $9.30, not 9,300."
    unknown = {**segment("Good morning, everyone."), "text": "完全不同的内容"}
    assert shown(generate_ass_subtitles(settings, job(unknown), force=True)) == "Good morning,everyone.", "the text says something else"


def test_highlight_captions_have_them_and_keep_their_times(settings, tmp_path):
    line = segment("Well, we stop; then turn left.")
    sentences = [{**line, "words": [{"start": word["start"], "end": word["end"], "text": word["word"]} for word in line["words"]]}]
    spans = [{"start": 0.0, "end": 10.0, "output_start": 0.0}]

    def captions(*transcript) -> str:
        write_highlight_ass(settings, sentences, spans, tmp_path / "h.ass", *transcript)
        return "\n".join(row for row in (tmp_path / "h.ass").read_text(encoding="utf-8").splitlines() if row.startswith("Dialogue:"))

    after, before = captions({"segments": [line]}), captions()
    assert "Well," in after and "} we{" in after and "} then{" in after and "}then{" in before
    assert after.replace(" ", "") == before.replace(" ", "")


# --- what stays as it was ------------------------------------------------------------------------------


def test_translations_are_made_from_and_compared_with_the_same_text_as_before():
    transcript = {"segments": [segment(TALK), segment("Then, slowly, we turn.", start=12.0)]}
    lines = segments_from_transcript(transcript)
    assert [line["text"] for line in lines][:2] == ["Good morning,everyone.", "First,we park the truck;then we"]
    # Written by the version before this change. If one of these differs, every saved translation is taken for outdated.
    assert subtitle_translation._fingerprint(lines) == "51a6f84cdc671d00c6e135a9009892317bfd045e80a860a0b614be6a93340401"
    assert _transcript_fingerprint(transcript) == "6b831af1b6062c97027641087c396c122c8c590b57966be77ab90506aac04434"


def test_a_saved_translation_is_used_without_another_request(settings, job, monkeypatch):
    requests = []

    def answer(settings, *, user, **_: Any) -> dict[str, Any]:
        requests.append(user)
        return {"translations": [{"id": item["id"], "text": f"<{item['id']}>"} for item in json.loads(user)["segments"]]}

    monkeypatch.setattr(subtitle_translation, "call_structured_llm", answer)
    folder = job(segment(TALK))
    first = subtitle_translation.translate_subtitles(settings, folder, target_language="zh")
    generate_ass_subtitles(settings, folder, force=True)
    generate_clipped_ass_subtitles(settings, folder, force=True)
    assert subtitle_translation.translation_problem(folder, "zh") is None
    assert subtitle_translation.translate_subtitles(settings, folder, target_language="zh") == first
    assert len(requests) == 1


def test_a_caption_file_that_is_there_is_not_written_again(settings, job):
    folder = job(segment(TALK))
    for name, write in (("subtitles.ass", generate_ass_subtitles), ("subtitles_clipped.ass", generate_clipped_ass_subtitles)):
        (folder / name).write_text("[Script Info]\nPlayResX: 1920\nPlayResY: 1080\nmade before", encoding="utf-8")
        assert write(settings, folder).read_text(encoding="utf-8").endswith("made before")


@pytest.mark.parametrize("seed", range(40))
def test_no_caption_is_timed_or_divided_differently(settings, job, monkeypatch, seed):
    chance = random.Random(seed)
    lines, at = [], 0.0
    for _ in range(4):
        words = [chance.choice(["we", "stop,", "everyone.", "(or", "less);", "it's", "“Yes,”", "café", "NASA", "停车，", "안녕,", "5%", "9.30", "—", "a"]) for _ in range(chance.randint(2, 30))]
        lines.append(segment(" ".join(words), start=at, each=chance.choice([0.32, 0.45, 0.8])))
        at = lines[-1]["end"] + chance.choice([0.1, 2.0])
    edges = sorted(chance.sample(range(int(at * 100)), 4))
    folder = job(*lines, clips=[(edges[0] / 100, edges[1] / 100), (edges[2] / 100, edges[3] / 100)])

    def captions() -> list[list[tuple[float, float, str]]]:
        return [read_ass(write(settings, folder, force=True)) for write in (generate_ass_subtitles, generate_clipped_ass_subtitles)]

    after = captions()
    monkeypatch.setattr(subtitles, "_words_with_spaces", lambda _segment: [])
    before = captions()
    for new, old in zip(after, before, strict=True):
        assert [(start, end) for start, end, _ in new] == [(start, end) for start, end, _ in old]
        letters = [[text.replace(r"\N", "").replace(" ", "") for _, _, text in events] for events in (new, old)]
        assert letters[0] == letters[1]
