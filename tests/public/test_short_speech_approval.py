"""A short spoken word kept between two pauses must not leave a finished job that nobody can approve.

The rough cut keeps such a word as a clip of its own. The boundary check then reported it as too short, which made the
job wait for review, and the approval was refused for the same finding: only an edit nobody needed got the job out.
Now a short clip that is confirmed speech is only mentioned. One without that evidence still asks, and the person who
looked at it can approve the video they saw. Everything else that blocked an approval still does.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from typing import Any

import pytest

from video_automation import cuts, pipeline_executor
from video_automation.api import create_server
from video_automation.clip_evaluator import ExcludedWindow, evaluate_clip_windows, transcript_word_windows
from video_automation.clip_refinement import refine_clip_boundaries
from video_automation.clip_state import ClipWindow

from mp4_files import mp4, mp4_of
from pipeline_support import read_json, write_clip_timeline_map

DURATION = 30.0
# "Yes." is heard at 8.787-9.257 s, between two long pauses, and timed at 9.26-9.80 s.
PAUSES = [(6.449, 8.787), (9.257, 11.497)]
SENTENCES = [(1.0, 6.4, " Take the last left", 0.95), (11.5, 20.0, " Pick up six black jackets", 0.95)]
YES = (9.26, 9.8, " Yes.", 0.9)
SHORT = (8.612, 9.432)
SHORT_CLIP = {"clip_index": 1, "start": 8.612, "end": 9.432}


def transcript(words: list[tuple[Any, ...]]) -> dict[str, Any]:
    """Words as (start, end, text) or (start, end, text, probability)."""
    words = sorted(words)
    timed = [
        {"start": word[0], "end": word[1], "word": word[2], **({"probability": word[3]} if len(word) > 3 else {})}
        for word in words
    ]
    return {"segments": [{"start": words[0][0], "end": words[-1][1], "text": "".join(word[2] for word in words), "words": timed}]}


def plan_job(job_dir, *spoken) -> None:
    """The files of a job after the rough cut: pauses, words and the real plan made from them."""
    pauses = [{"start": start, "end": end, "duration": round(end - start, 3)} for start, end in PAUSES]
    for name, payload in {
        "silence.json": {"silences": pauses, "min_gap_seconds": 0.35},
        "manifest.json": {"duration_seconds": DURATION},
        "transcript.json": transcript([*SENTENCES, *spoken]),
    }.items():
        (job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    cuts.generate_cuts(job_dir, DURATION, force=True)


def render(job_dir) -> None:
    """A final video with the record the renderer writes about the clips it was made from."""
    clips = [clip for clip in read_json(job_dir / "cuts.json")["clips"] if clip["keep"]]
    (job_dir / "final.mp4").write_bytes(mp4_of(clips, "video of " + json.dumps(clips)))
    write_clip_timeline_map(job_dir / "final.mp4", clips)


def change_plan(job_dir, change) -> None:
    payload = read_json(job_dir / "cuts.json")
    change(payload["clips"])
    (job_dir / "cuts.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture(autouse=True)
def python_planner(monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", "false")


# ----- what counts as confirmed speech -----

def findings(window, words, pauses) -> list[tuple[str, bool]]:
    report = evaluate_clip_windows(
        (ClipWindow(index=0, start=window[0], end=window[1]),),
        transcript_word_windows(transcript(words)) if words else (),
        excluded_windows=tuple(ExcludedWindow(start, end, "silence") for start, end in pauses),
        duration_seconds=DURATION,
        min_clip_seconds=2.0,
        boundary_tolerance_seconds=0.02,
        max_boundary_shift_seconds=0.75,
    )
    assert report.passed == (not any(issue.blocking or issue.repairable for issue in report.issues))
    return [(issue.code, issue.blocking) for issue in report.issues]


@pytest.mark.parametrize(
    ("window", "words", "pauses"),
    [
        pytest.param(SHORT, [(8.8, 9.2, " Yes.", 0.9)], PAUSES, id="word-on-its-sound"),
        pytest.param(SHORT, [(8.8, 9.2, "对", 0.5)], PAUSES, id="chinese-word-at-the-limit"),
        pytest.param(SHORT, [YES], PAUSES, id="word-timed-in-the-pause-after-its-sound"),
        pytest.param(SHORT, [(8.8, 9.0, " El", 0.2), (9.0, 9.2, " Dorado", 0.9)], PAUSES, id="one-sure-word-of-two"),
        pytest.param((0.0, 0.6), [(0.1, 0.4, " Go.", 0.9)], [(0.43, 4.0)], id="start-of-the-video"),
        pytest.param((29.3, 30.0), [(29.5, 29.9, " Bye.", 0.9)], [(26.0, 29.47)], id="end-of-the-video"),
    ],
)
def test_a_short_clip_of_confirmed_speech_is_mentioned_but_does_not_block(window, words, pauses):
    assert findings(window, words, pauses) == [("clip_too_short", False)]


@pytest.mark.parametrize(
    ("window", "words", "pauses"),
    [
        pytest.param(SHORT, [], PAUSES, id="no-word"),
        pytest.param(SHORT, [(1.0, 2.0, " before", 0.9), (12.0, 13.0, " after", 0.9)], PAUSES, id="words-elsewhere-only"),
        pytest.param(SHORT, [(8.8, 9.2, " Yes.", 0.49)], PAUSES, id="unsure-word"),
        pytest.param(SHORT, [(8.8, 9.2, " Yes.")], PAUSES, id="word-without-probability"),
        pytest.param(SHORT, [(8.8, 9.2, " Yes.", "nan")], PAUSES, id="unusable-probability"),
        pytest.param(SHORT, [(8.8, 9.2, " ...", 0.9)], PAUSES, id="punctuation-only"),
        pytest.param(SHORT, [(8.8, 9.2, " [Music]", 0.9)], PAUSES, id="sound-marker"),
        pytest.param(SHORT, [(8.8, 9.2, " ♪", 0.9)], PAUSES, id="music-note"),
        pytest.param(SHORT, [(8.8, 9.2, " Yes.", 0.9)], PAUSES[:1], id="no-pause-after-it"),
        pytest.param(SHORT, [(8.8, 9.2, " Yes.", 0.9)], PAUSES[1:], id="no-pause-before-it"),
        # The word is in the pause, and the sound beside it is too long to be that word.
        pytest.param((5.0, 6.8), [(6.62, 6.79, " hm", 0.9)], [(3.0, 5.1), (6.6, 9.0)], id="quiet-word-after-a-longer-sound"),
    ],
)
def test_a_short_clip_without_confirmed_speech_still_blocks(window, words, pauses):
    assert findings(window, words, pauses) == [("clip_too_short", True)]


def test_a_short_clip_that_cuts_a_word_still_needs_review():
    # The clip ends in the middle of "Yes." and there is no pause there.
    assert findings((8.612, 9.0), [(8.8, 9.2, " Yes.", 0.9)], PAUSES[:1]) == [("clip_too_short", True), ("end_inside_word", True)]


# ----- the pipeline and the approval, through the real API -----

@pytest.fixture
def api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        client = AuthenticatedConnection(server, timeout=10)
        try:
            client.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        yield call
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def finished(make_job, run_job, fake_media, monkeypatch):
    """A Full Auto run over the given words: the real plan and boundary check, and a stand-in for the renderer."""
    monkeypatch.setattr(pipeline_executor, "refine_clip_boundaries", refine_clip_boundaries)

    def run(*spoken, completion_status: str = "done"):
        fake_media.hooks["generate_cuts"] = lambda job_dir, *args, **kwargs: plan_job(job_dir, *spoken)
        fake_media.hooks["render_final_video"] = lambda settings, job_dir, *args, **kwargs: render(job_dir)
        job = run_job(make_job(), render_final_enabled=True, completion_status=completion_status)
        assert job.error is None
        assert (job.job_dir / "final.mp4").is_file()
        return job

    return run


def traces(job) -> dict[str, Any]:
    final = job.job_dir / "final.mp4"
    return {
        "final": (hashlib.sha256(final.read_bytes()).hexdigest(), final.stat().st_mtime_ns),
        **{name: (job.job_dir / name).read_bytes() for name in ("cuts.json", "clip_refinement.json", "transcript.json")},
    }


def blocking(body: dict[str, Any]) -> list[dict[str, Any]]:
    return body["error"]["details"]["blocking"]


def codes(body: dict[str, Any]) -> list[str]:
    return [item["code"] for item in blocking(body)]


def test_full_auto_finishes_with_a_short_spoken_word(finished):
    job = finished(YES)

    assert job.status == "done"
    kept = [(clip["start"], clip["end"]) for clip in read_json(job.job_dir / "cuts.json")["clips"] if clip["keep"]]
    assert kept == [(0.0, 6.624), SHORT, (11.322, 30.0)]
    state = read_json(job.job_dir / "clip_refinement.json")
    assert state["status"] == "accepted"
    assert [(issue["code"], issue["blocking"]) for issue in state["final_report"]["issues"]] == [("clip_too_short", False)]


def test_a_run_that_stops_for_review_is_approved_as_it_is(finished, api):
    job = finished(YES, completion_status="needs_review")
    assert job.status == "needs_review"
    name, before = job.job_dir.name, traces(job)

    status, quality = api("GET", f"/api/v1/jobs/{name}/quality")
    assert (status, quality["status"], quality["blocking"]) == (200, "advisory", [])
    assert [item["clips"] for item in quality["advisory"] if item["code"] == "short_speech_clips"] == [[SHORT_CLIP]]

    status, body = api("POST", f"/jobs/{name}/approve", {})

    assert (status, body["status"]) == (200, "done")
    assert traces(job) == before
    assert api("GET", "/api/v1/queue")[1]["items"] == []


@pytest.mark.parametrize(
    "spoken",
    [(), ((9.26, 9.8, " Yes.", 0.3),), ((9.26, 9.8, " Yes."),)],
    ids=["no-word", "unsure-word", "no-probability"],
)
def test_a_short_clip_without_evidence_is_approved_only_by_confirming_it(finished, api, spoken):
    job = finished(*spoken)
    assert job.status == "needs_review"
    name, before = job.job_dir.name, traces(job)

    status, body = api("POST", f"/jobs/{name}/approve", {})
    assert (status, body["error"]["code"], codes(body)) == (409, "quality_gate_failed", ["short_clips_unconfirmed"])
    item = blocking(body)[0]
    assert item["clips"] == [SHORT_CLIP]
    for wrong in ("", "0" * 64, True, None, [item["confirm_token"]]):
        status, body = api("POST", f"/jobs/{name}/approve", {"confirm_short_clips": wrong})
        assert (status, codes(body)) == (409, ["short_clips_unconfirmed"])
    assert read_json(job.state_path)["status"] == "needs_review"

    status, body = api("POST", f"/jobs/{name}/approve", {"confirm_short_clips": item["confirm_token"]})

    assert (status, body["status"]) == (200, "done")
    assert traces(job) == before
    assert api("GET", "/api/v1/queue")[1]["items"] == []


@pytest.fixture
def unconfirmed(finished, api):
    """A job waiting because of a short clip without evidence: the job, its approve call and the token to confirm it."""
    job = finished()
    path = f"/jobs/{job.job_dir.name}/approve"
    token = blocking(api("POST", path, {})[1])[0]["confirm_token"]

    def approve() -> list[str]:
        status, body = api("POST", path, {"confirm_short_clips": token})
        assert status == 409
        assert read_json(job.state_path)["status"] == "needs_review"
        return codes(body)

    return job, approve


def test_a_confirmation_covers_only_the_plan_that_was_shown(unconfirmed):
    job, approve = unconfirmed
    change_plan(job.job_dir, lambda clips: clips[1].update(end=9.3))
    render(job.job_dir)  # the video is current, the check the person confirmed is not

    assert approve() == ["clip_refinement_required"]


def test_a_confirmation_needs_the_video_of_the_current_plan(unconfirmed):
    job, approve = unconfirmed
    (job.job_dir / "final.mp4").write_bytes(mp4(text="another video, without a record of its clips"))
    assert approve() == ["render_outdated"]
    (job.job_dir / "final.mp4").unlink()
    assert "render_missing" in approve()


def test_confirming_short_clips_does_not_excuse_other_findings(unconfirmed):
    job, approve = unconfirmed
    path = job.job_dir / "clip_refinement.json"
    state = read_json(path)
    state["final_report"]["issues"].append({"code": "end_inside_word", "message": "", "blocking": True, "clip_index": 0})
    path.write_text(json.dumps(state), encoding="utf-8")

    assert approve() == ["clip_refinement_required"]


def test_an_emptied_plan_is_still_refused(unconfirmed):
    job, approve = unconfirmed
    before = (job.job_dir / "final.mp4").read_bytes()
    change_plan(job.job_dir, lambda clips: clips.clear())

    assert "cut_plan_empty" in approve()
    assert (job.job_dir / "final.mp4").read_bytes() == before


def test_a_video_rendered_from_another_plan_is_not_approved(finished, api):
    job = finished(YES, completion_status="needs_review")
    change_plan(job.job_dir, lambda clips: clips.pop())

    status, body = api("POST", f"/jobs/{job.job_dir.name}/approve", {})

    assert status == 409
    assert "render_outdated" in codes(body)


def test_a_check_is_made_again_when_the_word_becomes_certain(settings, make_job):
    """The probability is part of the decision, so a result saved for another one (or by an earlier version) is not reused."""
    job = make_job()
    plan_job(job.job_dir, (9.26, 9.8, " Yes.", 0.3))
    first = refine_clip_boundaries(settings, job.job_dir)
    (job.job_dir / "transcript.json").write_text(json.dumps(transcript([*SENTENCES, YES])), encoding="utf-8")

    second = refine_clip_boundaries(settings, job.job_dir)

    assert (first["status"], second["status"]) == ("needs_review", "accepted")
