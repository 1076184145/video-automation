"""The job says which lines of a saved translation were cut through, and nothing else about it changes.

A translation has no word times, so the video shows such a line whole, also with the words that were cut out. Lines that
were kept or cut out as a whole, and lines that only lost a pause, need no look. The page is tested in the .mjs file.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

from video_automation import api_job_utils, subtitle_translation
from video_automation.api import create_server
from video_automation.jobs import create_job
from video_automation.kept_text import KeptText
from video_automation.subtitles import segments_from_transcript

ROOT = Path(__file__).resolve().parents[2]
LINE = {"start": 2.0, "end": 6.0, "text": "我们打开引擎盖"}


def uncertain(clips, pauses=(), line=None, **options) -> list[float]:
    """When the edited video shows the line, if it is one to check."""
    entries = [clip if isinstance(clip, dict) else {"start": clip[0], "end": clip[1]} for clip in clips]
    cuts = {"clips": entries, "duration_seconds": 20.0, "invalid_segments": [{"start": a, "end": b} for a, b in pauses]}
    lines = KeptText(cuts).uncertain_lines([line or LINE], **options)
    assert all((found["start"], found["end"]) == (2.0, 6.0) for found in lines)
    return [found["at"] for found in lines]


@pytest.mark.parametrize("clips, at", [
    ([(0.0, 3.0), (4.0, 20.0)], 2.0),
    ([(0.0, 4.5)], 2.0),
    ([(3.0, 20.0)], 0.0),
    ([(10.0, 15.0), (3.0, 20.0)], 5.0),
    ([(0.0, 3.0), (4.0, 5.0), (5.5, 20.0)], 2.0),
], ids=["middle cut out", "end cut off", "start cut off", "start cut off, moved", "two cuts"])
def test_a_line_that_lost_speech_is_named_with_its_time_in_the_video(clips, at):
    assert uncertain(clips) == [at]


@pytest.mark.parametrize("clips, at", [
    ([(0.0, 4.5), (10.0, 12.0), (4.5, 8.0)], 2.0),
    ([(4.0, 8.0), (0.0, 4.0)], 0.0),
    ([(0.0, 6.5), (10.0, 12.0), (5.0, 8.0)], 2.0),
], ids=["another clip in between", "parts swapped", "its end is said again"])
def test_a_line_that_is_said_in_two_places_is_named_once(clips, at):
    assert uncertain(clips) == [at]


@pytest.mark.parametrize("clips, pauses", [
    ([(0.0, 20.0)], []),
    ([(0.0, 3.0), (3.0, 20.0)], []),
    ([(2.0, 6.0)], []),
    ([(0.0, 2.0), (6.0, 20.0)], []),
    ([(8.0, 20.0)], []),
    ([(0.0, 7.0), (1.0, 8.0)], []),
    ([(0.0, 3.0), (4.0, 20.0)], [(3.0, 4.0)]),
    ([(0.0, 5.0), (7.0, 20.0)], [(5.0, 7.0)]),
    ([(0.0, 3.0), (3.1, 20.0)], []),
    ([], []),
], ids=[
    "nothing cut", "divided, nothing cut", "exactly the line", "exactly without the line", "cut out before", "said twice as a whole",
    "pause cut", "pause at the end cut", "click cut", "no clips",
])
def test_whole_lines_and_lines_that_are_gone_are_not_named(clips, pauses):
    assert uncertain(clips, pauses) == []


def test_what_the_video_does_not_show_is_not_named():
    rest = [(0.0, 2.1), (6.0, 20.0)]
    assert uncertain(rest) == [2.0]
    assert uncertain(rest, min_duration=0.3) == [], "too short for a caption"
    own = {"start": 0.0, "end": 4.0, "subtitle_override": True, "subtitle_text": "Mine"}
    assert uncertain([own, (6.0, 20.0)]) == [], "the user's own caption is shown there"
    assert uncertain([(0.0, 3.0), (4.0, 20.0)], line={**LINE, "text": " "}) == []
    assert uncertain([(0.0, 3.0), (4.0, 20.0)], line={**LINE, "words": [{"start": 2.0, "end": 6.0, "word": "x"}]}) == []


# --- the job -------------------------------------------------------------------------------------------


SPOKEN = [{"start": 0.0, "end": 1.5, "text": "Good morning."}, {"start": 2.0, "end": 6.0, "text": "We open the hood."}, {"start": 7.0, "end": 9.0, "text": "That is all."}]


@pytest.fixture
def talk(settings, tmp_path, monkeypatch):
    """A job with a translation, behind the real HTTP API. Asking an AI for anything fails the test."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("no request to an AI")

    monkeypatch.setattr(subtitle_translation, "call_structured_llm", forbidden)
    source = tmp_path / "talk.mp4"
    source.write_bytes(b"recording")
    job = create_job(settings, source)
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class Talk:
        folder = job.job_dir

        def write(self, name: str, value: Any) -> None:
            (self.folder / name).write_text(json.dumps(value), encoding="utf-8")

        def keep(self, *clips) -> None:
            self.write("cuts.json", {"clips": [{"start": a, "end": b, "keep": True} for a, b in clips], "duration_seconds": 10.0})

        def translate(self, language: str) -> None:
            self.write(f"transcript_translated_{language}.json", {
                "target_language": language, "segments": [{**line, "text": f"<{line['text']}>"} for line in SPOKEN],
                "source_fingerprint": subtitle_translation._fingerprint(segments_from_transcript({"segments": SPOKEN})),
            })

        def get(self, path: str = "") -> dict[str, Any]:
            client = HTTPConnection(*server.server_address, timeout=10)
            try:
                client.request("GET", f"/jobs{path}")
                response = client.getresponse()
                assert response.status == 200
                return json.loads(response.read())
            finally:
                client.close()

        def warnings(self) -> dict[str, Any] | None:
            return self.get(f"/{self.folder.name}").get("translation_warnings")

    talk = Talk()
    talk.write("transcript.json", {"segments": SPOKEN})
    talk.keep((0.0, 3.0), (4.0, 10.0))
    try:
        yield talk
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def test_the_job_names_the_lines_of_each_saved_translation(talk):
    assert talk.warnings() is None, "nothing is translated"
    talk.translate("zh")
    found = {"count": 1, "lines": [{"start": 2.0, "end": 6.0, "at": 2.0}]}
    assert talk.warnings() == {"zh": found}
    talk.translate("en")
    assert talk.warnings() == {"zh": found, "en": found}
    [listed] = talk.get()
    assert listed["translation_warnings"] == {"zh": found, "en": found}


def test_the_warning_follows_the_clips_and_goes_with_the_translation(talk):
    talk.translate("zh")
    assert talk.warnings()
    talk.keep((0.0, 6.5))
    assert talk.warnings() is None
    talk.keep((2.5, 10.0))
    assert talk.warnings()["zh"]["lines"] == [{"start": 2.0, "end": 6.0, "at": 0.0}]
    talk.write("transcript.json", {"segments": [{**line, "text": line["text"] + " Changed."} for line in SPOKEN]})
    assert talk.warnings() is None, "a translation of an earlier transcript is not used"


def test_nothing_is_written_and_the_files_are_read_once(talk, monkeypatch):
    talk.translate("zh")
    before = {path.name: path.read_bytes() for path in talk.folder.iterdir()}
    made = []
    monkeypatch.setattr(api_job_utils, "KeptText", lambda cuts: made.append(1) or KeptText(cuts))
    for _ in range(5):
        assert talk.warnings()
    assert made == [1]
    assert {path.name: path.read_bytes() for path in talk.folder.iterdir()} == before


def test_many_lines_are_counted_and_the_first_are_listed(talk, monkeypatch):
    monkeypatch.setattr(api_job_utils, "LISTED_WARNINGS", 2)
    talk.translate("zh")
    talk.keep((0.5, 3.0), (4.0, 8.0))
    warning = talk.warnings()["zh"]
    assert (warning["count"], [line["start"] for line in warning["lines"]]) == (3, [0.0, 2.0])


def test_broken_files_say_nothing(talk):
    talk.translate("zh")
    (talk.folder / "transcript_translated_zh.json").write_text("{", encoding="utf-8")
    assert talk.warnings() is None
    talk.translate("zh")
    talk.write("cuts.json", {"clips": [{"start": "x", "end": None}, None]})
    assert talk.warnings() is None


def test_a_job_without_a_translation_is_answered_without_the_caption_settings(talk):
    """The notice only informs: what it needs to know is no condition for opening, saving or approving any other job."""
    no_settings: Any = object()
    assert api_job_utils.translation_warnings(talk.folder, api_job_utils.job_files(talk.folder), no_settings) == {}


def test_the_page_under_node():
    """The translation panel shows the warning in both languages (web/js/enhancement-panel.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_translation_warnings.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
