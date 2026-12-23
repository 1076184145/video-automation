"""A planned clip shows its words as the transcript writes them, with their spaces.

The separate words of a transcript carry no spaces ("truck," "then"). A planned clip showed them
with none at all ("Firstweparkthetruck,then..."), in the clip editor too, until the clips were saved
once from the editor, which writes them as the transcript does. Scores still come from the joined
words, so the plan and the native planner stay as they were.

Captions are left as they are: their lines are what a saved translation is matched to.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from video_automation import cuts

SENTENCE = ["First", "we", "park", "the", "truck,", "then", "we", "check", "the", "tire."]


def timed(words: list[str], start: float, step: float = 0.4) -> list[dict[str, Any]]:
    return [{"start": round(start + index * step, 3), "end": round(start + index * step + 0.3, 3), "word": word} for index, word in enumerate(words)]


def write_job(job_dir: Path, segments: list[dict[str, Any]], silences: list[dict[str, float]]) -> None:
    job_dir.mkdir()
    inputs = {
        "silence.json": {"silences": silences, "min_gap_seconds": 0.35},
        "freeze.json": {"freezes": []},
        "scene.json": {"scenes": []},
        "transcript.json": {"segments": segments},
    }
    for name, payload in inputs.items():
        (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("native", ["false", pytest.param("true", marks=pytest.mark.native)])
def test_a_planned_clip_shows_its_words_as_the_transcript_writes_them(settings, tmp_path, monkeypatch, native):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", native)
    removed = ["Um", "so", "anyway"]
    segments = [
        {"start": 0.0, "end": 4.0, "text": " ".join(SENTENCE), "words": timed(SENTENCE, 0.0)},
        {"start": 5.0, "end": 6.2, "text": " ".join(removed), "words": timed(removed, 5.0)},
        {"start": 8.0, "end": 10.0, "text": "Done for today.", "words": timed(["Done", "for", "today."], 8.0)},
    ]
    job_dir = tmp_path / "job"
    write_job(job_dir, segments, [{"start": 4.4, "end": 7.6}])

    plan = cuts.generate_cuts(job_dir, 12.0, force=True)

    texts = [clip["transcript_text"] for clip in plan["clips"] if clip["keep"]]
    assert texts == ["First we park the truck, then we check the tire.", "Done for today."]
    assert not any(word in text for text in texts for word in removed)


def test_the_text_does_not_change_how_clips_are_scored(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    segments = [{"start": 0.0, "end": 4.0, "text": " ".join(SENTENCE), "words": timed(SENTENCE, 0.0)}]
    plans = {}
    for name in ("written", "joined"):
        if name == "joined":
            monkeypatch.setattr(cuts, "_with_written_text", lambda clips, segments: clips)
        write_job(tmp_path / name, segments, [])
        plans[name] = cuts.generate_cuts(tmp_path / name, 6.0, force=True)

    written, joined = plans["written"]["clips"], plans["joined"]["clips"]
    assert [clip["transcript_text"] for clip in joined] == ["Firstweparkthetruck,thenwecheckthetire."]
    assert [{**clip, "transcript_text": ""} for clip in written] == [{**clip, "transcript_text": ""} for clip in joined]


def test_chinese_clip_text_stays_without_spaces(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    words = ["今天", "我们", "检查", "轮胎。"]
    segments = [{"start": 0.0, "end": 2.0, "text": "今天我们检查轮胎。", "words": timed(words, 0.0)}]
    write_job(tmp_path / "job", segments, [])

    plan = cuts.generate_cuts(tmp_path / "job", 3.0, force=True)

    assert [clip["transcript_text"] for clip in plan["clips"]] == ["今天我们检查轮胎。"]


def test_saving_a_planned_clip_unchanged_from_the_editor_keeps_the_same_text(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")
    segments = [{"start": 0.0, "end": 4.0, "text": " ".join(SENTENCE), "words": timed(SENTENCE, 0.0)}]
    write_job(tmp_path / "job", segments, [])
    planned = cuts.generate_cuts(tmp_path / "job", 6.0, force=True)["clips"]

    saved = cuts.update_cuts_from_editor(tmp_path / "job", [dict(clip) for clip in planned])["clips"]

    assert [clip["transcript_text"] for clip in saved] == [clip["transcript_text"] for clip in planned]
    assert not any(clip.get("subtitle_override") for clip in saved)
