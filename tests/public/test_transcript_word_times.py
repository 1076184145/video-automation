"""Correcting a word in the transcript keeps the word times of everything else.

The editor sends the start, the end and the text of every segment. These were saved as they came, so one corrected word
removed all word times: captions were then divided evenly over the segment, or showed words that had been cut out, also in
segments nobody had touched. Now the saved transcript provides what the editor does not send, and only the words that
changed lose precision. An edit of a transcript that has changed in the meantime is refused.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from types import SimpleNamespace
from typing import Any

import pytest

from video_automation import api_routes_jobs, io_utils, video_check
from video_automation.api import create_server
from video_automation.api_job_utils import record_transcript_preferences, update_transcript_from_editor
from video_automation.library_api import repository_for
from video_automation.project_exports import generate_project_exports
from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles
from video_automation.transcript_edits import transcript_version, with_word_times

from mp4_files import mp4
from pipeline_support import read_json
from test_clipped_captions import read_ass

ENGLISH = "Please park the old truck, then check every tire today."
CHINESE = ["今天", "天气", "很好", "我们", "去", "公园", "跑步", "吧"]


def segment(words: str | list[str], text: str | None = None, start: float = 1.0, each: float = 0.5, **values: Any) -> dict[str, Any]:
    """One word after the other, each with a short rest after it, as a recogniser saves them."""
    tokens = words.split() if isinstance(words, str) else words
    timed = [
        {"start": round(start + i * each, 3), "end": round(start + i * each + each * 0.8, 3), "word": token, "probability": 0.8}
        for i, token in enumerate(tokens)
    ]
    text = text if text is not None else words if isinstance(words, str) else "".join(words)
    return {"id": 0, "start": timed[0]["start"], "end": timed[-1]["end"], "text": text, "avg_logprob": -0.2, "speaker": "S1", **values, "words": timed}


def sent(*segments: dict[str, Any], **texts: str) -> list[dict[str, Any]]:
    """What the editor sends; ``_0="..."`` is the new text of the first segment."""
    rows = [{key: item[key] for key in ("start", "end", "text")} for item in segments]
    for index, text in texts.items():
        rows[int(index[1:])]["text"] = text
    return rows


def edit(words: str | list[str], new: str, text: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the segment before, the segment after its text was changed to ``new``)"""
    before = segment(words, text)
    [after] = with_word_times(sent(before, _0=new), {"segments": [before]})
    assert (after["start"], after["end"], after["text"]) == (before["start"], before["end"], new)
    if "words" in after:
        assert "".join("".join(w["word"] for w in after["words"]).split()) == "".join(new.split()), "the words are the text"
        assert all(a["start"] <= b["start"] for a, b in zip(after["words"], after["words"][1:], strict=False))
        assert all(before["start"] <= w["start"] < w["end"] <= before["end"] for w in after["words"])
    return before, after


def times(item: dict[str, Any]) -> list[tuple[str, float, float]]:
    return [(word["word"], word["start"], word["end"]) for word in item.get("words", [])]


# ----- which words keep their times -----


@pytest.mark.parametrize(("words", "new", "changed"), [
    (ENGLISH, "Please park the old truck, then check every tyre today.", {8: "tyre"}),
    (ENGLISH, "Please lark the old truck, then check every tyre today.", {1: "lark", 8: "tyre"}),
    (CHINESE, "今天天气很好我们去公园散步吧", {6: "散步"}),
    (CHINESE, "今天天汽很好我们去公园散步吧", {1: "天汽", 6: "散步"}),
    (["打开", "Auto", "mation", "软件"], "打开Automation软体", {3: "软体"}),
])
def test_only_the_corrected_word_changes_and_takes_the_time_of_the_old_one(words, new, changed):
    before, after = edit(words, new)
    assert len(after["words"]) == len(before["words"])
    for index, (old, word) in enumerate(zip(before["words"], after["words"], strict=True)):
        if index in changed:
            assert word == {**old, "word": changed[index], "probability": 1.0, "edited": True}
        else:
            assert word == old
    assert {key: value for key, value in after.items() if key not in {"text", "words"}} == {
        key: value for key, value in before.items() if key not in {"text", "words"}}


@pytest.mark.parametrize(("words", "new", "written"), [
    ("well we can go now", "Well, we can go now!", ["Well,", "we", "can", "go", "now!"]),
    ("he said go now", "He said: “Go now!”", ["He", "said:", "“Go", "now!”"]),
    ("well known man", "well-known man", ["well-", "known", "man"]),
    ("it's  fine", "it’s fine", ["it’s", "fine"]),
    (CHINESE, "今天，天气很好。我们去“公园”跑步吧！", ["今天，", "天气", "很好。", "我们", "去", "“公园”", "跑步", "吧！"]),
])
def test_punctuation_case_and_spacing_are_the_users_and_change_no_time(words, new, written):
    before, after = edit(words, new)
    assert times(after) == [(text, word["start"], word["end"]) for text, word in zip(written, before["words"], strict=True)]
    assert [word["probability"] for word in after["words"]] == [0.8] * len(written)
    assert not any("edited" in word for word in after["words"])


@pytest.mark.parametrize(("words", "new", "expected"), [
    # An added word belongs to the one before it, at the start or with a hyphen to the one after it. Its time is not known.
    ("one two three", "one two and three", [("one", 0, 0), ("two and", 1, 1), ("three", 2, 2)]),
    ("one two three", "and one two three", [("and one", 0, 0), ("two", 1, 1), ("three", 2, 2)]),
    ("one two three", "one two pre-three", [("one", 0, 0), ("two", 1, 1), ("pre-three", 2, 2)]),
    (["我们", "去", "公园"], "我们一起去公园", [("我们一起", 0, 0), ("去", 1, 1), ("公园", 2, 2)]),
    # A removed word is gone, and nothing else moves.
    ("one two three", "one three", [("one", 0, 0), ("three", 2, 2)]),
    ("one two three", "two three", [("two", 1, 1), ("three", 2, 2)]),
    (["我们", "一起", "去", "公园"], "我们去公园", [("我们", 0, 0), ("去", 2, 2), ("公园", 3, 3)]),
    # A word replaced by several takes them all; several words replaced by as many are taken one by one.
    ("I'm gonna go", "I'm going to go", [("I'm", 0, 0), ("going to", 1, 1), ("go", 2, 2)]),
    ("one too tree four", "one two three four", [("one", 0, 0), ("two", 1, 1), ("three", 2, 2), ("four", 3, 3)]),
    (["看", "视频", "号"], "看是平好", [("看", 0, 0), ("是平", 1, 1), ("好", 2, 2)]),
    # Otherwise nobody can say which new word is which old one: they share the time of those they replaced, and no more.
    ("we love cyber trucks now", "we love Cybertrucks now", [("we", 0, 0), ("love", 1, 1), ("Cybertrucks", 2, 3), ("now", 4, 4)]),
    ("a b c d e", "a x y z e", [("a", 0, 0), ("x", 1, 1), ("y", 2, 2), ("z", 3, 3), ("e", 4, 4)]),
    ("a b c d e", "a x y e", [("a", 0, 0), ("x y", 1, 3), ("e", 4, 4)]),
    # One of several equal words was removed or added: which one cannot be told either.
    ("no no no go", "no no go", [("no no", 0, 2), ("go", 3, 3)]),
    ("go now", "go go now", [("go go", 0, 0), ("now", 1, 1)]),
    (["好", "好", "好", "走"], "好好走", [("好好", 0, 2), ("走", 3, 3)]),
])
def test_added_removed_replaced_and_repeated_words(words, new, expected):
    """``expected``: the text of each word, and the first and the last of the old words whose time it has."""
    before, after = edit(words, new)
    old = before["words"]
    assert times(after) == [(text, old[first]["start"], old[last]["end"]) for text, first, last in expected]
    for word, (_, first, last) in zip(after["words"], expected, strict=True):
        assert bool(word.get("approximate")) == (last > first)


def test_a_segment_written_anew_has_no_word_times_and_its_neighbours_keep_theirs():
    first, second, third = segment(ENGLISH), segment(ENGLISH, start=10.0), segment(CHINESE, start=20.0)
    rows = sent(first, second, third, _1="Something else entirely was said in this place here now.")
    result = with_word_times(rows, {"segments": [first, second, third]})
    assert result[0] == first
    assert result[2] == third
    assert "words" not in result[1]
    assert result[1]["speaker"] == "S1"


@pytest.mark.parametrize("new", ["", "   ", "…"])
def test_an_emptied_segment_keeps_no_words(new):
    before = segment(ENGLISH)
    [after] = with_word_times(sent(before, _0=new.strip()), {"segments": [before]})
    assert "words" not in after


@pytest.mark.parametrize("words", [None, [], "broken", [{"word": "one"}, {"word": "two"}], [{"start": 2, "end": 1, "word": "one two"}]])
def test_without_word_times_nothing_is_invented(words):
    before = {"start": 0.0, "end": 3.0, "text": "one two", "words": words}
    [unchanged] = with_word_times(sent(before), {"segments": [before]})
    assert unchanged == before
    [after] = with_word_times(sent(before, _0="one three"), {"segments": [before]})
    assert after == {"start": 0.0, "end": 3.0, "text": "one three"}


def test_a_word_without_a_time_does_not_cost_the_others_theirs():
    before = segment("one two three four")
    before["words"][1] = {"word": "two", "start": None, "end": None}
    [after] = with_word_times(sent(before, _0="one two three five"), {"segments": [before]})
    assert [word["word"] for word in after["words"]] == ["one", "two", "three", "five"]
    assert [word["start"] for word in after["words"]] == [1.0, None, 2.0, 2.5]


def test_words_that_contradict_the_saved_text_are_not_used():
    # An earlier version could save an edited text next to the words from before the edit.
    before = segment("one two three four", text="completely different things were written here")
    [after] = with_word_times(sent(before, _0="completely different things are written here"), {"segments": [before]})
    assert "words" not in after


def test_a_long_addition_gets_the_free_time_next_to_it_and_not_that_of_another_word():
    before = segment("we came back again")
    before["words"][0]["end"], before["words"][1]["start"] = 1.1, 1.4
    addition = "we went to the store and came back again"
    [after] = with_word_times(sent(before, _0=addition), {"segments": [before]})
    assert times(after)[0] == ("we went to the store and", 1.0, 1.4)
    assert times(after)[1:] == times(before)[1:]


def test_random_corrections_never_move_a_word_the_user_left_alone():
    """Every word is different here, so it is known which ones were left alone: those must keep exactly their times."""
    dice = random.Random(238)
    for _ in range(300):
        chinese = dice.random() < 0.5
        size = dice.randint(1, 24)
        vocabulary = [chr(0x4E00 + 3 * i) + chr(0x4E01 + 3 * i) for i in range(60)] if chinese else [f"word{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(60)]
        words, new_words = vocabulary[:size], iter(vocabulary[size:])
        after, alone = [], set(words)
        for word in words:
            change = dice.random()
            if change < 0.08:
                alone.discard(word)  # removed
            elif change < 0.16:
                alone.discard(word)
                after.append(next(new_words))
            elif change < 0.2:
                after += [word, next(new_words)]
            else:
                after.append(word)
        separator = "" if chinese else " "
        before = segment(words, text=separator.join(words))
        [result] = with_word_times(sent(before, _0=separator.join(after)), {"segments": [before]})
        if "words" not in result:
            assert 2 * len(alone) < max(len(words), len(after)) + 1, "most words were left alone"
            continue
        assert "".join("".join(word["word"] for word in result["words"]).split()) == "".join(after)
        for word in before["words"]:
            if word["word"] in alone:
                [found] = [item for item in result["words"] if word["word"] in item["word"]]
                assert (found["start"], found["end"]) == (word["start"], word["end"]) or found.get("approximate"), (words, after)


# ----- which segment is which -----


def test_segments_are_found_by_their_times_when_rows_are_added_or_removed():
    first, second, third = segment("one two", start=1.0), segment("three four", start=5.0), segment("five six", start=9.0)
    saved = {"segments": [first, second, third]}
    assert with_word_times(sent(second, third), saved) == [second, third]
    added = {"start": 3.0, "end": 4.0, "text": "new line"}
    assert with_word_times([*sent(first), added, *sent(second, third)], saved) == [first, added, second, third]
    result = with_word_times([added, *sent(second, third, _0="three for")], saved)
    assert times(result[1]) == [("three", 5.0, 5.4), ("for", 5.5, 5.9)]
    assert result[2] == third


def test_a_divided_segment_divides_its_words():
    before = segment(ENGLISH)
    rows = [{"start": 1.0, "end": 3.45, "text": "Please park the old truck,"}, {"start": 3.45, "end": 5.9, "text": "then check every tyre today."}]
    first, second = with_word_times(rows, {"segments": [before]})
    assert times(first) == times(before)[:5]
    assert times(second) == [*times(before)[5:8], ("tyre", 5.0, 5.4), ("today.", 5.5, 5.9)]
    assert first["speaker"] == second["speaker"] == "S1"
    assert "avg_logprob" not in first, "a rating of the whole segment is not one of a part"


def test_joined_segments_join_their_words():
    first, second = segment("Please park the truck,", start=1.0), segment("then check every tire.", start=4.0)
    [joined] = with_word_times([{"start": 1.0, "end": second["end"], "text": "Please park the truck, then check every tyre."}], {"segments": [first, second]})
    assert times(joined) == [*times(first), *times(second)[:3], ("tyre.", 5.5, 5.9)]


def test_a_segment_joined_with_one_without_word_times_has_none():
    first, second = segment("one two", start=1.0), {"start": 3.0, "end": 4.0, "text": "three four"}
    [joined] = with_word_times([{"start": 1.0, "end": 4.0, "text": "one two three four"}], {"segments": [first, second]})
    assert "words" not in joined


def test_a_segment_moved_away_from_its_words_does_not_keep_them():
    before = segment("one two three")
    [moved] = with_word_times([{"start": 30.0, "end": 32.0, "text": "one two three"}], {"segments": [before]})
    assert moved == {"start": 30.0, "end": 32.0, "text": "one two three"}


def test_times_sent_with_other_digits_are_the_same_times():
    before = segment("one two three")
    before["start"], before["end"] = 1.0000004, 2.3999996
    [after] = with_word_times(sent({**before, "start": 1.0, "end": 2.4}, _0="one two free"), {"segments": [before]})
    assert [word["word"] for word in after["words"]] == ["one", "two", "free"]


def test_words_a_client_sends_back_unchanged_do_not_undo_its_edit():
    before = segment(ENGLISH)
    new = ENGLISH.replace("tire", "tyre")
    [after] = with_word_times([{**before, "text": new}], {"segments": [before]})
    assert [word["word"] for word in after["words"]] == new.split()


def test_a_restored_revision_brings_its_own_words():
    original = segment(ENGLISH)
    [rewritten] = with_word_times(sent(original, _0="Something else entirely was said in this place here now."), {"segments": [original]})
    assert "words" not in rewritten
    assert with_word_times([original], {"segments": [rewritten]}) == [original]


def test_preferences_compare_segments_with_the_same_times():
    class Repository:
        records: list[dict[str, str]] = []

        def record(self, kind, payload, job_name):
            self.records.append(payload)

    first, second = segment("one two", start=1.0), segment("three four", start=5.0)
    edited = {"segments": [{"start": 0.0, "end": 0.5, "text": "new"}, *sent(first, second, _1="three for")]}
    assert record_transcript_preferences(Repository(), "job", {"segments": [first, second]}, edited) == 1
    assert Repository.records == [{"before": "three four", "after": "three for"}]


# ----- the files made from the transcript -----

ROWS = [
    segment(ENGLISH, start=1.0),  # "then check" (3.5-4.4) is cut out
    segment(CHINESE, start=10.0),  # "我们去" (11.5-12.4) is cut out
    segment("north east south west", start=20.0),  # "east south" (20.5-21.4) is cut out; nobody edits this one
]
PLAN = [(0.8, 3.45), (4.45, 6.0), (9.8, 11.45), (12.45, 14.0), (19.8, 20.45), (21.45, 22.0)]
REMOVED = ["then", "check", "我们", "去", "east", "south"]


@pytest.fixture
def job(make_job):
    job = make_job(status="needs_review")
    write_job(job.job_dir)
    return job


def write_job(job_dir, rows=ROWS, plan=PLAN) -> None:
    (job_dir / "manifest.json").write_text(json.dumps({"duration_seconds": 30.0, "streams": [{"codec_type": "video", "width": 1280, "height": 720}]}), encoding="utf-8")
    (job_dir / "transcript.json").write_text(json.dumps({"text": "\n".join(row["text"] for row in rows), "language": "en", "segments": rows}), encoding="utf-8")
    clips = [{"start": start, "end": end, "duration": round(end - start, 3), "keep": True, "reason": "kept"} for start, end in plan]
    (job_dir / "cuts.json").write_text(json.dumps({"duration_seconds": 30.0, "clips": clips, "invalid_segments": [], "highlight_signals": {"scene_count": 0, "scenes": []}}), encoding="utf-8")
    (job_dir / "final.mp4").write_bytes(mp4(text="video"))


def srt_texts(job_dir) -> list[str]:
    files = [job_dir / "project_exports" / name for name in ("jianying_package/subtitles.srt", "premiere/premiere_subtitles.srt")]
    assert files[0].read_bytes() == files[1].read_bytes()
    return [" ".join(block.splitlines()[2:]) for block in files[0].read_text(encoding="utf-8").strip().split("\n\n")]


def burned_in(settings, job_dir) -> list[tuple[float, float, str]]:
    return [(a, b, text.replace("\\N", " ")) for a, b, text in read_ass(generate_clipped_ass_subtitles(settings, job_dir, force=True))]


def test_captions_and_both_srt_files_say_what_was_kept_with_the_corrections(settings, job):
    before = burned_in(settings, job.job_dir)
    update_transcript_from_editor(job.job_dir, sent(*ROWS, _0=ENGLISH.replace("tire", "tyre"), _1="今天天气很好，我们去公园散步吧"))
    after = burned_in(settings, job.job_dir)
    expected = ["Please park the old truck,", "every tyre today.", "今天天气很好，公园散步吧", "north west"]
    assert [text for _, _, text in after] == expected
    assert [cue[:2] for cue in after] == [cue[:2] for cue in before], "a correction moves no caption"
    assert generate_project_exports(settings, job.job_dir, force=True)["errors"] == []
    assert srt_texts(job.job_dir) == expected
    assert not any(word in "".join(expected) for word in REMOVED)


def test_a_save_without_a_change_changes_nothing(settings, job):
    saved, before = read_json(job.job_dir / "transcript.json"), burned_in(settings, job.job_dir)
    payload = update_transcript_from_editor(job.job_dir, sent(*ROWS))
    assert payload == read_json(job.job_dir / "transcript.json") == saved
    assert burned_in(settings, job.job_dir) == before


def test_saving_again_and_undoing_an_edit_keep_the_times(job):
    edited = sent(*ROWS, _0=ENGLISH.replace("tire", "tyre"))
    first = update_transcript_from_editor(job.job_dir, edited)
    assert update_transcript_from_editor(job.job_dir, edited) == first
    undone = update_transcript_from_editor(job.job_dir, sent(*ROWS))
    assert [times(row) for row in undone["segments"]] == [times(row) for row in ROWS]


def test_every_text_in_the_transcript_files_is_the_edited_one(job):
    update_transcript_from_editor(job.job_dir, sent(*ROWS, _0=ENGLISH.replace("tire", "tyre")))
    payload = read_json(job.job_dir / "transcript.json")
    assert payload["edited_in_web"] is True
    assert "tire" not in json.dumps(payload) and "tyre" in payload["text"]
    for name in ("transcript.txt", "transcript.srt"):
        text = (job.job_dir / name).read_text(encoding="utf-8")
        assert "tyre" in text and "tire" not in text


def test_captions_write_an_edited_transcript_with_its_own_spaces(settings, job):
    update_transcript_from_editor(job.job_dir, sent(*ROWS, _0="Please park the old truck;then - check every tire,today."))
    uncut = [text.replace("\\N", " ") for _, _, text in read_ass(generate_ass_subtitles(settings, job.job_dir, force=True))]
    assert "truck;then - check" in " ".join(uncut) and "tire,today." in " ".join(uncut)


def test_a_short_corrected_word_still_gets_its_caption(settings, job):
    # 0.2 s is below the minimum for a caption; it is shown because the word is known to be speech.
    go = {"start": 2.0, "end": 2.2, "text": "Bo.", "words": [{"start": 2.0, "end": 2.2, "word": "Bo.", "probability": 0.3}]}
    write_job(job.job_dir, [go], [(1.0, 4.0)])
    update_transcript_from_editor(job.job_dir, sent(go, _0="Go."))
    [(start, end, text)] = burned_in(settings, job.job_dir)
    assert text == "Go." and end - start >= 0.3


def test_the_caption_of_a_rewritten_phrase_lasts_as_long_as_the_phrase(settings, job):
    row = segment("we are one two three four five six done", each=0.6)
    write_job(job.job_dir, [row], [(0.5, 8.0)])
    update_transcript_from_editor(job.job_dir, sent(row, _0="we are counting to a half dozen now and done"))
    events = burned_in(settings, job.job_dir)
    assert " ".join(text for _, _, text in events) == "we are counting to a half dozen now and done"
    assert all(b[0] - a[1] < 0.3 for a, b in zip(events, events[1:], strict=False)), "there is always a caption while somebody speaks"


# ----- through the API -----


@pytest.fixture
def api(settings, monkeypatch):
    """(call, queue, restart)"""
    monkeypatch.setattr(api_routes_jobs, "HELD_TRANSCRIPT_POLL_SECONDS", 0.02)
    running: list[tuple[Any, threading.Thread]] = []

    def start() -> None:
        server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        running.append((server, thread))

    def stop() -> None:
        server, thread = running.pop()
        server.shutdown()
        server.server_close()
        thread.join()

    class Api:
        @property
        def queue(self):
            return running[-1][0].RequestHandlerClass.api_context.queue_repository

        def call(self, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
            client = AuthenticatedConnection(running[-1][0], timeout=15)
            try:
                client.request(method, path, None if payload is None else json.dumps(payload), {"Content-Type": "application/json"})
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        def restart(self) -> None:
            """Like an API that was stopped and started again: nothing of its memory is left."""
            stop()
            for name in ("_held_transcripts", "_transcript_save_outcomes", "_transcript_save_generations"):
                getattr(api_routes_jobs, name).clear()
            time.sleep(0.1)
            start()

    start()
    yield Api()
    stop()
    for name in ("_held_transcripts", "_transcript_save_outcomes", "_transcript_save_generations"):
        getattr(api_routes_jobs, name).clear()


class Task:
    """A render that owns the job, so that edits are held."""

    def __init__(self, api, job) -> None:
        self.api, self.job = api, job
        self.item = api.queue.enqueue(job.job_dir.name, {"path": str(job.source_path)})
        assert api.queue.claim_next(worker_pid=os.getpid())["id"] == self.item["id"]

    def end(self) -> dict[str, Any]:
        """Returns what became of the held edit."""
        self.api.queue.complete(self.item["id"])
        deadline = time.monotonic() + 10
        while True:
            state = self.api.call("GET", f"/jobs/{self.job.job_dir.name}")[1].get("transcript_save") or {}
            if state.get("state") in {"applied", "failed"} or time.monotonic() > deadline:
                return state
            time.sleep(0.02)


def saved(job) -> list[dict[str, Any]]:
    return read_json(job.job_dir / "transcript.json")["segments"]


TYRE = sent(*ROWS, _0=ENGLISH.replace("tire", "tyre"))


def test_a_direct_save_keeps_the_word_times_everywhere(api, settings, job):
    name = job.job_dir.name
    status, body = api.call("POST", f"/jobs/{name}/transcript", {"segments": TYRE})
    assert status == 200
    assert set(body) == {"job", "transcript", "revision", "prior_cuts_version", "cuts_version"}, "clients that name no version get what they know"
    assert saved(job) == body["transcript"]["segments"]
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)
    assert saved(job)[1:] == ROWS[1:]
    cuts = read_json(job.job_dir / "cuts.json")
    assert [clip["transcript_text"] for clip in cuts["clips"]] == ["Please park the old truck,", "every tyre today.", "今天天气很好", "公园跑步吧", "north", "west"]
    assert [text for _, _, text in burned_in(settings, job.job_dir)][-1] == "north west"
    [revision] = repository_for(settings).list_revisions(name)
    assert repository_for(settings).get_revision(revision["id"])["payload"]["segments"] == saved(job)


def test_a_held_save_keeps_the_word_times_also_after_a_restart(api, job):
    for restart in (False, True):
        write_job(job.job_dir)
        task = Task(api, job)
        status, body = api.call("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": TYRE})
        assert (status, set(body)) == (202, {"job", "pending"})
        assert saved(job) == ROWS
        if restart:
            api.restart()
        assert task.end()["state"] == "applied"
        assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)
        assert saved(job)[1:] == ROWS[1:]


@pytest.mark.parametrize("failing", ["generate_ass_subtitles", "generate_render_preview", "_record_revision_and_status"])
def test_a_failed_save_leaves_the_transcript_and_its_files_as_they_were(api, job, monkeypatch, failing):
    generate = {path.name: path.read_bytes() for path in job.job_dir.iterdir()}

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("the disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(api_routes_jobs, failing, fail)
        status, body = api.call("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": TYRE})
    assert (status, body) == (400, {"error": "the disk is full"})
    assert {path.name: path.read_bytes() for path in job.job_dir.iterdir()} == generate
    assert api.call("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": TYRE})[0] == 200
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)


def test_an_edit_of_an_earlier_transcript_is_refused(api, job):
    path = f"/jobs/{job.job_dir.name}/transcript"
    status, snapshot = api.call("GET", path)
    assert status == 200
    assert snapshot["transcript"]["segments"] == ROWS
    version = snapshot["transcript_version"]
    assert version == transcript_version({"segments": sent(*ROWS)})

    # Two windows show the same transcript. The first one saves.
    status, first = api.call("POST", path, {"segments": TYRE, "expected_version": version})
    assert status == 200
    assert first["transcript_version"] == api.call("GET", path)[1]["transcript_version"] != version
    files = {item.name: item.read_bytes() for item in job.job_dir.iterdir()}
    other = sent(*ROWS, _2="north east south best")
    status, refused = api.call("POST", path, {"segments": other, "expected_version": version})
    assert (status, refused["error"]["code"]) == (409, "transcript_version_conflict")
    assert refused["transcript_version"] == first["transcript_version"]
    assert {item.name: item.read_bytes() for item in job.job_dir.iterdir()} == files

    # Made in the present transcript, the same edit is saved, and both corrections are there.
    rows = sent(*saved(job), _2="north east south best")
    assert api.call("POST", path, {"segments": rows, "expected_version": first["transcript_version"]})[0] == 200
    assert "tyre" in saved(job)[0]["text"] and saved(job)[2]["text"].endswith("best")


def test_an_edit_of_an_earlier_transcript_is_not_held_either(api, job):
    path = f"/jobs/{job.job_dir.name}/transcript"
    version = api.call("GET", path)[1]["transcript_version"]
    assert api.call("POST", path, {"segments": TYRE})[0] == 200
    task = Task(api, job)
    status, refused = api.call("POST", path, {"segments": sent(*ROWS), "expected_version": version})
    assert (status, refused["error"]["code"]) == (409, "transcript_version_conflict")
    # The present one is held, and the answer names the version it will leave.
    present = refused["transcript_version"]
    status, held = api.call("POST", path, {"segments": sent(*ROWS), "expected_version": present})
    assert (status, held["pending"]) == (202, True)
    assert task.end()["state"] == "applied"
    assert api.call("GET", path)[1]["transcript_version"] == held["held_version"] == version


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_a_held_edit_is_not_applied_to_a_transcript_recognised_again_meanwhile(api, job, named, restart):
    path = f"/jobs/{job.job_dir.name}/transcript"
    version = api.call("GET", path)[1]["transcript_version"]
    task = Task(api, job)
    assert api.call("POST", path, {"segments": TYRE, **({"expected_version": version} if named else {})})[0] == 202
    again = [segment("a new and better transcript", start=1.0), *ROWS[1:]]
    write_job(job.job_dir, again)  # the task ran speech recognition once more
    if restart:
        api.restart()
    state = task.end()
    assert state["state"] == "failed" and "replaced" in state["error"]
    assert saved(job) == again
    # The edit is still in the client. Saved again by one that names no version, it is the user's decision.
    assert api.call("POST", path, {"segments": TYRE})[0] == 200


def test_a_held_edit_survives_a_task_that_writes_the_same_transcript_again(api, job):
    task = Task(api, job)
    assert api.call("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": TYRE})[0] == 202
    write_job(job.job_dir)
    assert task.end()["state"] == "applied"
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)


@pytest.mark.parametrize("restart", [True, False])
def test_an_edit_held_on_top_of_an_unfinished_save_is_applied_once_that_save_is_taken_back(api, job, restart):
    # The API ended in the middle of a save: its text is in the job, its revision was never stored.
    unfinished = api_routes_jobs._TranscriptFilesBackup(job.job_dir, "revision-never-stored")
    write_job(job.job_dir, [segment("text of the unfinished save", start=1.0), *ROWS[1:]])
    path = f"/jobs/{job.job_dir.name}/transcript"
    task = Task(api, job)
    version = api.call("GET", path)[1]["transcript_version"]
    assert api.call("POST", path, {"segments": TYRE, "expected_version": version})[0] == 202
    unfinished.release()
    if restart:
        api.restart()
    assert task.end()["state"] == "applied", "the transcript from before that save is not a newer one"
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)
    assert saved(job)[1:] == ROWS[1:]


def test_a_job_without_a_transcript_has_a_version_too(api, make_job):
    job = make_job(status="needs_review")
    status, body = api.call("GET", f"/jobs/{job.job_dir.name}/transcript")
    assert (status, body) == (200, {"transcript": None, "transcript_version": transcript_version(None)})
    assert api.call("GET", "/jobs/no-such-job/transcript")[0] == 404


# ----- a video that is read at the moment an edit is applied -----


class SharingViolation(PermissionError):
    """What Windows says of a file that is open, on every system."""

    def __init__(self, source, target) -> None:
        super().__init__(13, "The process cannot access the file because it is being used by another process")
        self.text = f"[WinError 32] {self.strerror}: {str(source)!r} -> {str(target)!r}"

    def __str__(self) -> str:
        return self.text


IN_USE = {"error": api_routes_jobs.VIDEO_IN_USE, "code": "video_in_use"}


class InUse:
    """A file that cannot be moved. On Windows that is so while any program reads it; a refused move (``by_hand``) stands in
    for it on other systems. It is free again after ``refusals`` of them, or with ``release``. ``tries`` counts the moves."""

    def __init__(self, monkeypatch, path, *, by_hand: bool = True, refusals: int | None = None) -> None:
        self.tries, self.refused, self.done = 0, threading.Event(), threading.Event()
        self.handle = None if by_hand else path.open("rb")
        plain = os.replace

        def move(source, target, **options):
            if os.fspath(source) != os.fspath(path):
                return plain(source, target, **options)
            self.tries += 1
            try:
                if by_hand and not self.done.is_set():
                    raise SharingViolation(path, target)
                return plain(source, target, **options)
            except PermissionError:
                self.refused.set()
                if self.tries == refusals:
                    self.release()
                raise

        monkeypatch.setattr(os, "replace", move)

    def release(self) -> None:
        self.done.set()
        if self.handle:
            self.handle.close()


def backups(job) -> list[str]:
    return [item.name for item in job.job_dir.parent.iterdir() if item.name.startswith(".")]


def videos(job) -> dict[str, bytes]:
    return {item.name: item.read_bytes() for item in job.job_dir.glob("*.mp4")}


def revisions(settings, job) -> list[dict[str, Any]]:
    repository = repository_for(settings)
    return [repository.get_revision(item["id"])["payload"]["segments"] for item in repository.list_revisions(job.job_dir.name)]


def hold(api, job, rows=TYRE) -> None:
    assert api.call("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": rows})[0] == 202


def test_an_edit_is_applied_although_the_page_looks_at_the_new_video(api, settings, job, monkeypatch):
    """A render ends: the page asks for the job, whose new video is checked for the first time, and the held edit is
    applied. It moves the video away, which Windows refuses while the check has it open."""
    task = Task(api, job)
    hold(api, job)
    (job.job_dir / "final.mp4").write_bytes(mp4(text="the new video"))
    reading, go_on, boxes = threading.Event(), threading.Event(), video_check._boxes

    def slowly(handle, begin, end):
        if not reading.is_set():
            assert handle.name.endswith("final.mp4")
            reading.set()
            assert go_on.wait(10)
        yield from boxes(handle, begin, end)

    def move(source, target, *, plain=os.replace):
        try:
            return plain(source, target)
        finally:
            if os.fspath(source).endswith("final.mp4"):
                go_on.set()

    monkeypatch.setattr(video_check, "_boxes", slowly)
    monkeypatch.setattr(os, "replace", move)
    page = threading.Thread(target=api.call, args=("GET", f"/jobs/{job.job_dir.name}"))
    page.start()
    assert reading.wait(10)
    state = task.end()
    page.join()
    assert state["state"] == "applied", state
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4)
    assert len(revisions(settings, job)) == 1 and videos(job) == {} and backups(job) == []


@pytest.mark.parametrize("restart", [False, True], ids=["", "restarted"])
@pytest.mark.parametrize("canceled", [False, True], ids=["completed", "canceled"])
@pytest.mark.parametrize("by_hand", [False, True], ids=["open", "refused"])
def test_an_edit_is_applied_once_when_the_video_is_free_again(api, settings, job, monkeypatch, by_hand, canceled, restart):
    task = Task(api, job)
    hold(api, job, sent(*ROWS, _2="an edit that a newer one replaces"))
    hold(api, job)
    (job.job_dir / "review.mp4").write_bytes(mp4(text="review"))
    if restart:
        api.restart()
    if canceled:
        api.queue.cancel(task.item["id"])
    video = InUse(monkeypatch, job.job_dir / "final.mp4", by_hand=by_hand, refusals=2)
    assert task.end()["state"] == "applied"
    assert api.queue.get(task.item["id"])["status"] == ("canceled" if canceled else "completed")
    assert revisions(settings, job) == [saved(job)]
    assert times(saved(job)[0])[8] == ("tyre", 5.0, 5.4) and saved(job)[1:] == ROWS[1:]
    assert videos(job) == {} and backups(job) == [], "they show the captions from before the edit"
    assert video.tries == (3 if by_hand or os.name == "nt" else 1)


def test_a_video_that_stays_in_use_costs_neither_the_edit_nor_a_file(api, settings, job, monkeypatch, caplog):
    path = f"/jobs/{job.job_dir.name}/transcript"
    monkeypatch.setattr(io_utils, "time", SimpleNamespace(sleep=lambda _seconds: None))
    (job.job_dir / "review.mp4").write_bytes(mp4(text="review"))
    before = {item.name: item.read_bytes() for item in job.job_dir.iterdir()}
    task = Task(api, job)
    hold(api, job)
    version = api.call("GET", path)[1]["transcript_version"]
    video = InUse(monkeypatch, job.job_dir / "final.mp4")
    assert task.end() == {"state": "failed", **IN_USE}
    assert "[WinError 32]" in caplog.text and job.job_dir.name in caplog.text, "the log has the whole error"
    assert 1 < video.tries < 20
    assert {item.name: item.read_bytes() for item in job.job_dir.iterdir()} == before
    assert revisions(settings, job) == [] and backups(job) == []
    api.restart()
    state = api.call("GET", f"/jobs/{job.job_dir.name}")[1]["transcript_save"]
    assert state == {"state": "failed", **IN_USE}, "it is told, and not tried again by itself"
    status, body = api.call("POST", path, {"segments": TYRE, "expected_version": version})
    assert (status, body["error"]) == (409, {"code": "video_in_use", "message": api_routes_jobs.VIDEO_IN_USE, "retryable": True})
    assert {item.name: item.read_bytes() for item in job.job_dir.iterdir()} == before and backups(job) == []
    video.release()
    # The page still has the edit, and it was made in the transcript that is still there.
    status, body = api.call("POST", path, {"segments": TYRE, "expected_version": version})
    assert status == 200 and body["transcript"]["segments"] == saved(job)
    assert api.call("GET", path)[1]["transcript_version"] == body["transcript_version"] != version
    assert revisions(settings, job) == [saved(job)] and videos(job) == {} and backups(job) == []


@pytest.mark.parametrize("named", [True, False])
def test_other_saves_while_an_edit_waits_for_the_video(api, settings, job, make_job, monkeypatch, named):
    """A newer edit of the same job comes after it. One of another job does not wait."""
    path, other = f"/jobs/{job.job_dir.name}/transcript", make_job(status="needs_review")
    write_job(other.job_dir)
    version = api.call("GET", path)[1]["transcript_version"]
    task, newer = Task(api, job), sent(*ROWS, _2="north east south best")
    hold(api, job)
    video, answers = InUse(monkeypatch, job.job_dir / "final.mp4"), []
    monkeypatch.setattr(io_utils, "time", SimpleNamespace(sleep=lambda _seconds: video.done.wait(5)))
    api.queue.complete(task.item["id"])
    assert video.refused.wait(10)
    page = threading.Thread(target=lambda: answers.append(api.call("POST", path, {"segments": newer, **({"expected_version": version} if named else {})})))
    page.start()
    assert api.call("POST", f"/jobs/{other.job_dir.name}/transcript", {"segments": TYRE})[0] == 200
    assert not video.done.is_set() and saved(job) == ROWS and not answers
    video.release()
    page.join()
    [(status, body)] = answers
    first, *second = reversed(revisions(settings, job))
    assert times(first[0])[8] == ("tyre", 5.0, 5.4)
    if named:
        assert (status, body["error"]["code"], second) == (409, "transcript_version_conflict", [])
        assert saved(job) == first
    else:
        assert status == 200 and second == [saved(job)]
        assert saved(job)[2]["text"].endswith("best")


def test_an_edit_of_a_replaced_transcript_does_not_touch_a_video_in_use(api, job, monkeypatch):
    task = Task(api, job)
    hold(api, job)
    write_job(job.job_dir, [segment("a new and better transcript", start=1.0), *ROWS[1:]])
    video = InUse(monkeypatch, job.job_dir / "final.mp4")
    state = task.end()
    assert state["state"] == "failed" and "replaced" in state["error"]
    assert video.tries == 0 and "final.mp4" in videos(job)


HOME = r"C:\\Users\\Ann Smith\\Videos (private)"  # as Python writes it in an error


@pytest.mark.parametrize(
    ("stored", "told"),
    [
        (rf"[WinError 32] 另一个程序正在使用此文件，进程无法访问。: '{HOME}\\talk\\final.mp4' -> '{HOME}\\.talk.save-1\\final.mp4'", IN_USE),
        (rf"[WinError 32] In use: '{HOME}\\talk\\transcript.json'", {"error": "[WinError 32] In use: 'transcript.json'"}),
        (rf"[WinError 5] Access is denied: '{HOME}\\talk\\final.mp4' -> '{HOME}\\.talk.save-1\\final.mp4'", {"error": "[WinError 5] Access is denied: 'final.mp4'"}),
        (rf"[WinError 5] Access is denied: '{HOME}\\talk\\.a.tmp' -> '{HOME}\\talk\\a.srt'", {"error": "[WinError 5] Access is denied: '.a.tmp' -> 'a.srt'"}),
        ("[Errno 28] No space left on device: '/home/ann/video jobs/talk/transcript.json'", {"error": "[Errno 28] No space left on device: 'transcript.json'"}),
        ("""[Errno 13] Permission denied: "/home/ann/it's mine/final.mp4\"""", {"error": '[Errno 13] Permission denied: "final.mp4"'}),
        (r"Could not read the cuts at C:\Users\Ann Smith\jobs\talk\cuts.json", {"error": "Could not read the cuts at cuts.json"}),
        ("Could not read the cuts at /home/ann/jobs/talk/cuts.json: it is empty", {"error": "Could not read the cuts at cuts.json: it is empty"}),
        ("the disk is full", {"error": "the disk is full"}),
        ("clips 1/2 and 3/4 overlap at 00:10:20, see https://example.org/a/b", {"error": "clips 1/2 and 3/4 overlap at 00:10:20, see https://example.org/a/b"}),
        (api_routes_jobs.HELD_APPLY_INTERRUPTED, {"error": api_routes_jobs.HELD_APPLY_INTERRUPTED}),
    ],
)
def test_a_failed_save_an_earlier_version_stored_is_told_without_its_paths(api, settings, job, stored, told):
    """The error that was stored has the folders of the user in it. It is told without them, and stays as it is."""
    task = Task(api, job)
    hold(api, job)
    [held] = repository_for(settings).held_transcript_saves()
    repository_for(settings).mark_held_transcript_save_failed(job.job_dir.name, held["hold_id"], stored)
    api.restart()
    state = api.call("GET", f"/jobs/{job.job_dir.name}")[1]["transcript_save"]
    assert state == {"state": "failed", **told}
    assert repository_for(settings).held_transcript_saves()[0]["error"] == stored
    api.queue.complete(task.item["id"])


def test_cuts_saved_while_the_video_is_in_use_say_so_too(api, settings, job, monkeypatch):
    path = f"/jobs/{job.job_dir.name}/cuts"
    monkeypatch.setattr(io_utils, "time", SimpleNamespace(sleep=lambda _seconds: None))
    before = {item.name: item.read_bytes() for item in job.job_dir.iterdir()}
    current = api.call("GET", path)[1]
    edit = {"clips": current["cuts"]["clips"][:2], "expected_version": current["cuts_version"]}
    video = InUse(monkeypatch, job.job_dir / "final.mp4")
    status, body = api.call("POST", path, edit)
    assert (status, body["error"]["code"], body["error"]["message"]) == (409, "video_in_use", api_routes_jobs.VIDEO_IN_USE)
    assert {item.name: item.read_bytes() for item in job.job_dir.iterdir()} == before and backups(job) == []
    video.release()
    status, body = api.call("POST", path, edit)
    assert status == 200 and len(body["cuts"]["clips"]) == 2
