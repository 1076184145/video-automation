"""What clips.json in a project export says about the clips: nothing that was cut out of the recording.

The plan keeps the whole text of every segment a clip touches, with the times of all its words, because the editor needs
it. The export used to hand all of that over. The removed words here are made up: PIN 4711 ZEBRA, or 密码四七.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from video_automation import cuts as cuts_module
from video_automation.kept_text import KeptText
from video_automation.project_exports import generate_project_exports

from mp4_files import mp4

SECRET = ("PIN", "4711", "ZEBRA")
SAID = "We open the hood PIN 4711 ZEBRA and check the oil.".split()
KEPT = [(0.0, 1.55), (2.75, 12.0)]  # the secret is spoken from 1.6 to 2.7 s
TEXT = "We open the hood and check the oil."


def timed(words: list[str], start: float = 0.0, step: float = 0.4) -> list[dict[str, Any]]:
    return [{"start": round(start + i * step, 3), "end": round(start + i * step + 0.3, 3), "word": word} for i, word in enumerate(words)]


def segment(words: list[str], start: float = 0.0, *, has_words: bool = True, separator: str = " ") -> dict[str, Any]:
    spoken = timed(words, start)
    result = {"start": spoken[0]["start"], "end": spoken[-1]["end"], "text": separator.join(words)}
    return {**result, "words": spoken} if has_words else result


AFTER = segment("That is all.".split(), 6.0)


class Exports:
    """Plans and edits a job like the app does, exports it and reads the package back."""

    def __init__(self, settings, folder: Path):
        self.settings, self.folder, self.job = settings, folder, folder

    def plan(self, segments, clips, *, silences=(), highlights=None, name="job") -> dict[str, Any]:
        self.job = self.folder / name
        self.job.mkdir(parents=True)
        files = {
            "transcript.json": {"language": "en", "segments": segments},
            "silence.json": {"silences": [{"start": a, "end": b} for a, b in silences], "min_gap_seconds": 0.35},
            "manifest.json": {"duration_seconds": 12.0, "source_name": "talk.mp4"},
        }
        if highlights:
            files["highlights.json"] = {"highlights": highlights}
        for file, value in files.items():
            (self.job / file).write_text(json.dumps(value), encoding="utf-8")
        plan = cuts_module.generate_cuts(self.job, 12.0, force=True)
        if clips is not None:
            clips = [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1], "keep": True} for clip in clips]
            plan = cuts_module.update_cuts_from_editor(self.job, clips)
        (self.job / "final.mp4").write_bytes(mp4(text="video"))
        return plan

    @property
    def file(self) -> Path:
        return self.job / "project_exports" / "jianying_package" / "clips.json"

    def export(self, **options) -> list[dict[str, Any]]:
        result = generate_project_exports(self.settings, self.job, **options)
        assert result["errors"] == []
        return json.loads(self.file.read_text(encoding="utf-8"))["clips"]


@pytest.fixture
def exports(settings, tmp_path) -> Exports:
    return Exports(settings, tmp_path / "jobs")


def as_before(plan: dict[str, Any]) -> str:
    """The file as earlier versions wrote it: the kept clips of the plan with all their fields."""
    clips = [
        {**clip, "start": float(clip["start"]), "end": float(clip["end"]), "duration": round(clip["end"] - clip["start"], 3)}
        for clip in plan["clips"] if clip["keep"]
    ]
    return json.dumps({"clips": clips, "source": "cuts.json"}, ensure_ascii=False, indent=2)


def has_secret(text: str) -> list[str]:
    return [word for word in SECRET if word in text]


# --- what was cut out ------------------------------------------------------------------------------


@pytest.mark.parametrize("clips", [
    KEPT,
    [(0.0, 1.65), (2.65, 12.0)],  # each cut 0.05 s inside the secret
    [KEPT[0], {"start": 1.55, "end": 2.75, "keep": False}, KEPT[1]],
    [KEPT[1], KEPT[0]],
], ids=["cut out", "cut a little late", "clip switched off", "clips in another order"])
def test_removed_words_are_not_in_the_file(exports, clips):
    exports.plan([segment(SAID), AFTER], clips)
    kept = exports.export()

    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    first = next(clip for clip in kept if clip["start"] == 0.0)
    second = next(clip for clip in kept if clip is not first)
    assert (first["transcript_text"], second["transcript_text"]) == ("We open the hood", "and check the oil. That is all.")
    assert [part["text"] for part in first["transcript_segments"]] == [TEXT]
    assert [part["text"] for part in second["transcript_segments"]] == [TEXT, "That is all."]
    assert [word["word"] for word in first["transcript_segments"][0]["words"]] == TEXT.split()


def test_the_job_keeps_everything_it_had(exports):
    exports.plan([segment(SAID), AFTER], KEPT)
    files = [exports.job / name for name in ("transcript.json", "cuts.json", "silence.json", "manifest.json")]
    before = [file.read_bytes() for file in files]
    exports.export()
    assert [file.read_bytes() for file in files] == before
    assert all(has_secret(file.read_text(encoding="utf-8")) == list(SECRET) for file in files[:2])


def test_the_file_keeps_its_fields_types_times_and_scores(exports):
    plan = exports.plan([segment(SAID), AFTER], KEPT, highlights=[{"start": 0.0, "end": 4.3, "score": 90, "reason": "Strong"}])
    before = json.loads(as_before(plan))
    after = json.loads((exports.export(), exports.file.read_text(encoding="utf-8"))[1])
    said = {"transcript_text", "transcript_segments", "semantic_reasons", "semantic_recommended_use"}

    assert list(after) == list(before) and len(after["clips"]) == len(before["clips"]) == 2
    for old, new in zip(before["clips"], after["clips"], strict=True):
        assert [(key, type(value)) for key, value in new.items()] == [(key, type(value)) for key, value in old.items()]
        assert {key: value for key, value in new.items() if key not in said} == {key: value for key, value in old.items() if key not in said}
        for part in new["transcript_segments"]:
            assert set(part) == {"start", "end", "text", "words"}
            assert part["words"] == [word for word in segment(SAID)["words"] + AFTER["words"] if word in part["words"]]


def test_chinese_words_are_removed_without_leaving_a_space(exports):
    words = [*"先把车停好", *"密码四七", *"再检查轮胎。"]
    exports.plan([segment(words, separator="")], [(0.0, 1.95), (3.55, 12.0)])
    kept = exports.export()
    assert not any(char in exports.file.read_text(encoding="utf-8") for char in "密码四七")
    assert [clip["transcript_text"] for clip in kept] == ["先把车停好", "再检查轮胎。"]
    assert kept[0]["transcript_segments"][0]["text"] == "先把车停好再检查轮胎。"


def test_exactly_the_words_with_most_of_their_time_kept_are_left_after_random_cuts():
    chance = random.Random(20261221)
    for _ in range(200):
        words = [{"start": i * 0.4, "end": i * 0.4 + 0.4, "word": f"word{i:02d}"} for i in range(24)]
        lines = [{"start": words[i]["start"], "end": words[i + 7]["end"], "text": " ".join(w["word"] for w in words[i:i + 8]), "words": words[i:i + 8]} for i in (0, 8, 16)]
        edges = sorted(chance.sample(range(961), 8))
        clips = [{"start": a / 100, "end": b / 100, "transcript_text": "all", "transcript_segments": lines} for a, b in zip(edges[::2], edges[1::2], strict=True)]
        kept = KeptText({"clips": clips, "duration_seconds": 9.6, "transcript_segments": lines}).exported_clips()
        left = {
            word["word"] for word in words
            if sum(max(0, min(round(word["end"] * 1000), b * 10) - max(round(word["start"] * 1000), a * 10)) for a, b in zip(edges[::2], edges[1::2], strict=True)) >= 200
        }
        for clip in kept:
            assert set(" ".join(part["text"] for part in clip["transcript_segments"]).split()) == left
            assert {word["word"] for part in clip["transcript_segments"] for word in part["words"]} == left
            assert set(clip["transcript_text"].removesuffix("...").split()[:-1]) <= left


# --- where nobody can say which words were cut out --------------------------------------------------


def test_a_line_without_word_times_is_left_out_when_speech_was_cut_out_of_it(exports):
    exports.plan([segment(SAID, has_words=False), AFTER], KEPT)
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert [clip["transcript_text"] for clip in kept] == ["", "That is all."]
    assert [[part["text"] for part in clip["transcript_segments"]] for clip in kept] == [[], ["That is all."]]


def test_a_line_without_word_times_stays_when_only_a_pause_was_cut_out_of_it(exports):
    plan = exports.plan([segment(TEXT.split(), has_words=False), AFTER], [(0.0, 1.5), (2.5, 12.0)], silences=[(1.5, 2.5)])
    exports.export()
    assert exports.file.read_text(encoding="utf-8") == as_before(plan)


def test_words_that_share_a_time_stay_only_if_none_of_it_was_cut(exports):
    # Changed in the editor: nobody knows when each of these five words is said, only when they are said together.
    shared = [{"start": 1.2, "end": 3.1, "word": word, "approximate": True} for word in ["hood", *SECRET, "and"]]
    words = [*timed(SAID)[:3], *shared, *timed(SAID)[8:]]
    exports.plan([{**segment(SAID), "words": words}, AFTER], KEPT)
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert [clip["transcript_text"] for clip in kept] == ["We open the", "check the oil. That is all."]


def test_words_without_a_duration_are_told_by_their_moment(exports):
    words = [{**word, "end": word["start"]} if word["word"] in (*SECRET, "check") else word for word in timed(SAID)]
    exports.plan([{**segment(SAID), "words": words}, AFTER], [(0.0, 1.55), (2.75, 12.0)])
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert kept[0]["transcript_segments"][0]["text"] == TEXT


def test_text_after_the_last_listed_word_is_not_handed_over(exports):
    # The plan lists 200 words of a segment but up to 4096 characters of its text.
    said = [f"w{number}" for number in range(230)]
    said[215:218] = SECRET
    words = [{"start": round(i * 0.05, 3), "end": round(i * 0.05 + 0.05, 3), "word": word} for i, word in enumerate(said)]
    line = {"start": 0.0, "end": 11.5, "text": " ".join(said), "words": words}
    exports.plan([line], [(0.0, 10.7), (10.95, 12.0)])
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert kept[0]["transcript_segments"][0]["text"] == " ".join(said[:200])


# --- what was written about removed parts ----------------------------------------------------------


def test_the_reason_of_a_highlight_is_left_out_when_speech_was_cut_out_of_it(exports):
    exports.plan([segment(SAID), AFTER], KEPT, highlights=[
        {"start": 0.0, "end": 4.3, "score": 90, "reason": "Says PIN 4711 ZEBRA aloud", "recommended_use": "ZEBRA hook"},
        {"start": 5.9, "end": 7.2, "score": 60, "reason": "A clear end", "recommended_use": "outro"},
    ])
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert [clip["semantic_reasons"] for clip in kept] == [[], ["A clear end"]]
    assert [clip["semantic_recommended_use"] for clip in kept] == [[], ["outro"]]
    assert [clip["semantic_score"] for clip in kept] == [90.0, 90.0]


def test_the_users_own_caption_stays(exports):
    exports.plan([segment(SAID), AFTER], [{"start": 0.0, "end": 1.55, "keep": True, "subtitle_override": True, "subtitle_text": "My words"}, KEPT[1]])
    first, _ = exports.export()
    assert (first["subtitle_text"], first["transcript_text"]) == ("My words", "My words")
    assert not has_secret(exports.file.read_text(encoding="utf-8"))


# --- nothing changes without a reason ---------------------------------------------------------------


@pytest.mark.parametrize("clips, silences", [
    (None, []), (None, [(4.4, 5.9), (7.2, 9.0)]), ([(0.0, 2.0), (2.0, 12.0)], []), ([(0.0, 5.0), (6.0, 12.0)], [(4.4, 5.95)]),
], ids=["whole recording", "automatic cuts", "divided inside a line", "pause cut by hand"])
def test_the_file_is_the_same_as_before_when_no_speech_was_cut(exports, clips, silences):
    plan = exports.plan([segment(SAID), AFTER], clips, silences=silences, highlights=[{"start": 0.0, "end": 7.0, "score": 80, "reason": "Strong"}])
    exports.export()
    assert exports.file.read_text(encoding="utf-8") == as_before(plan)


def test_exporting_again_replaces_a_file_from_an_earlier_version_and_then_leaves_it(exports):
    plan = exports.plan([segment(SAID), AFTER], KEPT)
    exports.export()
    clean = exports.file.read_bytes()
    assert not has_secret(clean.decode("utf-8"))
    exports.file.write_text(as_before(plan), encoding="utf-8")
    assert has_secret(exports.file.read_text(encoding="utf-8"))

    exports.export()  # not forced
    assert exports.file.read_bytes() == clean
    written = exports.file.stat().st_mtime_ns
    exports.export()
    assert exports.file.stat().st_mtime_ns == written


def test_a_plan_without_a_transcript_or_with_broken_entries_is_exported(exports):
    plan = exports.plan([segment(SAID), AFTER], KEPT)
    plan["transcript_segments"] = [None, {"text": "PIN 4711 ZEBRA"}, {"start": "x", "end": 2, "text": "PIN"}, *plan["transcript_segments"]]
    for clip in plan["clips"]:
        clip["transcript_segments"] = [None, {"text": "PIN 4711 ZEBRA"}, *clip["transcript_segments"]]
    (exports.job / "cuts.json").write_text(json.dumps(plan), encoding="utf-8")
    (exports.job / "transcript.json").unlink()
    kept = exports.export()
    assert not has_secret(exports.file.read_text(encoding="utf-8"))
    assert [clip["transcript_text"] for clip in kept] == ["We open the hood", "and check the oil. That is all."]


def test_a_text_no_segment_explains_is_left_out_when_speech_was_cut():
    clip = {"start": 0, "end": 2, "transcript_text": "PIN 4711 ZEBRA", "transcript_segments": []}
    assert KeptText({"clips": [clip], "duration_seconds": 9.0}).exported_clips()[0]["transcript_text"] == ""
    assert KeptText({"clips": [clip], "duration_seconds": 2.0}).exported_clips()[0]["transcript_text"] == clip["transcript_text"]


def test_a_job_without_any_text_is_exported():
    assert KeptText({"clips": [{"start": 0, "end": 2}]}).exported_clips() == [{"start": 0.0, "end": 2.0, "duration": 2.0}]
    assert KeptText({"clips": "broken", "semantic_highlights": {}}).exported_clips() == []
