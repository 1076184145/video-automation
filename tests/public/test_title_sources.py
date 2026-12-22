"""Titles, tags and covers are made from what is still said in the edited video, and a request never gets longer.

``metadata.json`` and the covers go into the packages. No request leaves these tests: the call to the AI is a stub.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from video_automation import covers, llm_tools

SECRET = ("PIN", "4711", "ZEBRA")


def line(text: str, start: float, *, timed: bool = True) -> dict[str, Any]:
    words = [{"start": round(start + i * 0.4, 3), "end": round(start + i * 0.4 + 0.4, 3), "word": word} for i, word in enumerate(text.split())]
    return {"start": start, "end": words[-1]["end"], "text": text, **({"words": words} if timed else {})}


LINES = [line("We open the hood PIN 4711 ZEBRA and check the oil.", 0.0), line("That is all.", 6.0)]
CUT = [(0.0, 1.6), (2.8, 12.0)]


@pytest.fixture
def job(tmp_path):
    folder = tmp_path / "talk"
    folder.mkdir()

    def make(lines=LINES, clips=CUT, *, highlights=None, duration=12.0):
        entries = [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1], "keep": True, "content_score": 50} for clip in clips]
        for entry in entries:
            touched = [part for part in lines if part["start"] < entry["end"] and part["end"] > entry["start"]]
            entry.update(transcript_text=" ".join(part["text"] for part in touched)[:160], transcript_segments=touched)
        files = {
            "manifest.json": {"source_name": "talk.mp4", "duration_seconds": duration},
            "transcript.json": {"segments": lines},
            "cuts.json": {"clips": entries, "duration_seconds": duration, "transcript_segments": lines[:200]},
            **({"highlights.json": highlights} if highlights else {}),
        }
        for name, value in files.items():
            (folder / name).write_text(json.dumps(value), encoding="utf-8")
        return folder

    return make


@pytest.fixture
def requests(monkeypatch) -> list[str]:
    sent: list[str] = []

    def call(settings, *, system, user, schema, schema_name):
        sent.append(user)
        return {key: ["x"] for key in llm_tools.ALLOWED_METADATA_KEYS}

    monkeypatch.setattr(llm_tools, "_call_structured_llm", call)
    return sent


def sample(prompt: str) -> list[str]:
    return [item["text"] for item in json.loads(prompt)["transcript_sample"]]


@pytest.mark.parametrize("clips", [
    CUT, [CUT[0], {"start": 1.6, "end": 2.8, "keep": False, "content_score": 99}, CUT[1]],
], ids=["cut out", "clip switched off"])
@pytest.mark.parametrize("timed", [True, False], ids=["word times", "no word times"])
def test_removed_words_are_not_sent(settings, job, requests, clips, timed):
    folder = job([{key: value for key, value in part.items() if timed or key != "words"} for part in LINES], clips)
    llm_tools.generate_metadata(settings, folder)
    [prompt] = requests
    assert not [word for word in SECRET if word in prompt]
    assert sample(prompt) == (["We open the hood and check the oil.", "That is all."] if timed else ["That is all."])
    assert [clip["start"] for clip in json.loads(prompt)["top_clips"]] == [0.0, 2.8]


def test_the_request_is_the_same_when_no_speech_was_cut(settings, job, requests):
    folder = job(clips=[(0.0, 5.0), (5.0, 12.0)])
    llm_tools.generate_metadata(settings, folder)
    sent = json.loads(requests[0])
    assert sent["transcript_sample"] == [{key: part[key] for key in ("start", "end", "text")} for part in LINES]
    assert [clip["text"] for clip in sent["top_clips"]] == [LINES[0]["text"], LINES[1]["text"]]


@pytest.mark.parametrize("plan", [None, {"clips": [{"start": 0, "end": 12, "keep": False, "transcript_text": "all off"}]}], ids=["no plan", "nothing kept"])
def test_without_kept_clips_titles_are_made_from_the_recording(settings, job, requests, plan):
    folder = job()
    if plan is None:
        (folder / "cuts.json").unlink()
    else:
        (folder / "cuts.json").write_text(json.dumps(plan), encoding="utf-8")
    llm_tools.generate_metadata(settings, folder)
    assert sample(requests[0]) == [part["text"] for part in LINES]


@pytest.mark.parametrize("start", [0, 60, 100])
def test_a_long_recording_sends_no_more_than_before_but_what_is_left(settings, job, requests, start):
    lines = [line(f"number {number} " + "word " * (3 + number // 20), number * 6.0) for number in range(150)]
    folder = job(lines, [(start * 6.0, 900.0)], duration=900.0)
    llm_tools.generate_metadata(settings, folder)
    texts = sample(requests[0])
    assert texts[0].startswith(f"number {start} ") and 40 <= len(texts) <= 80
    assert sum(map(len, texts)) <= sum(len(part["text"]) for part in lines[:80])


def test_one_request_and_none_for_titles_that_exist(settings, job, requests):
    folder = job()
    llm_tools.generate_metadata(settings, folder)
    llm_tools.generate_metadata(settings, folder)
    assert len(requests) == 1


@pytest.mark.parametrize("cut", [True, False], ids=["speech cut", "nothing cut"])
def test_titles_without_an_ai_leave_out_what_was_written_about_removed_parts(settings, job, monkeypatch, cut):
    def fail(*_args, **_kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(llm_tools, "_call_structured_llm", fail)
    folder = job(clips=CUT if cut else [(0.0, 12.0)], highlights={"summary": "PIN 4711 ZEBRA is told", "highlights": [
        {"start": 0.0, "end": 4.4, "reason": "Says PIN 4711 ZEBRA"}, {"start": 6.0, "end": 7.2, "reason": "A clear end"},
    ]})
    result = llm_tools.generate_metadata(settings, folder)
    text = json.dumps(result)
    assert result["backend"] == "heuristic_fallback"
    if cut:
        assert not [word for word in SECRET if word in text]
        assert result["descriptions"] == ["A clear end"]
    else:
        assert result["descriptions"] == ["Says PIN 4711 ZEBRA", "A clear end"] and result["titles"][0] == "PIN 4711 ZEBRA is told"


HIGHLIGHTS = {"summary": "PIN 4711 ZEBRA is told, and more", "highlights": [
    {"start": 0.0, "end": 4.4, "score": 90, "reason": "Says PIN 4711 ZEBRA"}, {"start": 6.0, "end": 7.2, "score": 60, "reason": "A clear end"},
]}


@pytest.mark.parametrize("highlights", [HIGHLIGHTS, None], ids=["highlights", "clips only"])
@pytest.mark.parametrize("clips", [CUT, [CUT[0], {"start": 1.6, "end": 2.8, "keep": False, "content_score": 99}, CUT[1]]], ids=["cut out", "clip switched off"])
def test_a_cover_is_not_about_removed_parts(job, highlights, clips):
    folder = job(clips=clips, highlights=highlights)
    context = covers._cover_context(folder, "")
    assert not [word for word in SECRET if word in json.dumps(context)]
    assert ("A clear end" if highlights else "and check the oil.") in context["highlights"]
    assert context["title"] == covers._default_title(folder), "drawn on the cover"


def test_a_cover_uses_the_summary_when_no_speech_was_cut(job):
    context = covers._cover_context(job(clips=[(0.0, 5.0), (5.0, 12.0)], highlights=HIGHLIGHTS), "")
    assert (context["title"], context["summary"]) == ("PIN 4711 ZEBRA is told", HIGHLIGHTS["summary"])
    assert context["highlights"].startswith("0.0-4.4s；We open the hood PIN 4711 ZEBRA and check the oil.；亮点：Says PIN 4711 ZEBRA / 6.0-7.2s")
