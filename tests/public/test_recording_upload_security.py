"""Upload requests must not consume unbounded in-flight space or overwrite another recording."""
from __future__ import annotations

import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.message import Message
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace

import pytest

from video_automation import api_routes_system, api_system
from video_automation.api import create_server
from video_automation.api_routes_system import SystemRoutes
from video_automation.api_system import RecordingUploadError, reserve_recording_upload


class Connection:
    def __init__(self):
        self.timeout = None

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value


class UploadHandler(SystemRoutes):
    def __init__(self, settings, payload, *, declared_length=None, rfile=None):
        self.api_context = SimpleNamespace(settings=settings)
        self.connection = Connection()
        self.rfile = rfile if rfile is not None else io.BytesIO(payload)
        self.headers = Message()
        self.headers["Content-Length"] = str(len(payload) if declared_length is None else declared_length)
        self.result = None

    def _json(self, payload, status=200):
        self.result = (status, payload)

    def upload(self, filename="sample.mp4", *, screen_capture=False):
        self._route_upload_recording(None, f"filename={filename}&screen_capture={int(screen_capture)}")
        return self.result


class SynchronizedBody(io.BytesIO):
    def __init__(self, data, barrier):
        super().__init__(data)
        self.barrier = barrier

    def read1(self, length):
        self.barrier.wait(timeout=5)
        return super().read1(length)


def test_two_simultaneous_same_name_uploads_never_overwrite(settings):
    barrier = Barrier(2)
    payloads = (b"first recording", b"second recording")
    requests = [UploadHandler(settings, p, rfile=SynchronizedBody(p, barrier)) for p in payloads]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda handler: handler.upload(), requests))
    assert [status for status, _ in results] == [201, 201]
    assert {response["name"] for _, response in results} == {"sample.mp4", "sample-1.mp4"}
    assert {Path(response["path"]).read_bytes() for _, response in results} == set(payloads)
    assert not list(settings.input_recordings_dir.glob("*.uploading"))


def test_existing_recording_untouched_and_success_names_match_files(settings):
    settings.input_recordings_dir.mkdir(parents=True)
    existing = settings.input_recordings_dir / "sample.mp4"
    existing.write_bytes(b"keep me")
    status, response = UploadHandler(settings, b"new").upload()
    assert status == 201 and response["relative_path"] == "sample-1.mp4"
    assert Path(response["path"]).read_bytes() == b"new"
    assert existing.read_bytes() == b"keep me"
    assert not list(settings.input_recordings_dir.glob("*.uploading"))


class NewFileDuringUpload(io.BytesIO):
    def __init__(self, root):
        super().__init__(b"upload")
        self.root = root

    def read1(self, length):
        # A process other than this request creates the initially selected
        # destination after validation. Final publication still must not clobber it.
        (self.root / "sample.mp4").write_bytes(b"independent")
        return super().read1(length)


def test_target_appearing_during_upload_is_never_replaced(settings):
    request = UploadHandler(settings, b"upload", rfile=NewFileDuringUpload(settings.input_recordings_dir))
    status, response = request.upload()
    assert status == 201 and response["relative_path"] == "sample-1.mp4"
    assert (settings.input_recordings_dir / "sample.mp4").read_bytes() == b"independent"
    assert Path(response["path"]).read_bytes() == b"upload"


def test_upload_disk_capacity_considers_existing_reservations(settings, monkeypatch):
    settings = replace(settings, min_free_disk_bytes=100)
    monkeypatch.setattr(api_system.shutil, "disk_usage", lambda _: SimpleNamespace(free=250))
    root = settings.input_recordings_dir
    with reserve_recording_upload(settings, root, 100, False):
        status, _ = UploadHandler(settings, b"", declared_length=60).upload()
        assert status == 507
        assert not list(root.iterdir())
    # Refusal releases the slot and reservation; the next upload can proceed.
    assert UploadHandler(settings, b"x").upload()[0] == 201


def test_upload_slots_bound_concurrent_work(settings):
    root = settings.input_recordings_dir
    with reserve_recording_upload(settings, root, 1, False):
        with reserve_recording_upload(settings, root, 1, False):
            assert UploadHandler(settings, b"x").upload()[0] == 429
    assert UploadHandler(settings, b"x").upload()[0] == 201


@pytest.mark.parametrize("filename", ["sample.txt", "NUL.mp4", "CONIN$.webm", "COM1.mp4", "LPT1.avi"])
def test_rejects_non_media_and_device_names_before_writing(settings, filename):
    assert UploadHandler(settings, b"x").upload(filename)[0] == 400
    assert not settings.input_recordings_dir.exists()


def test_rejects_ambiguous_framing_and_limit_before_writing(settings):
    settings = replace(settings, recording_upload_max_bytes=4)
    handler = UploadHandler(settings, b"x")
    handler.headers["Content-Length"] = "2"
    assert handler.upload()[0] == 400
    handler = UploadHandler(settings, b"x")
    handler.headers["Transfer-Encoding"] = "chunked"
    assert handler.upload()[0] == 400
    assert UploadHandler(settings, b"", declared_length=5).upload()[0] == 413
    assert not settings.input_recordings_dir.exists()


class StalledBody:
    def read1(self, _length):
        raise TimeoutError("simulation")


def test_timeout_and_partial_upload_remove_staging_file(settings):
    request = UploadHandler(settings, b"x", rfile=StalledBody())
    assert request.upload()[0] == 408
    assert request.connection.timeout is None
    assert UploadHandler(settings, b"x", declared_length=2).upload()[0] == 400
    assert not list(settings.input_recordings_dir.iterdir())
    assert UploadHandler(settings, b"ok").upload()[0] == 201


def test_small_chunks_cannot_extend_absolute_deadline(settings, monkeypatch):
    request = UploadHandler(settings, b"ok")
    ticks = iter([0.0, 301.0])
    monkeypatch.setattr(api_routes_system.time, "monotonic", lambda: next(ticks))
    request.rfile = io.BytesIO(b"x")
    with pytest.raises(RecordingUploadError, match="timed out") as refusal:
        request._read_recording_upload(io.BytesIO(), 2)
    assert refusal.value.status == 408 and request.connection.timeout is None


def test_screen_capture_reserves_both_encodes_and_rejects_size_limit(settings, monkeypatch):
    settings = replace(settings, min_free_disk_bytes=100, recording_upload_max_bytes=2000)
    monkeypatch.setattr(api_system.shutil, "disk_usage", lambda _: SimpleNamespace(free=5000))
    root = settings.input_recordings_dir
    with reserve_recording_upload(settings, root, 1000, True) as output_limit:
        assert output_limit == 1950
        with pytest.raises(RecordingUploadError) as refusal:
            with reserve_recording_upload(settings, root, 1, False):
                raise AssertionError("overcommitted")
        assert refusal.value.status == 507

    request = UploadHandler(settings, b"x")
    output = root / "normalized.uploading"
    output.write_bytes(b"x" * 2000)
    with pytest.raises(api_routes_system.ScreenCaptureError, match="size budget"):
        request._check_capture_output_limit(output, 2000)


def test_http_upload_legitimate_control(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection(*server.server_address, timeout=5)
    try:
        connection.request("POST", "/recordings/upload?filename=from-browser.mp4", b"local control", {
            "Content-Type": "application/octet-stream",
            "Authorization": f"Bearer {server.session_token}",
        })
        response = connection.getresponse()
        assert response.status == 201
        assert Path(json.loads(response.read())["path"]).read_bytes() == b"local control"
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join()
