"""Opaque job IDs and relative file paths are checked before filesystem probes.

No network paths are opened: invalid names are exercised with mocked filesystem
methods, including Windows-only forms on every CI platform.
"""
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener
from urllib.error import HTTPError
from unittest.mock import Mock
import threading

import pytest

from video_automation.api import create_server
from video_automation.api_routes_base import CoreHTTPRoutes
from video_automation import library_api
from video_automation.jobs import safe_job_dir, valid_job_name, valid_relative_file_path

BAD_IDS = [
    "", ".", "..", ".job.deleting-1", " ../other", "nested/job", r"nested\job", "../other",
    "/tmp/other", r"C:\other", "C:other", r"\other", r"\\example.invalid\share\job",
    r"\\?\C:\other", r"\\.\NUL", "name:stream", "NUL", "CON.txt", "COM1", "LPT².txt",
    "name.", "name ", "name\x00", "name\x1f", "%2Fetc", "%252e%252e",
]


def no_fs(*_args, **_kwargs):
    raise AssertionError("malformed path reached the filesystem")


@pytest.mark.parametrize("name", BAD_IDS)
def test_bad_id_is_rejected_before_any_resolve(name, monkeypatch):
    # PureWindowsPath alone is safe on Linux: it performs no IO.
    assert not valid_job_name(name)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", no_fs)
        patch.setattr(Path, "stat", no_fs)
        assert safe_job_dir(Path("/synthetic/jobs"), name) is None


@pytest.mark.parametrize("name", ["20261231-录屏-12345abcdef", "legacy_job", "Morning talk-01", "a.b"])
def test_valid_job_ids(settings, make_job, name):
    job = make_job(name=name)
    assert valid_job_name(name)
    assert safe_job_dir(settings.jobs_dir, name) == job.job_dir.resolve()


def test_alias_job_is_rejected_without_resolving_its_target(settings, make_job, monkeypatch):
    real = make_job(name="real-job").job_dir
    alias = real.with_name("alias-job")
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot make a synthetic symbolic link: {exc}")
    original = Path.resolve
    def verify_resolve(path, *args, **kwargs):
        if path == alias:
            no_fs()
        return original(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", verify_resolve)
        assert safe_job_dir(settings.jobs_dir, alias.name) is None


def test_windows_path_forms_are_unsafe_without_resolving():
    for name in (r"\\example.invalid\share\job", r"C:\outside", "C:outside", r"\outside"):
        path = PureWindowsPath(name)
        assert path.drive or path.root
        assert not valid_job_name(name)
        assert not valid_relative_file_path(name)
    assert valid_relative_file_path("project_exports/剪映/clip-001.mp4")


@pytest.mark.parametrize("name", [name for name in BAD_IDS if name])
def test_quality_rejects_id_before_repository_or_file_access(name, monkeypatch):
    settings = SimpleNamespace(jobs_dir=Path("/synthetic/jobs"))
    # Percent-escape once, as the browser does. The dispatcher decodes individual
    # route components, so an encoded slash cannot become a new route segment.
    with monkeypatch.context() as patch:
        patch.setattr(library_api, "repository_for", no_fs)
        patch.setattr(Path, "resolve", no_fs)
        patch.setattr(Path, "stat", no_fs)
        status, payload = library_api.dispatch_library_request(
            settings, "GET", f"/api/v1/jobs/{quote(name, safe='')}/quality"
        )
        assert status == 400
        assert payload["error"]["code"] == "validation_error"


@pytest.mark.parametrize("name", ["..", r"C:outside", r"\\example.invalid\share\job", "jobs/name", 42, None])
def test_publish_creation_validates_job_before_probing_paths(name, monkeypatch):
    settings = SimpleNamespace(jobs_dir=Path("/synthetic/jobs"))
    with monkeypatch.context() as patch:
        patch.setattr(library_api, "repository_for", lambda _: Mock())
        patch.setattr(library_api, "publish_repository_for", lambda _: Mock())
        patch.setattr(Path, "resolve", no_fs)
        patch.setattr(Path, "stat", no_fs)
        status, payload = library_api.dispatch_library_request(
            settings, "POST", "/api/v1/publish-attempts", {"job_id": name}
        )
        assert status == 400
        assert payload["error"]["code"] == "validation_error"


@pytest.mark.parametrize("name", ["../outside", "one/../outside", "/outside", "one//two", r"one\two", r"C:outside",
                                   r"\\example.invalid\share\x", "NUL.txt", "x:stream", "%2e%2e/outside"])
def test_file_and_static_path_reject_before_resolve(name, monkeypatch):
    routes = CoreHTTPRoutes()
    routes.api_context = SimpleNamespace(settings=SimpleNamespace(root=Path("/synthetic")))
    routes._json = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", no_fs)
        patch.setattr(Path, "stat", no_fs)
        assert routes._safe_job_file("valid-job", name) is None
        routes._json.assert_called_once_with({"error": "invalid file"}, status=400)
        routes._json.reset_mock()
        routes._send_static_file(name)
        routes._json.assert_called_once_with({"error": "invalid static path"}, status=400)


def test_valid_quality_and_nested_download_via_http(settings, make_job):
    job = make_job(name="20261231-录屏-f214aa", status="done")
    nested = job.job_dir / "project_exports" / "jianying"
    nested.mkdir(parents=True)
    (nested / "clip 001.mp4").write_bytes(b"synthetic exported bytes")
    outside = settings.jobs_dir.parent
    (outside / "job.json").write_text('{}')
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    def get(path):
        request = Request(f"http://127.0.0.1:{server.server_port}" + path,
                          headers={"Authorization": f"Bearer {server.session_token}"})
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()
    name = quote(job.job_dir.name, safe="")
    try:
        assert get(f"/api/v1/jobs/{name}/quality")[0] == 200
        assert get(f"/jobs/{name}/files/project_exports/jianying/clip%20001.mp4?download=1") == (
            200, b"synthetic exported bytes"
        )
        for form in ("..", "%2e%2e", "%2e%2e%2foutside", "%5C%5Cexample.invalid%5Cshare", "C%3Aoutside", "%252e%252e"):
            assert get(f"/api/v1/jobs/{form}/quality")[0] == 400
            assert get(f"/jobs/{form}/files/job.json")[0] == 400
        assert get(f"/api/v1/jobs/{name}%2Fquality/quality")[0] == 400
        assert get(f"/jobs/{name}/files/%2e%2e%2Fjob.json")[0] == 400
        assert get("/static/%5C%5Cexample.invalid%5Cshare")[0] == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
