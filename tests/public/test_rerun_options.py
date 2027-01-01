"""Rerunning a stage uses the options of the job, whatever the queue did for the job since.

A job has one queue item. Every command (a publish package, an export, segments ...) replaces its payload, and the options of
the job used to go with it: the next "Rerun stage" rendered a vertical video with captions again as a landscape video without
any. The options are now kept beside the payload. A flag that a request names, when the job is submitted or rerun, is its
choice, also where the profile switches it on. Here the requests go through the HTTP API and the items through the code of
the queue worker; only the work itself is replaced, and its options are recorded.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from functools import partial
from auth_test_support import AuthenticatedConnection
from typing import Any

import pytest

from video_automation import api as app
from video_automation.jobs import load_job
from video_automation.library_api import library_database_path, queue_repository_for
from video_automation.task_queue import QueueRepository, QueueService

TALL = {"vertical": True, "burn_subtitles": True}
WIDE = {"vertical": False, "burn_subtitles": False}
COMMANDS = {
    "package": ("publish/package", {"platforms": ["douyin"]}),
    "export": ("project-export/generate", {"include_clips": True}),
    "segments": ("segments/generate", {"platforms": ["douyin"], "force": True}),
    "metadata": ("metadata/generate", {"platform": "douyin"}),
}


@pytest.fixture
def work(monkeypatch) -> list[dict[str, Any]]:
    """What the worker was told to do, in order: {"command": name} or the options of a run."""
    done: list[dict[str, Any]] = []

    def run(settings, job, **options: Any):
        done.append({
            "job": job.job_dir.name, "stages": options["selected_stages"], "encoder": settings.render_video_encoder, "framing": settings.vertical_mode, "highlights": settings.unattended_highlights_enabled,
            **{name: options[keyword] for name, keyword in app.PIPELINE_FLAG_NAMES.items()},
            "skip_transcribe": options["skip_transcribe"], "whisper_language": options["whisper_language"],
            "caption_look": settings.ass_preset, "platforms": settings.export_platforms,
        })
        job.set_status("needs_review")
        return job

    monkeypatch.setattr(app, "process_job", run)
    for name in ("generate_publish_package", "generate_project_exports", "generate_platform_segments", "generate_metadata"):
        monkeypatch.setattr(app, name, lambda *_args, _name=name, **_options: done.append({"command": _name}))
    return done


class Client:
    """The HTTP API of the app and, on request, its queue worker."""

    def __init__(self, settings):
        self.settings = settings
        self.start()

    def start(self) -> None:
        self.server = app.create_server(self.settings, start_queue_worker=False)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def restart(self) -> None:
        from video_automation import library_api

        self.stop()
        library_api._QUEUE_REPOSITORIES.clear()  # a new process opens the database again
        self.start()

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        client = AuthenticatedConnection(self.server, timeout=10)
        try:
            client.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def run_queue(self) -> None:
        service = QueueService(queue_repository_for(self.settings), partial(app._execute_queue_item, self.settings))
        assert service.run_once()

    def submit(self, source, **options: Any) -> str:
        status, job = self.post("/process", {"path": str(source), "force": True, **options})
        assert status == 202, job
        self.run_queue()
        return job["id"]

    def command(self, job: str, name: str) -> None:
        action, body = COMMANDS[name]
        status, answer = self.post(f"/jobs/{job}/{action}", body)
        assert status == 202, answer
        self.run_queue()

    def rerun(self, job: str, stage: str = "render_final", **asked: Any) -> None:
        status, answer = self.post(f"/jobs/{job}/rerun", {"stage": stage, **asked})
        assert status == 202, answer
        assert answer["queue"]["retry_stage"] == stage and "_command" not in answer["queue"]["payload"]
        self.run_queue()


@pytest.fixture
def client(settings, work):
    client = Client(replace(settings, api_host="127.0.0.1", api_port=0, min_free_disk_bytes=0, render_video_encoder="h264_nvenc"))
    yield client
    client.stop()


@pytest.fixture
def recording(tmp_path):
    source = tmp_path / "recording.mp4"
    source.write_bytes(b"synthetic placeholder, never decoded")
    return source


def shown(work: list[dict[str, Any]], **wanted: Any) -> dict[str, Any]:
    """The wanted fields as the last piece of work had them."""
    return {name: work[-1].get(name) for name in wanted}


def stored_options(settings, job: str) -> str:
    with sqlite3.connect(library_database_path(settings)) as db:
        return db.execute("SELECT process_options_json FROM task_queue WHERE job_name = ?", (job,)).fetchone()[0]


# ----- the options stay with the job -----


@pytest.mark.parametrize("between", [["package"], ["export"], ["segments"], ["metadata"], ["package", "export", "segments"]], ids=lambda names: "+".join(names))
def test_a_stage_rerun_after_other_work_keeps_the_options(client, work, recording, between):
    job = client.submit(recording, profile="", skip_transcribe=True, plan_crop=True, render_final=True, whisper_language="en", **TALL)
    submitted = work[-1]
    for name in between:
        client.command(job, name)
    assert [entry.get("command") for entry in work[1:]] == [{"package": "generate_publish_package", "export": "generate_project_exports", "segments": "generate_platform_segments", "metadata": "generate_metadata"}[name] for name in between]
    client.rerun(job)
    assert work[-1] == {**submitted, "stages": ["render_final"]}
    for name in between:  # the same again after the app was started anew
        client.command(job, name)
    client.restart()
    client.rerun(job)
    assert work[-1] == {**submitted, "stages": ["render_final"]}


def test_a_profile_stays_with_the_job_too(client, work, recording):
    job = client.submit(recording, profile="douyin", skip_transcribe=True)
    client.command(job, "package")
    client.rerun(job)
    assert shown(work, **TALL) == TALL


def test_asked_for_options_replace_the_kept_ones_and_stay(client, work, recording):
    job = client.submit(recording, skip_transcribe=True, **TALL)
    client.command(job, "package")
    client.rerun(job, **WIDE)
    assert shown(work, **WIDE) == WIDE
    client.command(job, "export")
    client.rerun(job)
    assert shown(work, **WIDE) == WIDE
    client.rerun(job, vertical=True)  # only what is named changes
    assert shown(work, **TALL) == {"vertical": True, "burn_subtitles": False}


@pytest.mark.parametrize("between", [[], ["package"]], ids=["at-once", "after-a-package"])
def test_off_is_meant_even_when_the_profile_says_on(client, work, recording, between):
    job = client.submit(recording, profile="douyin", skip_transcribe=True)
    for name in between:
        client.command(job, name)
    client.rerun(job, **WIDE)
    assert shown(work, **WIDE, detect_silence=True) == {**WIDE, "detect_silence": True}  # the rest of the profile holds
    client.command(job, "export")
    client.rerun(job)
    assert shown(work, **WIDE) == WIDE
    client.rerun(job, vertical=None, burn_subtitles=None)  # taken back: the profile decides again
    assert shown(work, **TALL) == TALL
    client.rerun(job, **WIDE)
    client.rerun(job, profile="youtube_shorts")  # and so does another profile
    assert shown(work, **TALL) == TALL


def test_the_encoder_of_one_job_is_kept_and_can_be_cleared(client, work, recording, tmp_path):
    usual = client.settings.render_video_encoder
    job = client.submit(recording, skip_transcribe=True, **TALL)
    other_source = tmp_path / "other.mp4"
    other_source.write_bytes(b"another placeholder")
    other = client.submit(other_source, skip_transcribe=True, **WIDE)
    client.rerun(job, render_video_encoder="libx264")
    client.command(job, "package")
    client.rerun(job)
    assert work[-1]["encoder"] == "libx264"
    client.command(other, "package")
    client.rerun(other)
    assert shown(work, encoder=usual, **WIDE) == {"encoder": usual, **WIDE}
    client.rerun(job, render_video_encoder=None)
    assert shown(work, encoder=usual, **TALL) == {"encoder": usual, **TALL}
    assert not (client.settings.root / ".env").exists()


def test_a_job_that_picks_highlights_goes_on_doing_so(client, work, recording):
    job = client.submit(recording, unattended_highlights=True, **TALL)
    client.command(job, "metadata")
    client.rerun(job, "render_highlights")
    assert work[-1]["highlights"] is True and work[-1]["stages"] == ["render_highlights"]
    status, answer = client.post(f"/jobs/{job}/rerun", {"stage": "render_highlights", "unattended_highlights": "yes"})
    assert status == 400, answer
    assert load_job(client.settings.jobs_dir / job / "job.json").status == "needs_review"


@pytest.mark.parametrize(("step", "options"), [(1, WIDE), (3, TALL)])
def test_the_jobs_of_the_three_steps_keep_their_layout(client, work, recording, step, options):
    job = client.submit(recording, flow_id="flow-a", flow_stage=step, skip_transcribe=step == 1, plan_crop=step == 3, render_final=True, **options)
    submitted = work[-1]
    client.command(job, "export")
    client.rerun(job)
    assert work[-1] == {**submitted, "stages": ["render_final"]}
    assert work[-1]["highlights"] is False


@pytest.mark.parametrize("captions", [True, False], ids=["with-captions", "without"])
def test_a_vertical_finish_keeps_its_choice_of_captions(client, work, recording, captions):
    """With a rerun the page names the layout of the step, and not the captions: those were chosen for this video."""
    job = client.submit(recording, flow_id="flow-a", flow_stage=3, plan_crop=True, render_final=True, vertical=True, burn_subtitles=captions)
    page = {"profile": "", "skip_transcribe": False, "plan_crop": True, "render_final": True, "vertical": True, "unattended_highlights": False}
    client.command(job, "export")
    client.restart()
    for asked in (page, {**page, "render_video_encoder": "libx264"}, page):
        client.rerun(job, **asked)
        assert shown(work, **TALL) == {"vertical": True, "burn_subtitles": captions}
    assert work[-1]["encoder"] == "libx264"


def test_a_recipe_stays_as_it_was(client, work, recording):
    status, recipe = client.post("/api/v1/recipes", {"name": "Mine", "options": {"vertical": True, "burn_subtitles": True, "detect_silence": True}})
    assert status in (200, 201), recipe
    job = client.submit(recording, recipe_id=recipe["id"], skip_transcribe=True)
    client.command(job, "package")
    client.rerun(job)
    assert shown(work, detect_silence=True, **TALL) == {"detect_silence": True, **TALL}
    client.rerun(job, vertical=False)
    client.command(job, "package")
    client.rerun(job)
    assert shown(work, **TALL) == {"vertical": False, "burn_subtitles": True}


# ----- what a job is submitted with -----


@pytest.mark.parametrize(("profile", "asked"), [("douyin", WIDE), ("youtube_shorts", WIDE), ("fast", {"burn_subtitles": False})])
def test_off_at_submission_is_meant_even_when_the_profile_says_on(client, work, recording, tmp_path, profile, asked):
    job = client.submit(recording, profile=profile, skip_transcribe=True, **asked)
    assert shown(work, **asked, detect_silence=True) == {**asked, "detect_silence": True}  # the rest of the profile holds
    client.command(job, "package")
    client.restart()
    client.rerun(job)
    assert shown(work, **asked) == asked
    other = tmp_path / "other.mp4"
    other.write_bytes(b"another placeholder")
    client.submit(other, profile=profile, skip_transcribe=True)  # nothing of the first job reaches another one
    assert shown(work, **asked) == {name: profile != "fast" or name == "burn_subtitles" for name in asked}
    client.rerun(job, vertical=True)
    assert shown(work, **{**asked, "vertical": True}) == {**asked, "vertical": True}


@pytest.mark.parametrize("unsaid", [{}, {"vertical": None, "burn_subtitles": None}], ids=["left-out", "null"])
def test_flags_that_are_not_named_are_the_profiles(client, work, recording, unsaid):
    job = client.submit(recording, profile="douyin", skip_transcribe=True, **unsaid)
    assert shown(work, **TALL) == TALL
    client.command(job, "package")
    client.rerun(job)
    assert shown(work, **TALL) == TALL


@pytest.mark.parametrize("profile", ["fast", "bilibili"])
def test_on_at_submission_is_meant_where_the_profile_says_off(client, work, recording, profile):
    job = client.submit(recording, profile=profile, skip_transcribe=True, vertical=True)
    assert shown(work, **TALL) == TALL
    client.command(job, "export")
    client.rerun(job)
    assert shown(work, **TALL) == TALL


@pytest.mark.parametrize("value", ["false", "true", 0, 1, [], {}])
def test_a_flag_that_is_not_true_false_or_null_is_refused(client, work, recording, value):
    status, answer = client.post("/process", {"path": str(recording), "profile": "douyin", "vertical": value})
    assert (status, answer["error"]) == (400, "vertical must be true, false or null")
    assert not list(client.settings.jobs_dir.glob("*")) and queue_repository_for(client.settings).list_items() == []
    job = client.submit(recording, profile="douyin", skip_transcribe=True)
    status, answer = client.post(f"/jobs/{job}/rerun", {"stage": "render_final", "burn_subtitles": value})
    assert (status, answer["error"]) == (400, "burn_subtitles must be true, false or null")
    assert work[-1]["stages"] != ["render_final"]


def test_the_server_keeps_its_own_entries(client, work, recording):
    status, job = client.post("/process", {
        "path": str(recording), "profile": "douyin", "skip_transcribe": True, "_explicit_flags": ["vertical", "burn_subtitles"],
        "_command": "generate_publish_package", "_command_payload": {"platforms": ["douyin"]}, "_recipe_snapshot": {"options": {"vertical": False}},
    })
    assert status == 202, job
    client.run_queue()
    assert "command" not in work[-1] and shown(work, **TALL) == TALL
    payload = queue_repository_for(client.settings).get_by_job(job["id"])["payload"]
    assert not {"_explicit_flags", "_command", "_command_payload", "_recipe_snapshot"} & set(payload)


def test_each_item_of_a_batch_has_what_it_names(client, work, tmp_path):
    sources = []
    for index in range(4):
        sources.append(tmp_path / f"recording-{index}.mp4")
        sources[-1].write_bytes(f"placeholder {index}".encode())
    status, answer = client.post("/process/batch", {"profile": "douyin", "skip_transcribe": True, "force": True, "vertical": False, "items": [
        {"path": str(sources[0])},
        {"path": str(sources[1]), "vertical": True},
        {"path": str(sources[2]), "vertical": None},
        {"path": str(sources[3]), "burn_subtitles": False},
    ]})
    assert status == 202, answer
    for _ in sources:
        client.run_queue()
    made = {entry["job"]: (entry["vertical"], entry["burn_subtitles"]) for entry in work}
    assert [made[job["id"]] for job in answer["jobs"]] == [(False, True), (True, True), (True, True), (False, False)]


def test_a_batch_with_a_flag_that_is_not_a_boolean_makes_no_job(client, work, tmp_path):
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    for path in (first, second):
        path.write_bytes(b"placeholder")
    status, answer = client.post("/process/batch", {"profile": "douyin", "items": [{"path": str(first), "vertical": False}, {"path": str(second), "vertical": "no"}]})
    assert (status, answer["error"]) == (400, "item 2: vertical must be true, false or null")
    assert not list(client.settings.jobs_dir.glob("*")) and queue_repository_for(client.settings).list_items() == []


# ----- nothing else is kept, and nothing of a command gets into a render -----


def test_a_command_adds_nothing_to_the_job(client, work, recording):
    job = client.submit(recording, skip_transcribe=True, project_id="", **TALL)
    kept = stored_options(client.settings, job)
    status, answer = client.post(f"/jobs/{job}/publish/package", {"platforms": ["douyin"], "vertical": False, "profile": "bilibili", "api_key": "sk-secret"})
    assert status == 202, answer
    client.run_queue()
    assert stored_options(client.settings, job) == kept
    client.rerun(job, api_key="sk-secret", _command="generate_publish_package", _command_payload={"token": "sk-secret"}, _explicit_flags=["detect_silence"])
    assert shown(work, **TALL) == TALL and work[-1]["stages"] == ["render_final"] and work[-1]["detect_silence"] is False
    payload = queue_repository_for(client.settings).get_by_job(job)["payload"]
    assert "sk-secret" not in json.dumps(payload) + stored_options(client.settings, job)
    assert set(json.loads(stored_options(client.settings, job))) == {"skip_transcribe", "vertical", "burn_subtitles", "_explicit_flags"}


def test_a_command_for_a_busy_job_is_refused_and_changes_nothing(client, work, recording):
    job = client.submit(recording, skip_transcribe=True, **TALL)
    status, answer = client.post(f"/jobs/{job}/rerun", {"stage": "render_final"})
    assert status == 202, answer
    queued = queue_repository_for(client.settings).get_by_job(job)
    for action, body in (COMMANDS["package"], ("rerun", {"stage": "plan_cuts", "vertical": False})):
        assert client.post(f"/jobs/{job}/{action}", body)[0] == 409
    assert queue_repository_for(client.settings).enqueue(job, {"_command": "generate_metadata"}) == queued
    assert queue_repository_for(client.settings).get_by_job(job) == queued
    client.run_queue()
    assert shown(work, **TALL) == TALL


# ----- "Retry" in the queue -----


def test_the_queue_retries_the_stage_and_not_the_command(client, work, recording):
    job = client.submit(recording, skip_transcribe=True, **TALL)
    client.command(job, "package")
    item = queue_repository_for(client.settings).get_by_job(job)
    status, answer = client.post(f"/api/v1/queue/{item['id']}/retry-stage", {"stage": "render_final"})
    assert status == 200, answer
    client.run_queue()
    assert shown(work, **TALL) == TALL and work[-1]["stages"] == ["render_final"]
    assert load_job(client.settings.jobs_dir / job / "job.json").status == "needs_review"  # and not "queued" for ever


# ----- jobs from before the options were kept -----

OLD_TABLE = """
CREATE TABLE task_queue (
    id TEXT PRIMARY KEY, job_name TEXT NOT NULL UNIQUE, payload_json TEXT NOT NULL, status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0, position INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0, retry_stage TEXT,
    worker_pid INTEGER, heartbeat_at TEXT, error TEXT, pause_requested INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, completed_at TEXT
)"""
COMMAND_PAYLOAD = {"path": "source.mp4", "_command": "generate_publish_package", "_command_payload": {"platforms": ["douyin"]}}


def old_database(settings, **payloads: dict[str, Any]) -> None:
    path = library_database_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(OLD_TABLE)
        for position, (job, payload) in enumerate(payloads.items()):
            db.execute(
                "INSERT INTO task_queue(id, job_name, payload_json, status, position, created_at, updated_at) VALUES(?, ?, ?, 'completed', ?, 'then', 'then')",
                (f"queue_{job}", job, json.dumps(payload), position),
            )
    db.close()


def test_an_older_database_is_extended_and_its_rows_are_used(settings):
    old_database(settings, **{"run": {"path": "a.mp4", "profile": "douyin", "force": True, "project_id": "p"}, "command": COMMAND_PAYLOAD})
    path = library_database_path(settings)
    first, second = QueueRepository(path), QueueRepository(path)  # the server and its worker
    assert first.process_options("run") == second.process_options("run") == {"profile": "douyin"}
    assert first.process_options("command") == first.process_options("unknown") == {}
    first.enqueue("run", {"path": "a.mp4", "_command": "generate_metadata", "_command_payload": {"vertical": False}})
    assert second.process_options("run") == {"profile": "douyin"}


@pytest.mark.parametrize("records", ["render-preview", "video-record", "step", "step-without-captions", "none"])
def test_what_an_older_version_lost_is_taken_from_the_records_of_the_job(settings, make_job, work, records):
    job = make_job("needs_review", "old")
    (job.job_dir / "crop_plan.json").write_text('{"status": "ready"}', encoding="utf-8")  # says nothing about the last video
    if records == "render-preview":
        preview = {"output_path": r"C:\jobs\old\final.mp4", "vertical": True, "burn_subtitles": True}
        (job.job_dir / "final_render_preview.json").write_text(json.dumps(preview), encoding="utf-8")
    elif records == "video-record":  # the preview was written for another platform since
        preview = {"output_path": "/jobs/old/variants/bilibili.mp4", "vertical": False, "burn_subtitles": True}
        (job.job_dir / "final_render_preview.json").write_text(json.dumps(preview), encoding="utf-8")
        (job.job_dir / "final_timeline_map.json").write_text('{"vertical": true}', encoding="utf-8")
    elif records.startswith("step"):
        job.flow_id, job.flow_stage = "flow-old", 3
        job.save()
        if records == "step-without-captions":
            preview = {"output_path": "/jobs/old/final.mp4", "vertical": True, "burn_subtitles": False}
            (job.job_dir / "final_render_preview.json").write_text(json.dumps(preview), encoding="utf-8")
    old_database(settings, old=COMMAND_PAYLOAD)
    client = Client(replace(settings, api_host="127.0.0.1", api_port=0, min_free_disk_bytes=0))
    try:
        client.rerun("old")
        plain = {"vertical": True, "burn_subtitles": False}
        expected = {"render-preview": TALL, "video-record": plain, "step": TALL, "step-without-captions": plain, "none": WIDE}[records]
        assert shown(work, **TALL) == expected
        client.rerun("old", **WIDE)
        assert shown(work, **TALL) == WIDE
        client.command("old", "package")
        client.rerun("old")
        assert shown(work, **TALL) == WIDE  # a choice made now is kept and not looked up again
    finally:
        client.stop()


def test_the_queue_retry_of_an_older_job_uses_the_records_too(settings, make_job, work):
    job = make_job("needs_review", "old")
    (job.job_dir / "final_render_preview.json").write_text(json.dumps({"output_path": "final.mp4", **TALL}), encoding="utf-8")
    old_database(settings, old=COMMAND_PAYLOAD)
    client = Client(replace(settings, api_host="127.0.0.1", api_port=0, min_free_disk_bytes=0))
    try:
        assert client.post("/api/v1/queue/queue_old/retry-stage", {"stage": "render_final"})[0] == 200
        client.run_queue()
        assert shown(work, **TALL) == TALL and work[-1]["stages"] == ["render_final"]
    finally:
        client.stop()
