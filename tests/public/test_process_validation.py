"""Process requests must pass validation before any item becomes visible."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path

import pytest

from video_automation.api import create_server
from video_automation.jobs import create_job
from video_automation.library_api import automation_repository_for, queue_repository_for, repository_for


@pytest.fixture
def request_api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def request(route, payload=None):
        client = AuthenticatedConnection(server, timeout=10)
        try:
            if payload is None:
                client.request("GET", route)
            else:
                client.request("POST", route, json.dumps(payload), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def assert_empty(settings, request_api):
    assert request_api("/jobs") == (200, [])
    assert not list(settings.jobs_dir.glob("*/job.json"))
    assert repository_for(settings).list_indexed_jobs() == []
    assert queue_repository_for(settings).list_items() == []


BAD_OPTIONS = [
    {"recipe_id": "missing"},
    {"project_id": "missing"},
    {"creator_kit_id": "missing"},
    {"unattended_highlights": "false"},
    {"unattended_highlights": True, "skip_transcribe": True},
    {"priority": "invalid"},
    {"priority": 2**64},
    {"force": True, "force_new": "bad"},
]


@pytest.mark.parametrize("options", BAD_OPTIONS)
def test_invalid_submission(settings, tmp_path, request_api, options):
    path = str(tmp_path / "source.mp4")
    status, _ = request_api("/process", {"path": path, **options})
    assert status == 400
    assert_empty(settings, request_api)
    status, job = request_api("/process", {"path": path})
    assert status == 202 and job["queue"]["status"] == "pending"


@pytest.mark.parametrize("options", BAD_OPTIONS + [None, {"path": "  "}, {"path": 42}])
def test_invalid_second_item(settings, tmp_path, request_api, options):
    second = {"skip_transcribe": True} if options is None else {"path": str(tmp_path / "b.mp4"), **options}
    status, error = request_api("/process/batch", {"items": [str(tmp_path / "a.mp4"), second]})
    assert status == 400
    assert_empty(settings, request_api)
    assert error["error"].startswith("item 2:")


def test_retry_with_valid_recipe(settings, tmp_path, request_api):
    path = str(tmp_path / "source.mp4")
    recipe = automation_repository_for(settings).create_recipe({"name": "accepted"})
    assert request_api("/process", {"path": path, "recipe_id": "missing"})[0] == 400
    status, job = request_api("/process", {"path": path, "recipe_id": recipe["id"]})
    assert status == 202 and job.get("queue")
    assert job["queue"]["payload"]["_recipe_snapshot"]["id"] == recipe["id"]


def test_repair_queued_job_without_queue_entry(settings, tmp_path, request_api):
    job = create_job(settings, tmp_path / "source.mp4")
    job.set_status("queued")
    payload = {"path": str(job.source_path)}
    first, second = [request_api("/process", payload)[1] for _ in range(2)]
    assert Path(first["job_dir"]) == job.job_dir
    assert first["queue"]["id"] == second["queue"]["id"]
    assert len(queue_repository_for(settings).list_items()) == 1


def test_invalid_context_does_not_change_existing_job(settings, tmp_path, request_api):
    payload = {"path": str(tmp_path / "source.mp4")}
    status, job = request_api("/process", payload)
    assert status == 202
    previous = repository_for(settings).list_indexed_jobs()
    assert request_api("/process", {**payload, "recipe_id": "missing"})[0] == 400
    assert repository_for(settings).list_indexed_jobs() == previous
    assert request_api("/process", payload)[1]["queue"]["id"] == job["queue"]["id"]


def test_batch_defaults_and_overrides(settings, tmp_path, request_api):
    repo = repository_for(settings)
    kit = repo.create_creator_kit({"name": "style"})
    project = repo.create_project({"name": "project", "default_kit_id": kit["id"]})
    recipe = automation_repository_for(settings).create_recipe({"name": "preset"})
    payload = {
        "project_id": project["id"], "recipe_id": recipe["id"], "priority": 2,
        "items": [str(tmp_path / "a.mp4"), {"source_path": str(tmp_path / "b.mp4"), "priority": 5}],
    }
    status, data = request_api("/process/batch", payload)
    assert status == 202
    assert [j["queue"]["priority"] for j in data["jobs"]] == [2, 5]
    for job in data["jobs"]:
        assert job["project_id"] == project["id"] and job["creator_kit_snapshot_id"]
        assert job["queue"]["payload"]["_recipe_snapshot"]["id"] == recipe["id"]
