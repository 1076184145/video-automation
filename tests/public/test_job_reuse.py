"""Submitting a file again finds its job, unless the request says another picture than the job makes.

The same file in the same mode is not worked on twice: a second click or a retry gets the job that is there. The answer
used to be that job also when the request asked for something else, such as no captions, and the finished video with
captions came back as if it were the new one. Here the requests go through the HTTP API.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from video_automation.jobs import create_job

from test_rerun_options import client, recording, work  # noqa: F401  (fixtures)

CAPTIONS = {"profile": "douyin", "burn_subtitles": True}
NO_CAPTIONS = {"profile": "douyin", "burn_subtitles": False}


@pytest.fixture
def send(client, recording):  # noqa: F811
    """Submit the recording as a page or a script does; returns the status and the name of the job."""

    def run(**options):
        status, job = client.post("/process", {"path": str(recording), **options})
        assert status in {200, 202}, job
        return status, job["id"]

    return run


@pytest.mark.parametrize(("first", "second"), [
    (CAPTIONS, NO_CAPTIONS), (NO_CAPTIONS, CAPTIONS), ({"profile": "douyin"}, NO_CAPTIONS),
    ({"render_final": True, "burn_subtitles": True}, {"render_final": True, "burn_subtitles": False}),
    ({"profile": "douyin"}, {"profile": "bilibili"}),
], ids=["captions-off", "captions-on", "off-against-the-profile", "without-a-profile", "another-profile"])
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "waiting"])
def test_another_picture_is_another_job(client, work, send, first, second, finished):  # noqa: F811
    _, before = send(**first)
    if finished:
        client.run_queue()
    status, after = send(**second)
    assert status == 202 and after != before, "the video that is there is not what was asked for"
    client.run_queue()
    if not finished:
        client.run_queue()
    assert [entry["job"] for entry in work] == [before, after]
    for options, entry in zip((first, second), work, strict=True):
        assert {name: entry[name] for name in options if name != "profile"} == {name: value for name, value in options.items() if name != "profile"}
    # Both are kept, and each is found again.
    assert send(**first)[1] == before and send(**second)[1] == after


@pytest.mark.parametrize("again", [
    CAPTIONS, {}, {"profile": "douyin"}, {"burn_subtitles": None}, {**CAPTIONS, "detect_freeze": False}, {**CAPTIONS, "vertical": True},
], ids=["the-same", "nothing-named", "only-the-profile", "null", "another-analysis", "what-the-profile-does-anyway"])
def test_the_same_picture_is_the_same_job(client, work, send, again):  # noqa: F811
    first = send(**CAPTIONS)
    assert first[0] == 202 and send(**again) == first, "it is still waiting"
    client.run_queue()
    assert send(**again) == (200, first[1]), "it is finished"
    assert len(work) == 1


def test_many_clicks_make_one_job(send):
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda number: send(**(CAPTIONS if number % 2 else NO_CAPTIONS)), range(16)))
    assert len({job for _, job in answers}) == 2


def test_a_job_nobody_knows_the_options_of_is_found_as_before(client, recording, send):  # noqa: F811
    job = create_job(client.settings, recording)
    job.status = "done"
    job.save()
    assert send(**NO_CAPTIONS) == (200, job.job_dir.name)


def test_the_steps_of_a_video_stay_together(client, work, recording, tmp_path):  # noqa: F811
    """A finish belongs to its rough cut; without captions it is another finish of the same rough cut."""
    flow = {"flow_id": "flow-one", "render_final": True}
    _, rough = client.post("/process", {**flow, "path": str(recording), "flow_stage": 1, "vertical": False, "burn_subtitles": False})
    edit = tmp_path / "edit.mp4"
    edit.write_bytes(b"synthetic placeholder, never decoded")
    finish = {**flow, "path": str(edit), "flow_stage": 3, "parent_job": rough["id"], "vertical": True}
    names = []
    for captions in (True, False, True):
        status, job = client.post("/process", {**finish, "burn_subtitles": captions})
        assert status == 202 and (job["flow_id"], job["flow_stage"], job["parent_job"]) == ("flow-one", 3, rough["id"])
        names.append(job["id"])
    assert names[0] == names[2] != names[1]
