"""How a vertical video is framed when nobody says so, and when somebody does.

.env.example and the settings page name VERTICAL_MODE=blur, the whole picture over a blurred background. The fallback in
the code was crop, and the Windows package has no env file, so only a source checkout got what is documented.

One video can also be given its own framing: vertical_mode of its job, which is kept with the job's other options.
"""

from __future__ import annotations

import json
import os
import shutil
from auth_test_support import AuthenticatedConnection
from pathlib import Path
from unittest.mock import patch

import pytest

from video_automation import config
from video_automation.config import Settings
from video_automation.crop import generate_vertical_crop_plan

from test_rerun_options import client, recording, work  # noqa: F401  (fixtures)
from test_turned_recording import plan

ROOT = Path(__file__).resolve().parents[2]
METHODS = {"blur": "fit_full_frame_blur_background", "pad": "fit_full_frame_pad", "crop": "anchored_safe_crop"}


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Load the settings of an app folder with these env files and this environment."""

    def run(*, template: bool = False, env_file: str | None = None, **environment: str) -> Settings:
        project = tmp_path / "app"
        shutil.rmtree(project, ignore_errors=True)
        project.mkdir()
        if template:
            shutil.copy(ROOT / ".env.example", project)
        if env_file is not None:
            (project / ".env").write_text(env_file, encoding="utf-8")
        monkeypatch.setattr(config, "PROJECT_ROOT", project)
        with patch.dict(os.environ, environment, clear=True):
            return Settings.load()

    return run


def framing(settings: Settings, folder: Path, width: int = 1920, height: int = 1080, **options) -> str:
    chosen = {"vertical_mode": settings.vertical_mode, **options}
    return {method: mode for mode, method in METHODS.items()}[plan(settings, folder, width, height, **chosen)["method"]]


def test_a_packaged_app_and_a_source_checkout_frame_a_new_video_alike(start, tmp_path):
    assert framing(start(), tmp_path / "packaged") == "blur"
    assert framing(start(template=True), tmp_path / "source") == "blur"
    assert framing(start(env_file="WHISPER_BACKEND=cli\n"), tmp_path / "other settings only") == "blur"


@pytest.mark.parametrize(("value", "expected"), [
    ("crop", "crop"), ("pad", "pad"), ("blur", "blur"), ("letterbox", "pad"), ("fit-blur", "blur"), ("CROP", "crop"), ("fill", "crop"),
])
def test_a_mode_that_was_set_is_used(start, tmp_path, value, expected):
    line = f"VERTICAL_MODE={value}\n"
    assert framing(start(env_file=line), tmp_path / "file") == expected
    assert framing(start(template=True, env_file=line), tmp_path / "file over the template") == expected
    assert framing(start(env_file="VERTICAL_MODE=pad\n", VERTICAL_MODE=value), tmp_path / "environment over the file") == expected


def test_a_video_that_was_already_framed_keeps_its_plan(start, tmp_path):
    earlier = plan(start(), tmp_path / "job", 768, 576, vertical_mode="crop")
    assert earlier["method"] == METHODS["crop"]
    assert generate_vertical_crop_plan(start(), tmp_path / "job") == earlier


# ----- the framing of one video -----


VERTICAL = {"profile": "douyin"}


@pytest.fixture
def ask(client, recording):  # noqa: F811
    """Send a request about the recording; returns the status and the answer."""

    def run(route: str = "/process", **body):
        return client.post(route, body if "items" in body or route != "/process" else {"path": str(recording), **body})

    return run


def answer_to(client, route: str) -> dict:  # noqa: F811
    connection = AuthenticatedConnection(client.server, timeout=10)
    try:
        connection.request("GET", route)
        return json.loads(connection.getresponse().read())
    finally:
        connection.close()


def choices(client, job: str) -> dict:  # noqa: F811
    return answer_to(client, f"/jobs/{job}")["render_choices"]


@pytest.mark.parametrize("mode", ["crop", "blur", "pad"])
def test_the_chosen_framing_is_the_one_of_this_video_only(client, work, ask, tmp_path, mode):  # noqa: F811
    status, job = ask(**VERTICAL, vertical_mode=mode)
    assert status == 202
    client.run_queue()
    other = tmp_path / "other.mp4"
    other.write_bytes(b"synthetic placeholder, never decoded")
    client.submit(other, **VERTICAL)
    assert [entry["framing"] for entry in work] == [mode, "blur"], "the next video has the default again"
    # It stays with the job: after a restart of the app, a command, another stage, and on the CPU.
    client.restart()
    client.command(job["id"], "package")
    client.rerun(job["id"])
    assert (work[-1]["framing"], work[-1]["encoder"]) == (mode, "h264_nvenc")
    client.rerun(job["id"], render_video_encoder="libx264")
    assert (work[-1]["framing"], work[-1]["encoder"]) == (mode, "libx264")
    recorded = json.loads((client.settings.jobs_dir / job["id"] / "run_config.json").read_text(encoding="utf-8"))
    assert recorded["vertical_mode_override"] == mode


def test_each_item_of_a_batch_can_have_its_own_framing(client, work, ask, tmp_path):  # noqa: F811
    paths = [str(tmp_path / f"{name}.mp4") for name in "abc"]
    items = [{"path": paths[0]}, {"path": paths[1], "vertical_mode": "crop"}, {"path": paths[2], "vertical_mode": None}]
    assert ask("/process/batch", **VERTICAL, vertical_mode="pad", items=items)[0] == 202
    for _ in items:
        client.run_queue()
    assert [entry["framing"] for entry in work] == ["pad", "crop", "blur"]


@pytest.mark.parametrize("value", ["zoom", "letterbox", "crop;pad", 1, True, ["crop"], {}])
def test_an_unknown_framing_is_refused_before_anything_is_made(client, ask, tmp_path, value):  # noqa: F811
    status, answer = ask(**VERTICAL, vertical_mode=value)
    assert status == 400 and "vertical_mode" in answer["error"]
    items = [str(tmp_path / "a.mp4"), {"path": str(tmp_path / "b.mp4"), "vertical_mode": value}]
    status, answer = ask("/process/batch", items=items)
    assert status == 400 and answer["error"].startswith("item 2:")
    assert not list(client.settings.jobs_dir.glob("*/job.json"))


def test_the_framing_of_a_job_changes_only_together_with_its_plan(client, work, ask):  # noqa: F811
    """A render uses the plan in the job folder. A framing named for another stage would be ignored, so it is refused."""
    _, job = ask(**VERTICAL, vertical_mode="crop")
    client.run_queue()
    for stage, mode in (("render_final", "pad"), ("render_final", None), ("plan_crop", "zoom")):
        status, answer = ask(f"/jobs/{job['id']}/rerun", stage=stage, vertical_mode=mode)
        assert status == 400 and "vertical_mode" in answer["error"]
    assert answer_to(client, f"/jobs/{job['id']}")["status"] == "needs_review" and len(work) == 1
    client.rerun(job["id"], "plan_crop", vertical_mode="pad")
    client.rerun(job["id"])
    assert [entry["framing"] for entry in work] == ["crop", "pad", "pad"]
    client.rerun(job["id"], "plan_crop", vertical_mode=None)
    assert work[-1]["framing"] == "blur", "null takes the choice back"


@pytest.mark.parametrize(("first", "second", "same"), [
    ({"vertical_mode": "crop"}, {"vertical_mode": "pad"}, False),
    ({}, {"vertical_mode": "pad"}, False),
    ({"vertical_mode": "pad"}, {}, False),
    ({"vertical_mode": "pad"}, {"vertical_mode": "pad"}, True),
    ({}, {"vertical_mode": "blur"}, True),
    ({"vertical_mode": "blur"}, {}, True),
    ({}, {}, True),
], ids=["another", "chosen-now", "default-now", "the-same", "the-default-by-name", "it-was-the-default", "nothing-named"])
def test_a_video_framed_otherwise_is_no_answer(client, work, ask, first, second, same):  # noqa: F811
    _, before = ask(**VERTICAL, **first)
    assert (ask(**VERTICAL, **second)[1]["id"] == before["id"]) is same, "it is still waiting"
    client.run_queue()
    assert (ask(**VERTICAL, **second)[1]["id"] == before["id"]) is same


def test_the_framing_a_video_has_counts_and_not_the_present_default(client, work, ask):  # noqa: F811
    """A video from before the default changed is cropped: it answers a request for that, and not one that names blur."""
    _, before = ask(**VERTICAL)
    client.run_queue()
    plan(client.settings, client.settings.jobs_dir / before["id"], 1920, 1080, vertical_mode="crop")
    assert ask(**VERTICAL)[1]["id"] == before["id"] == ask(**VERTICAL, vertical_mode="crop")[1]["id"]
    assert ask(**VERTICAL, vertical_mode="blur")[1]["id"] != before["id"]


def test_the_framing_of_a_landscape_video_makes_no_difference(client, work, ask):  # noqa: F811
    _, before = ask(profile="bilibili")
    assert ask(profile="bilibili", vertical_mode="pad")[1]["id"] == before["id"]


def test_the_page_learns_what_a_video_was_made_with(client, work, ask):  # noqa: F811
    _, job = ask(**VERTICAL, burn_subtitles=False)
    client.run_queue()
    folder = client.settings.jobs_dir / job["id"]
    made = {"vertical": True, "burn_subtitles": False, "vertical_mode": None}
    assert choices(client, job["id"]) == {**made, "framing": None}, "nothing is planned yet"
    for mode in METHODS:
        plan(client.settings, folder, 1920, 1080, vertical_mode=mode)
        assert choices(client, job["id"]) == {**made, "framing": mode}
    (folder / "crop_plan.json").write_text('{"status": "ready", "ffmpeg_filter": "boxblur"}', encoding="utf-8")
    assert choices(client, job["id"])["framing"] == "crop", "what a render does with such a plan"
    _, wide = ask(profile="bilibili")
    assert choices(client, wide["id"]) == {"vertical": False, "burn_subtitles": True, "vertical_mode": None, "framing": None}


def test_the_server_says_that_it_knows_the_choice(client):  # noqa: F811
    assert answer_to(client, "/api/v1/capabilities")["features"]["job_vertical_mode"] is True
