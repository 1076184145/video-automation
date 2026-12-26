"""Lines without text and without length do not stop the automatic highlights.

Whisper empties a line it is not sure of and leaves it in its list, often with the same start and end. The highlights took
any line without length for a broken transcript and refused the whole recording, before looking whether it says anything.
"""

from __future__ import annotations

import copy
import json
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import llm_evaluator
from video_automation.error_advisor import advise_error
from video_automation.llm_evaluator import normalize_sentences
from video_automation.unattended_highlights import UnattendedHighlights


def row(start: Any, end: Any, text: str = "", **values: Any) -> dict[str, Any]:
    return {"start": start, "end": end, "text": text, **values}


def words(*timed: tuple[str, float, float]) -> list[dict[str, Any]]:
    return [{"word": word, "start": start, "end": end} for word, start, end in timed]


UNTIMED = [row(0, 1, "Hi"), row(1, 2, "Bye")]
TIMED = [
    row(0.0, 2.0, "Hello there. Come in.", words=words(("Hello", 0.1, 0.4), (" there.", 0.4, 0.9), (" Come", 1.1, 1.4), (" in.", 1.4, 1.8))),
    row(2.0, 3.0, "Sit down", words=words(("Sit", 2.1, 2.4), (" down", 2.4, 2.9))),
]


@pytest.mark.parametrize("speech", [UNTIMED, TIMED], ids=["without-word-times", "with-word-times"])
@pytest.mark.parametrize("places", [(0,), (1,), (2,), (0, 0, 1, 1, 1, 2, 2)], ids=["first", "between", "last", "many"])
@pytest.mark.parametrize("blank", [
    {"text": ""}, {"text": " \n\t"}, {"text": "\u3000"}, {"text": "", "words": []}, {"text": " ", "words": None},
    {"text": "", "words": words(("  ", 1.0, 1.0))},
], ids=["empty", "spaces", "wide-space", "no-words", "null-words", "blank-word"])
def test_the_other_lines_are_as_if_the_empty_ones_were_not_there(speech, places, blank):
    lines = []
    for index in range(len(speech) + 1):
        at = speech[index]["start"] if index < len(speech) else speech[-1]["end"]
        lines += [{"start": at, "end": at, **copy.deepcopy(blank)} for _ in range(places.count(index))]
        lines += speech[index:index + 1]
    before = copy.deepcopy(lines)
    clean = normalize_sentences(speech)
    assert normalize_sentences(lines) == clean
    assert [sentence["id"] for sentence in clean] == list(range(1, len(clean) + 1))
    assert lines == before, "the transcript itself is not changed"


@pytest.mark.parametrize("broken", [
    row(1, 1, "speech"),
    row(1, 1, words=words(("speech", 1.0, 1.3))),
    row(1, 1, words=[{"text": "speech"}]),
    row(2, 1), row(2, 1, "speech"), row(-1, -1), row(-1, 0), row(-1, 1, "speech"),
    row(True, True), row(0, True), row(float("nan"), float("nan")), row(float("inf"), float("inf")), row(0, float("inf")),
    row("1", "1"), row(None, None),
], ids=str)
def test_a_line_that_cannot_be_right_is_still_refused(broken):
    """Among them one without length whose words say something: that is no empty line."""
    with pytest.raises(ValueError):
        normalize_sentences([UNTIMED[0], broken, UNTIMED[1]])


def test_an_empty_line_with_a_length_is_left_out_as_before():
    """A text the user has replaced by nothing (SUBTITLE_REPLACEMENTS) keeps its words. It stays out here as in the captions."""
    removed = row(1.0, 2.0, "", words=words(("thank", 1.0, 1.4), (" you", 1.4, 1.9)))
    assert [sentence["text"] for sentence in normalize_sentences([UNTIMED[0], removed, row(2, 3, "Bye")])] == ["Hi", "Bye"]


# ----- the whole evaluation -----


SPEECH = [row(i * 10.0, i * 10.0 + 10, f"Topic {i + 1} is told to its end.") for i in range(8)]
EMPTY = [row(at, at) for at in (0.0, 10.0, 10.0, 40.0, 80.0)]


class Provider:
    """Stands in for the language model: chooses sentences 2 to 5."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, _settings: Any, *, user: str, **_kwargs: Any) -> dict[str, Any]:
        self.asked.append(user)
        return {"clips": [{"title": "Two to five", "start_id": 2, "end_id": 5, "hook_score": 80, "reason": "hook, details, end"}]}


@pytest.fixture
def evaluate(settings, tmp_path, monkeypatch):
    provider = Provider()
    monkeypatch.setattr(llm_evaluator, "call_structured_llm", provider)

    def run(name: str, lines: list[dict[str, Any]], **more: Any) -> tuple[dict[str, Any], UnattendedHighlights]:
        folder: Path = tmp_path / name
        if not folder.exists():
            folder.mkdir()
            for file, content in {
                "transcript.json": {"segments": lines}, "manifest.json": {"duration_seconds": 80.0}, "silence.json": {"silences": []},
            }.items():
                (folder / file).write_text(json.dumps(content), encoding="utf-8")
            (folder / "source.mp4").write_bytes(b"synthetic")
            with wave.open(str(folder / "audio.wav"), "wb") as sound:
                sound.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                sound.writeframes(bytes(2 * 8000 * 80))
        highlights = UnattendedHighlights(replace(settings, **more), folder, folder / "source.mp4")
        return highlights.evaluate(), highlights

    run.provider = provider
    return run


@pytest.mark.parametrize("graph", [False, True], ids=["single", "graph"])
def test_a_recording_with_empty_lines_gets_the_same_highlights(evaluate, graph):
    results = {}
    for name, given in {"clean": SPEECH, "with-empty-lines": sorted([*SPEECH, *EMPTY], key=lambda line: (line["start"], line["end"]))}.items():
        evaluate.provider.asked.clear()
        found, highlights = evaluate(name, given, highlight_graph_enabled=graph)
        edits, asked = highlights.plan()["edits"], sorted(evaluate.provider.asked)
        assert asked
        assert evaluate(name, given, highlight_graph_enabled=graph)[0] == found, "the second run"
        assert sorted(evaluate.provider.asked) == asked, "nothing is asked again"
        assert json.loads((highlights.job_dir / "transcript.json").read_text(encoding="utf-8"))["segments"] == given
        results[name] = found["sentences"], found["candidates"], edits, asked
    assert results["with-empty-lines"] == results["clean"]
    [candidate] = results["clean"][1]
    assert (candidate["start_id"], candidate["end_id"], candidate["start"], candidate["end"]) == (2, 5, 10.0, 50.0)


@pytest.mark.parametrize("lines", [[], EMPTY, [row(0, 5), *EMPTY]], ids=["no-lines", "without-length", "with-length"])
@pytest.mark.parametrize("graph", [False, True], ids=["single", "graph"])
def test_a_recording_without_any_text_says_so_and_asks_no_provider(evaluate, lines, graph):
    with pytest.raises(ValueError, match="nonempty transcript") as error:
        evaluate("job", lines, highlight_graph_enabled=graph)
    assert advise_error(error.value)["code"] == "empty_transcript"
    assert evaluate.provider.asked == []
