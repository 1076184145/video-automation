"""Corrupt metadata must not block unrelated jobs or change source reuse."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path

import pytest

from video_automation.api import create_server
from video_automation.jobs import create_job, list_jobs, load_job


@pytest.fixture
def request_job(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def request(source=None):
        client = AuthenticatedConnection(server, timeout=10)
        try:
            if source is None:
                client.request("GET", "/jobs")
            else:
                client.request("POST", "/process", json.dumps({"path": str(source)}),
                               {"Content-Type": "application/json"})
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


def write_job(settings, source, name="zz-corrupt", **fields):
    path = settings.jobs_dir / name / "job.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"source_path": str(source.resolve()), "status": "needs_review", **fields}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_list_invalid_version(settings, tmp_path, request_job):
    write_job(settings, tmp_path / "a.mp4", state_version="abc")
    write_job(settings, tmp_path / "b.mp4", "healthy", state_version="7")
    status, jobs = request_job()
    assert status == 200
    assert {Path(j["job_dir"]).name: j["state_version"] for j in jobs} == {"zz-corrupt": 0, "healthy": 7}


def test_process_same_source(settings, tmp_path, request_job):
    source = tmp_path / "a.mp4"
    source.touch()
    path = write_job(settings, source, state_version="abc")
    before = path.read_bytes()
    status, job = request_job(source)
    assert status == 200, job
    assert Path(job["job_dir"]) == path.parent
    assert job["state_version"] == 0 and job["status"] == "needs_review"
    assert path.read_bytes() == before


def test_process_other_source(settings, tmp_path, request_job):
    write_job(settings, tmp_path / "a.mp4", state_version="abc")
    other = tmp_path / "b.mp4"
    other.touch()
    status, job = request_job(other)
    assert status == 202 and job["status"] == "queued"


def test_list_mixed_dates(settings, tmp_path, request_job):
    write_job(settings, tmp_path / "a.mp4", updated_at=123, created_at="2024-01-01")
    write_job(settings, tmp_path / "b.mp4", "healthy", updated_at="2025-01-01")
    status, jobs = request_job()
    assert status == 200
    assert [job["updated_at"] for job in jobs] == ["2025-01-01", "2024-01-01"]


@pytest.mark.parametrize("version", ["abc", [1], {"bad": 1}, float("inf"), None])
def test_read_and_reuse_agree(settings, tmp_path, version):
    source = tmp_path / "same.mp4"
    path = write_job(settings, source, state_version=version, updated_at=123, created_at=456)
    for job in (load_job(path), create_job(settings, source), list_jobs(settings)[0]):
        assert job.job_dir == path.parent
        assert job.state_version == 0
        assert isinstance(job.updated_at, str) and isinstance(job.created_at, str)
