"""The page leaves the cover title empty once speech was cut out, so an earlier title is not sent with a new cover.

The answer about the cuts says whether speech was cut out. It has to agree with ``covers``, which chooses the title for an
empty field. The field itself is tested under Node.js.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path
from typing import Any

import pytest

from video_automation import covers
from video_automation.api import create_server

ROOT = Path(__file__).resolve().parents[2]
SAVED = "A title from before the cut"
TEXT = [{"start": 0.0, "end": 4.0, "text": "Welcome"}, {"start": 8.0, "end": 12.0, "text": "My PIN is 4711"}]


@pytest.fixture
def answer(settings, make_job):
    """Saves a cut plan for a new job and returns the folder and what the page is told about the cuts."""
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def ask(plan: dict[str, Any] | None, transcript: list[dict[str, Any]] | None = TEXT) -> tuple[Path, dict[str, Any]]:
        folder = make_job(status="needs_review").job_dir
        files = {"cuts.json": plan, "transcript.json": transcript and {"segments": transcript}, "metadata.json": {"cover_titles": [SAVED]}}
        for name, value in files.items():
            if value is not None:
                (folder / name).write_text(json.dumps(value), encoding="utf-8")
        client = AuthenticatedConnection(server, timeout=10)
        try:
            client.request("GET", f"/jobs/{folder.name}/cuts")
            response = client.getresponse()
            assert response.status == 200
            return folder, json.loads(response.read())
        finally:
            client.close()

    try:
        yield ask
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def plan(*clips: tuple[float, float], off: tuple[float, float] | None = None, pauses: tuple = ((4.0, 8.0),), **extra: Any) -> dict[str, Any]:
    entries = [{"start": start, "end": end, "keep": True} for start, end in clips] + ([{"start": off[0], "end": off[1], "keep": False}] if off else [])
    return {"duration_seconds": 12.0, "clips": entries, "invalid_segments": [{"start": a, "end": b, "reason": "silence"} for a, b in pauses], **extra}


@pytest.mark.parametrize(("cuts", "removed"), [
    (plan((0, 4)), True),
    (plan((0, 4), off=(8, 12)), True),
    (plan((0, 4), (8, 12), pauses=()), True),
    (plan((0, 4), duration_seconds=None), True),
    (plan((0, 4), (8, 12)), False),
    (plan((0, 12)), False),
    (plan((0, 12), duration_seconds=None), False),
    (plan(off=(0, 12)), False),
    (plan(), False),
    ({"clips": "damaged", "invalid_segments": 5}, False),
    (None, False),
], ids=["a line", "a clip switched off", "maybe speech", "length only in the transcript", "a pause", "nothing", "nothing, no length", "all off", "no clips", "damaged", "no plan"])
def test_the_page_is_told_whether_speech_was_cut_out(answer, cuts, removed):
    folder, told = answer(cuts)
    assert (told["speech_removed"], told["cuts"]) == (removed, cuts)
    assert set(told) == {"cuts", "cuts_version", "speech_removed"}
    # An empty title makes the server choose, by the same rule.
    assert (covers._preferred_cover_title(folder, "") != SAVED) is removed
    assert covers._preferred_cover_title(folder, "Typed") == "Typed"


def test_a_plan_with_a_broken_time_is_still_answered(answer):
    _, told = answer(plan((0, 4), pauses=((4.0, float("inf")),)))
    assert told["speech_removed"] is True, "nobody can tell, and an empty title is the safe one"
    assert told["cuts"]["clips"]


def test_the_title_field_under_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_cover_title_field.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
