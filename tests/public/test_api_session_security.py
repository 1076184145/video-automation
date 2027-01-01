"""Real isolated loopback checks for the shared request boundary (no provider calls)."""
import json
import threading
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote

import pytest

from video_automation.api import create_server
from video_automation.api_security import (
    SESSION_TOKEN_ENV,
    UnsafeAPIBindingError,
    browser_launch_url,
    new_session_token,
)


@pytest.fixture
def live(settings, make_job):
    job = make_job(status="done")
    (job.job_dir / "sample.mp4").write_bytes(b"fixture")
    (job.job_dir / "字幕.srt").write_text("fixture", encoding="utf-8")
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, job.job_dir.name
    server.shutdown()
    server.server_close()
    thread.join()


def request(server, path, method="GET", token=None, headers=None, body=None):
    connection = HTTPConnection(*server.server_address, timeout=3)
    try:
        headers = dict(headers or {})
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        connection.request(method, path, body, headers)
        result = connection.getresponse()
        if path.startswith("/events") and result.status == 200:
            return result.status, dict(result.getheaders()), result.readline()
        return result.status, dict(result.getheaders()), result.read()
    finally:
        connection.close()


@pytest.mark.parametrize("method,path", [
    ("GET", "/jobs"), ("GET", "/health"), ("GET", "/recordings"),
    ("GET", "/api/v1/projects"), ("GET", "/api/diagnostics"),
    ("GET", "/auth/session"), ("GET", "/events"),
    ("POST", "/settings"), ("POST", "/process"), ("POST", "/recordings/upload"),
    ("DELETE", "/jobs/unknown"), ("POST", "/api/v1/queue/pause"),
])
def test_api_requires_auth_before_dispatch(live, method, path):
    server, _ = live
    assert request(server, path, method=method)[0] == 401
    assert request(server, path, method=method, token="A" * 43)[0] == 401


def test_origin_host_and_cross_site_requests_remain_rejected(live):
    server, _ = live
    token = server.session_token
    assert request(server, "/jobs", token=token, headers={"Host": "rebinding.example.invalid"})[0] == 421
    for origin in ("null", "", "https://other.example.invalid"):
        assert request(server, "/jobs", token=token, headers={"Origin": origin})[0] == 403
    assert request(server, "/jobs", token=token, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert request(server, "/jobs", token=token, headers={"Origin": f"http://127.0.0.1:{server.server_port}"})[0] == 200


def test_scope_of_media_token_and_no_cache(live):
    server, job = live
    token = server.session_token
    status, headers, body = request(server, "/auth/session", token=token)
    assert status == 200 and headers["Cache-Control"] == "no-store" and headers["Referrer-Policy"] == "no-referrer"
    session = json.loads(body)
    events = session["event_token"]
    assert "media_token" not in session
    file_status, _, file_data = request(server, f"/auth/file?job={quote(job)}&file=sample.mp4", token=token)
    assert file_status == 200
    media = json.loads(file_data)["media_token"]
    assert media != token
    path = f"/jobs/{quote(job)}/files/sample.mp4"
    assert request(server, path)[0] == 401
    assert request(server, path + "?media_token=" + token)[0] == 401
    assert request(server, "/jobs?media_token=" + media)[0] == 401
    assert request(server, f"/jobs/{quote(job)}/files/job.json?media_token=" + media)[0] == 401
    assert request(server, "/jobs/other/files/sample.mp4?media_token=" + media)[0] == 401
    assert request(server, f"/auth/file?job={quote(job)}&file=job.json&media_token=" + media)[0] == 401
    assert request(server, f"/auth/file?job={quote(job)}&file=../other", token=token)[0] == 400
    assert request(server, "/settings?media_token=" + media, method="POST")[0] == 401
    assert request(server, path + "?media_token=" + media + "&media_token=" + media)[0] == 401
    assert request(server, path + "?media_token=" + media, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    status, headers, body = request(server, path + "?media_token=" + media, headers={"Range": "bytes=1-3"})
    assert (status, body) == (206, b"ixt")
    assert headers["Cache-Control"] == "no-store"
    assert request(server, "/events?media_token=" + media)[0] == 401
    assert request(server, path + "?media_token=" + events)[0] == 401
    assert request(server, "/events?media_token=" + events)[0] == 200


def test_generated_token_and_safe_fragment(monkeypatch):
    monkeypatch.delenv(SESSION_TOKEN_ENV, raising=False)
    token = new_session_token()
    assert len(token) == 43 and token != new_session_token()
    link = browser_launch_url("http://127.0.0.1:8765/", token, "/#/health")
    assert link.startswith("http://127.0.0.1:8765/#auth=") and "next=%2F%23%2Fhealth" in link
    monkeypatch.setenv(SESSION_TOKEN_ENV, "short")
    with pytest.raises(UnsafeAPIBindingError):
        new_session_token()


def test_public_static_only_and_no_wildcard(live, settings):
    server, _ = live
    root = Path(settings.root) / "web"
    (root / "js").mkdir(parents=True)
    (root / "index.html").write_text("<html>public shell</html>")
    (root / "js" / "app.js").write_text("export {};")
    (root / "js" / "private.json").write_text("{}")
    assert request(server, "/")[0] == 200
    assert request(server, "/static/js/app.js")[0] == 200
    assert request(server, "/static/js/private.json")[0] == 401


def test_stream_expiry_and_scope():
    from video_automation.api_security import stream_capability, stream_capability_matches
    key = b"synthetic-test-key"
    token, expires = stream_capability(key, "job_file", now=100)
    assert expires == 1900
    assert stream_capability_matches(key, "job_file", token, now=1899)
    assert not stream_capability_matches(key, "job_file", token, now=1900)
    assert not stream_capability_matches(key, "events", token, now=100)
    assert not stream_capability_matches(key, "job_file", token + "A", now=100)


def test_exact_unicode_download_capability(live):
    server, job = live
    filename = "字幕.srt"
    status, _, data = request(server, f"/auth/file?job={quote(job)}&file={quote(filename)}", token=server.session_token)
    assert status == 200
    token = json.loads(data)["media_token"]
    status, headers, data = request(server, f"/jobs/{quote(job)}/files/{quote(filename)}?media_token={token}&download=1")
    assert status == 200 and data == b"fixture"
    assert "filename*=UTF-8''" in headers["Content-Disposition"] and quote(filename) in headers["Content-Disposition"]


def test_desktop_launch_passes_secret_only_via_fragment(monkeypatch, settings, capsys):
    import desktop_app
    from types import SimpleNamespace

    seen = []
    secret = new_session_token()
    server = SimpleNamespace(session_token=secret, server_port=43210)
    monkeypatch.setattr(desktop_app.Settings, "load", lambda: settings)
    monkeypatch.setattr(desktop_app, "bootstrap_dirs", lambda _settings: None)
    monkeypatch.setattr(desktop_app, "health_payload", lambda _settings: {"checks": []})
    monkeypatch.setattr(desktop_app, "_start_server", lambda _settings: (server, True))
    monkeypatch.setattr(desktop_app, "_open_window", lambda url, _server: seen.append(url))
    monkeypatch.setattr(desktop_app, "_stop_server", lambda _server: None)
    assert desktop_app.main() == 0
    assert len(seen) == 1 and "#auth=" + secret in seen[0] and "?auth=" not in seen[0]
    assert secret not in capsys.readouterr().out


def test_remote_binding_default_refused(settings):
    from video_automation.api_security import require_safe_api_binding
    with pytest.raises(UnsafeAPIBindingError):
        require_safe_api_binding(replace(settings, api_host="0.0.0.0", api_allow_remote=False))


def test_mcp_authenticated_read_only_client(monkeypatch, live):
    from video_automation.mcp_server import _get_json
    server, _ = live
    monkeypatch.setenv(SESSION_TOKEN_ENV, server.session_token)
    assert isinstance(_get_json(server.server_port, "/jobs"), list)
    monkeypatch.delenv(SESSION_TOKEN_ENV, raising=False)
    with pytest.raises(ValueError, match="private local API"):
        _get_json(server.server_port, "/jobs")


def test_actual_port_survives_settings_reload(live, settings, monkeypatch):
    server, _ = live
    ctx = server.RequestHandlerClass.api_context
    source_port = server.server_port
    assert source_port != 0
    ctx.replace_settings(replace(settings, api_port=0, api_host="0.0.0.0", api_allow_remote=True,
                                 api_allowed_origins=("https://untrusted.example",)))
    assert ctx.settings.api_port == source_port and ctx.settings.api_host == "127.0.0.1"
    assert ctx.settings.api_allow_remote is False
    assert request(server, "/health", token=server.session_token,
                   headers={"Origin": f"http://127.0.0.1:{source_port}"})[0] == 200
    assert request(server, "/health", token=server.session_token,
                   headers={"Origin": "https://untrusted.example"})[0] == 403


def test_remote_host_allowlist_and_secure_origin(settings):
    from video_automation.api_security import allowed_request_host
    from video_automation.api_context import allowed_api_origins
    settings = replace(settings, api_host="0.0.0.0", api_port=8787, api_allow_remote=True,
                       api_allowed_origins=("https://app.example", "http://bad.example"))
    allowed = allowed_api_origins(settings)
    assert "https://app.example" in allowed and "http://bad.example" not in allowed
    def check(host):
        return allowed_request_host([host], bound_host=settings.api_host, bound_port=settings.api_port,
                                    allow_remote=True, allowed_origins=settings.api_allowed_origins)
    assert check("app.example") and check("127.0.0.1:8787")
    assert not check("evil.example:8787") and not check("bad.example")
    assert not check("app.example:80")


def test_local_diagnostics_reject_proxy_headers(live):
    server, _ = live
    for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP", "X-Forwarded-Host", "X-Forwarded-Proto"):
        assert request(server, "/api/diagnostics", token=server.session_token, headers={header: "127.0.0.1"})[0] == 403


def test_browser_launch_ticket_single_use_and_expiration(live, monkeypatch):
    server, _ = live
    import video_automation.api as api
    ticket = server.new_launch_ticket()
    assert ticket != server.session_token and len(ticket) == 43
    headers = {"Authorization": "Launch " + ticket}
    assert request(server, "/auth/launch", method="POST", headers={**headers, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert request(server, "/auth/launch", method="POST", headers={**headers, "X-Forwarded-For": "127.0.0.1"})[0] == 403
    assert request(server, "/health", token=ticket)[0] == 401
    status, response_headers, body = request(server, "/auth/launch", method="POST", headers=headers)
    assert status == 200 and json.loads(body)["session_token"] == server.session_token
    assert response_headers["Cache-Control"] == "no-store"
    assert request(server, "/auth/launch", method="POST", headers=headers)[0] == 401
    another = server.new_launch_ticket()
    now = api.time.monotonic()
    monkeypatch.setattr(api.time, "monotonic", lambda: now + 61)
    assert request(server, "/auth/launch", method="POST", headers={"Authorization": "Launch " + another})[0] == 401


def test_real_settings_and_migration_keep_bound_origin(live, monkeypatch):
    server, _ = live
    ctx = server.RequestHandlerClass.api_context
    settings = ctx.settings
    monkeypatch.setattr("video_automation.api_routes_system.Settings.load", lambda: replace(settings, api_port=0))
    monkeypatch.setattr("video_automation.api_routes_system.migrate_legacy_secrets", lambda _root: [])
    origin = f"http://127.0.0.1:{server.server_port}"
    headers = {"Origin": origin, "Content-Type": "application/json"}
    status, _, _ = request(server, "/settings", method="POST", token=server.session_token, headers=headers,
                           body=json.dumps({"env": {"WHISPER_LANGUAGE": "zh"}}))
    assert status == 200 and ctx.settings.api_port == server.server_port
    status, _, _ = request(server, "/settings/migrate-secrets", method="POST", token=server.session_token, headers=headers, body="{}")
    assert status == 200 and ctx.settings.api_port == server.server_port
    assert request(server, "/health", token=server.session_token, headers={"Origin": origin})[0] == 200


def test_publish_attempt_list_has_exact_existing_package_grant(live, monkeypatch):
    server, job = live
    job_dir = server.RequestHandlerClass.api_context.settings.jobs_dir / job
    (job_dir / "publish_package.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("video_automation.api_routes_base.dispatch_library_request",
                        lambda *_: (200, {"items":[{"job_name":job},{"job_name":job},{"job_name":"missing"}]}))
    status, _, body = request(server, "/api/v1/publish-attempts", token=server.session_token)
    assert status == 200
    grants = json.loads(body)["file_access"]
    assert len(grants) == 1 and grants[0]["job"] == job and grants[0]["file"] == "publish_package.json"
    token = grants[0]["access_token"]
    assert request(server, f"/jobs/{job}/files/publish_package.json?media_token={token}")[0] == 200
    assert request(server, f"/jobs/{job}/files/job.json?media_token={token}")[0] == 401


def test_origin_canonical_default_ports_and_invalid_authority():
    from video_automation.api_context import normalize_origin
    assert normalize_origin("https://app.example:443") == "https://app.example"
    assert normalize_origin("http://[::1]:80") == "http://[::1]"
    assert normalize_origin("https://app.example:8443") == "https://app.example:8443"
    for raw in ("https://user@app.example", "http://[bad", "https://app.example:99999", "https://app.example/path"):
        assert normalize_origin(raw) == ""


def test_fallback_browser_process_command_never_receives_admin_secret(monkeypatch):
    import desktop_app
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    admin, one_use = new_session_token(), new_session_token()
    seen = []
    server = SimpleNamespace(new_launch_ticket=lambda: one_use)
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda url: seen.append(url))
    def stop_wait(_seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(desktop_app.time, "sleep", stop_wait)
    monkeypatch.setattr(desktop_app, "_stop_server", lambda _server: None)
    desktop_app._open_browser(browser_launch_url("http://127.0.0.1:12345", admin, "/#/health"), server)
    assert len(seen) == 1 and admin not in seen[0]
    assert parse_qs(urlsplit(seen[0]).fragment) == {"launch":[one_use], "next":["/#/health"]}


def test_health_reports_actual_bound_port_and_authenticated_server_clock(live, monkeypatch):
    import time
    server, job = live
    settings = server.RequestHandlerClass.api_context.settings
    monkeypatch.setattr("video_automation.config.Settings.load", lambda: replace(settings, api_port=0))
    status, _, body = request(server, "/health", token=server.session_token)
    assert status == 200 and json.loads(body)["settings"]["api"]["port"] == server.server_port
    for route in ("/auth/session", f"/auth/file?job={job}&file=sample.mp4"):
        status, _, body = request(server, route, token=server.session_token)
        parsed = json.loads(body)
        assert status == 200 and abs(parsed["server_time"] - time.time()) < 3
        assert parsed["media_expires_at"] > parsed["server_time"]
