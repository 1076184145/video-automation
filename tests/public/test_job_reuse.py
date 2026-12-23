"""Submitting a file again finds its job, unless the request says another picture than the job makes.

The same file in the same mode is not worked on twice: a second click or a retry gets the job that is there. The answer
used to be that job also when the request asked for something else, such as no captions, and the finished video with
captions came back as if it were the new one. Here the requests go through the HTTP API.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import permutations

import pytest

from video_automation.jobs import create_job
from video_automation.profiles import PROFILE_PRESETS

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


# As the page sends them: with every flag, and an empty profile for a setup of one's own.
LAYOUTS = {name: {flag: flags[flag] for flag in ("vertical", "burn_subtitles")} for name, flags in PROFILE_PRESETS.items()}


@pytest.mark.parametrize("asked", ["by-name", "as-the-page-does"])
def test_every_preset_has_its_own_video(client, work, send, asked):  # noqa: F811
    """Douyin and YouTube Shorts share layout and captions, but not the look of the captions and the platform."""
    jobs = {}
    for name in PROFILE_PRESETS:
        options = {"profile": name, **(LAYOUTS[name] if asked == "as-the-page-does" else {})}
        status, jobs[name] = send(**options)
        assert status == 202 and send(**options) == (202, jobs[name]), "a second click"
        client.run_queue()
        assert work[-1]["job"] == jobs[name]
    assert len(set(jobs.values())) == len(PROFILE_PRESETS)
    made = {entry["job"]: (entry["caption_look"], entry["platforms"]) for entry in work}
    assert made[jobs["douyin"]] == ("douyin", ("douyin",))
    assert made[jobs["youtube_shorts"]] == ("classic", ("youtube_shorts",))
    for first, second in permutations(PROFILE_PRESETS, 2):
        assert send(profile=first) == (200, jobs[first]) and send(profile=second) == (200, jobs[second])
    assert len(work) == len(PROFILE_PRESETS), "going back to an earlier choice makes nothing again"


def test_a_setup_of_ones_own_is_no_preset(client, work, send):  # noqa: F811
    own = {"profile": "", "render_final": True, "vertical": True, "burn_subtitles": True}
    _, first = send(**own)
    client.run_queue()
    status, second = send(**{**own, "profile": "douyin"})
    client.run_queue()
    assert status == 202 and second != first
    assert send(**own) == (200, first) and send(**{**own, "profile": "douyin"}) == (200, second)
    status, found = send(vertical=True, burn_subtitles=True)
    assert status == 200 and found in {first, second}, "it names no preset, so either will do"
    assert [entry["caption_look"] for entry in work] == ["classic", "douyin"]


def test_a_recipe_counts_with_the_preset_it_has(client, work, send):  # noqa: F811
    def recipe(**options) -> str:
        status, made = client.post("/api/v1/recipes", {"name": "Mine", "options": options})
        assert status in (200, 201), made
        return made["id"]

    _, shorts = send(profile="youtube_shorts")
    client.run_queue()
    douyin = recipe(profile="douyin")
    status, made = send(recipe_id=douyin)
    assert status == 202 and made != shorts
    client.run_queue()
    assert work[-1]["caption_look"] == "douyin"
    assert send(recipe_id=douyin) == send(profile="douyin") == (200, made)
    assert send(recipe_id=recipe(profile="youtube_shorts")) == (200, shorts)
    status, found = send(recipe_id=recipe(vertical=True, burn_subtitles=True))
    assert status == 200 and found in {shorts, made}, "a recipe without a preset names none"
    assert len(work) == 2


def test_a_job_that_was_rerun_with_another_preset_has_that_one(client, work, send):  # noqa: F811
    _, job = send(profile="douyin")
    client.run_queue()
    client.rerun(job, "style_subtitles", profile="youtube_shorts")
    assert work[-1]["caption_look"] == "classic"
    assert send(profile="youtube_shorts") == (200, job)
    assert send(profile="douyin")[0] == 202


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
