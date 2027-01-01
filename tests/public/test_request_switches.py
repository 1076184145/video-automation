"""A switch of a request is true, false or null; the text "false" is not read as on.

The nine pipeline flags were already checked this way. skip_transcribe, source_integrity_scan, force and include_clips were
read with bool(), so "false" skipped transcription, forced a new job and every stage again, cut the clips of an export, or
started the tool installer with -Force. Now such a value is refused with HTTP 400 before any job, queue item, kept option or
file is made, also for a later item of a batch. True, false, null and a missing switch mean what they meant before.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path

import pytest

from video_automation import api, api_routes_system
from video_automation.api import create_server
from video_automation.api_system import set_tools_install_state, tools_install_snapshot
from video_automation.jobs import load_job
from video_automation.library_api import queue_repository_for

INVALID = ["false", "true", 0, 1, [], {}]
INVALID_IDS = ['"false"', '"true"', "0", "1", "[]", "{}"]


@pytest.fixture
def request_api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def request(route, payload):
        client = AuthenticatedConnection(server, timeout=10)
        try:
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


def name_of(job: dict) -> str:
    return Path(job["job_dir"]).name


def job_names(settings) -> list[str]:
    return sorted(path.parent.name for path in settings.jobs_dir.glob("*/job.json"))


def worker_options(settings, job_name: str) -> dict:
    """What the queue worker would run the job with."""
    job_settings, options = api._queued_process_config(settings, queue_repository_for(settings).get_by_job(job_name)["payload"])
    return {"skip_transcribe": options["skip_transcribe"], "scan": job_settings.source_integrity_scan_enabled, "force": options["force"]}


def finished(settings, job_name: str) -> None:
    """The job as the worker leaves it after a run."""
    queue = queue_repository_for(settings)
    queue.complete(queue.get_by_job(job_name)["id"])
    load_job(settings.jobs_dir / job_name / "job.json").set_status("needs_review")


# ----- /process and /process/batch -----

@pytest.mark.parametrize("name", ["skip_transcribe", "source_integrity_scan", "force"])
@pytest.mark.parametrize("value", INVALID, ids=INVALID_IDS)
def test_an_invalid_switch_makes_no_job(settings, tmp_path, request_api, name, value):
    status, body = request_api("/process", {"path": str(tmp_path / "source.mp4"), name: value})
    assert (status, body["error"]) == (400, f"{name} must be true, false or null")
    assert job_names(settings) == [] and queue_repository_for(settings).list_items() == []


@pytest.mark.parametrize(("options", "expected"), [
    ({}, {"skip_transcribe": False, "scan": True, "force": False}),
    ({"skip_transcribe": True, "source_integrity_scan": False, "force": True}, {"skip_transcribe": True, "scan": False, "force": True}),
    ({"skip_transcribe": False, "source_integrity_scan": True, "force": False}, {"skip_transcribe": False, "scan": True, "force": False}),
    # null: as before, as if not given, except that the scan is switched off (unchanged)
    ({"skip_transcribe": None, "source_integrity_scan": None, "force": None}, {"skip_transcribe": False, "scan": False, "force": False}),
], ids=["omitted", "true", "false", "null"])
def test_valid_switches_reach_the_worker(settings, tmp_path, request_api, options, expected):
    status, body = request_api("/process", {"path": str(tmp_path / "source.mp4"), **options})
    assert status == 202
    assert worker_options(settings, name_of(body)) == expected


def test_force_false_and_null_reuse_the_job_and_true_makes_a_new_one(settings, tmp_path, request_api):
    path = str(tmp_path / "source.mp4")
    first = name_of(request_api("/process", {"path": path})[1])
    for value in (False, None):
        assert name_of(request_api("/process", {"path": path, "force": value})[1]) == first
    assert name_of(request_api("/process", {"path": path, "force": True})[1]) != first
    assert len(job_names(settings)) == 2


def test_a_batch_default_or_a_later_item_with_an_invalid_switch_makes_no_job(settings, tmp_path, request_api):
    status, body = request_api("/process/batch", {"skip_transcribe": "false", "items": [str(tmp_path / "a.mp4")]})
    assert (status, body["error"]) == (400, "item 1: skip_transcribe must be true, false or null")
    items = [str(tmp_path / "a.mp4"), {"path": str(tmp_path / "b.mp4"), "source_integrity_scan": "false"}]
    status, body = request_api("/process/batch", {"items": items})
    assert (status, body["error"]) == (400, "item 2: source_integrity_scan must be true, false or null")
    assert job_names(settings) == [] and queue_repository_for(settings).list_items() == []

    items = [str(tmp_path / "a.mp4"), {"path": str(tmp_path / "b.mp4"), "skip_transcribe": True}]
    status, body = request_api("/process/batch", {"skip_transcribe": False, "items": items})
    assert status == 202
    assert [worker_options(settings, name_of(job))["skip_transcribe"] for job in body["jobs"]] == [False, True]


# ----- rerun -----

def test_a_rerun_with_an_invalid_switch_changes_nothing(settings, tmp_path, request_api):
    name = name_of(request_api("/process", {"path": str(tmp_path / "source.mp4"), "skip_transcribe": False, "source_integrity_scan": False})[1])
    finished(settings, name)
    queue = queue_repository_for(settings)
    kept, item = queue.process_options(name), queue.get_by_job(name)
    for switch in ("skip_transcribe", "source_integrity_scan"):
        status, body = request_api(f"/jobs/{name}/rerun", {"stage": "transcribe", switch: "false"})
        assert (status, body["error"]) == (400, f"{switch} must be true, false or null")
    assert queue.process_options(name) == kept and queue.get_by_job(name) == item
    assert load_job(settings.jobs_dir / name / "job.json").status == "needs_review"

    assert request_api(f"/jobs/{name}/rerun", {"stage": "transcribe", "skip_transcribe": True})[0] == 202
    assert worker_options(settings, name) == {"skip_transcribe": True, "scan": False, "force": False}
    finished(settings, name)
    assert request_api(f"/jobs/{name}/rerun", {"stage": "transcribe", "skip_transcribe": None})[0] == 202  # takes it back
    assert worker_options(settings, name)["skip_transcribe"] is False


# ----- queued commands -----

COMMANDS = [
    ("publish/package", "force"), ("segments/generate", "force"), ("metadata/generate", "force"),
    ("highlights/generate", "force"), ("subtitles/translate", "force"),
    ("project-export/generate", "force"), ("project-export/generate", "include_clips"),
]


@pytest.fixture
def finished_job(settings, tmp_path, request_api) -> str:
    name = name_of(request_api("/process", {"path": str(tmp_path / "source.mp4")})[1])
    finished(settings, name)
    (settings.jobs_dir / name / "cuts.json").write_text(json.dumps({"clips": [{"start": 0, "end": 4, "keep": True}]}), encoding="utf-8")
    return name


@pytest.mark.parametrize(("route", "name"), COMMANDS)
def test_a_command_with_an_invalid_switch_is_not_queued(settings, request_api, finished_job, route, name):
    queue = queue_repository_for(settings)
    item = queue.get_by_job(finished_job)
    for value in INVALID:
        status, body = request_api(f"/jobs/{finished_job}/{route}", {name: value})
        assert (status, body["error"]) == (400, f"{name} must be true, false or null")
    assert queue.get_by_job(finished_job) == item


@pytest.mark.parametrize(("route", "name"), COMMANDS)
@pytest.mark.parametrize("value", [True, False, None])
def test_a_command_with_a_valid_switch_is_queued_as_asked(settings, request_api, finished_job, route, name, value):
    status, body = request_api(f"/jobs/{finished_job}/{route}", {name: value})
    assert status == 202
    assert body["queue"]["payload"]["_command_payload"][name] is value


@pytest.mark.parametrize(("route", "name", "status"), [("highlights/cut", "force", 200), ("highlights/render", "force_cut", 202)])
def test_a_highlight_cut_with_an_invalid_switch_is_not_made(settings, request_api, finished_job, route, name, status):
    for value in INVALID:
        answer, body = request_api(f"/jobs/{finished_job}/{route}", {name: value})
        assert (answer, body["error"]) == (400, f"{name} must be true, false or null")
    assert not (settings.jobs_dir / finished_job / "highlight_cut.json").exists()
    assert request_api(f"/jobs/{finished_job}/{route}", {name: False})[0] == status


# ----- tool install -----

@pytest.fixture
def installer(settings, monkeypatch) -> list[list[str]]:
    started: list[list[str]] = []
    monkeypatch.setattr(api_routes_system, "run_tools_install", lambda settings, command: started.append(command))
    monkeypatch.setattr(api_routes_system, "trusted_windows_powershell", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    (Path(settings.root) / "tools").mkdir(parents=True, exist_ok=True)
    (Path(settings.root) / "tools" / "install_desktop_tools.ps1").write_text("# never run in a test\n", encoding="utf-8")
    before = tools_install_snapshot()["status"]
    yield started
    set_tools_install_state(status=before)


def test_the_tool_install_refuses_an_invalid_switch(request_api, installer):
    for name in ("force", "install_ffmpeg"):
        for value in INVALID:
            status, body = request_api("/health/install-tools", {"install_ffmpeg": True, name: value})
            assert (status, body["error"]) == (400, f"{name} must be true, false or null")
    assert installer == []
    assert request_api("/health/install-tools", {"install_ffmpeg": True, "force": True})[0] == 403
    assert installer == []
    assert request_api("/health/install-tools", {"install_ffmpeg": True, "force": False})[0] == 202
    for _ in range(100):
        if installer:
            break
        threading.Event().wait(0.02)
    assert installer and "-Force" not in installer[0]
    assert installer[0][0] == r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
