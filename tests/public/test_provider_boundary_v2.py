"""Round-two provider boundary checks: isolated test state and fake transports only."""
from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import socket
import stat
from types import SimpleNamespace
from urllib.request import Request

import pytest

from video_automation import ai_request_limits, api_routes_system, covers, health, llm_tools, local_ai, plans
from video_automation.api_settings import restrict_web_provider_route_updates
from video_automation.provider_errors import ProviderRequestError
from video_automation.providers import bilibili


@pytest.mark.parametrize("updates", [
    {"COVER_BASE_URL": "https://other.invalid/v1"},
    {"COVER_BASE_URL": "https://other.invalid/v1", "COVER_API_KEY": "synthetic-new"},
    {"COVER_PROVIDER": "google"},
    {"GOOGLE_BASE_URL": "https://other.invalid/v1", "GOOGLE_API_KEY": "synthetic-new"},
    {"LLM_OPENAI_BASE_URL": "https://other.invalid/v1"},
])
def test_credential_origin_change_refuses_before_any_write(settings, updates):
    old = replace(settings, cover_provider="openai", cover_api_key="synthetic-cover",
                  google_api_key="synthetic-google", openai_api_key="synthetic-openai")
    with pytest.raises(ValueError, match="separate successful clear") as raised:
        restrict_web_provider_route_updates(old, updates)
    assert "synthetic-" not in str(raised.value)


def test_http_settings_handler_does_not_write_on_unsafe_origin(settings, monkeypatch):
    old = replace(settings, cover_provider="openai", cover_api_key="synthetic-cover")
    sent = []
    writes = []
    fake = SimpleNamespace(api_context=SimpleNamespace(settings=old),
                           _json=lambda payload, status=200: sent.append((status, payload)))
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", lambda *a, **k: writes.append(a))
    api_routes_system.SystemRoutes._apply_validated_settings(
        fake, {"COVER_BASE_URL": "https://other.invalid/v1", "COVER_API_KEY": "synthetic-new"},
    )
    assert sent[0][0] == 400
    assert writes == []
    assert fake.api_context.settings == old


def test_cover_three_step_route_rebind_and_official_fallback(settings):
    current = replace(settings, cover_provider="openai", cover_api_key="synthetic-cover", openai_api_key="synthetic-text")
    same = {"COVER_BASE_URL": "https://api.openai.com:443/another", "COVER_API_KEY": "synthetic-new"}
    assert restrict_web_provider_route_updates(current, same) == same
    assert restrict_web_provider_route_updates(current, {"COVER_API_KEY": ""}) == {"COVER_API_KEY": ""}
    cleared = replace(current, cover_api_key="")
    route = {"COVER_BASE_URL": "https://gateway.invalid/v1"}
    assert restrict_web_provider_route_updates(cleared, route) == route
    moved = replace(cleared, cover_base_url=route["COVER_BASE_URL"])
    assert moved.cover_api_key_for_provider() == ""
    assert restrict_web_provider_route_updates(moved, {"COVER_API_KEY": "synthetic-gateway"})
    dedicated = replace(moved, cover_api_key="synthetic-gateway")
    assert dedicated.cover_api_key_for_provider() == "synthetic-gateway"
    assert cleared.cover_api_key_for_provider() == "synthetic-text"
    assert replace(cleared, llm_openai_base_url="https://gateway.invalid/v1").cover_api_key_for_provider() == ""
    google = replace(cleared, cover_provider="google", google_api_key="synthetic-google")
    assert google.cover_api_key_for_provider() == "synthetic-google"
    assert replace(google, google_base_url="https://other.invalid/v1").cover_api_key_for_provider() == ""


@pytest.mark.parametrize("model", ["../secret", "foo/bar", "foo?token=secret", "foo%2Fbar", "."])
def test_google_model_is_single_component(model):
    with pytest.raises(ValueError, match="single model"):
        llm_tools._google_model_url("https://provider.invalid/v1", model)


def test_valid_google_model_and_auto_token_fields(settings, monkeypatch):
    assert llm_tools._google_model_url("https://provider.invalid/v1", "models/gemini-2.5-flash") == (
        "https://provider.invalid/v1/models/gemini-2.5-flash:generateContent"
    )
    sent = []
    monkeypatch.setattr(llm_tools, "open_provider_url", lambda request, timeout: (
        sent.append(json.loads(request.data)) or BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
    ))
    ready = replace(settings, openai_api_key="synthetic", llm_model="stub")
    for host, field in [("api.openai.com", "max_completion_tokens"), ("gateway.invalid", "max_tokens")]:
        value = replace(ready, llm_openai_base_url=f"https://{host}/v1")
        assert llm_tools._request_compatible_text(value, system="s", user="u", schema={}, schema_name="test") == "{}"
        assert sent[-1][field] == 16384


def _public_resolver(host, port, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]


def test_cover_https_redirect_to_http_is_refused_before_second_connection():
    opened = []
    class Response(BytesIO):
        status = 302
        headers = {"Location": "http://cdn.invalid/private"}
    class Connection:
        def request(self, method, target, headers):
            pass
        def getresponse(self):
            return Response(b"")
        def close(self):
            pass
    def connect(parsed, address, timeout):
        opened.append((parsed.scheme, parsed.hostname, address))
        return Connection()
    with pytest.raises(RuntimeError, match="HTTPS"):
        covers._fetch_remote_image("https://cdn.invalid/image", resolve=_public_resolver, connection_factory=connect)
    assert opened == [("https", "cdn.invalid", "8.8.8.8")]
    with pytest.raises(RuntimeError, match="HTTPS"):
        covers._fetch_remote_image("http://cdn.invalid/image", resolve=_public_resolver, connection_factory=connect)
    assert len(opened) == 1


def test_bilibili_external_upload_pinned_and_no_bearer(monkeypatch):
    endpoints = {name: "/" + name for name in bilibili.BilibiliHttpTransport.REQUIRED_ENDPOINTS}
    with pytest.raises(ValueError, match="HTTPS"):
        bilibili.BilibiliHttpTransport("http://gateway.invalid", endpoints)
    called = []
    class Response(BytesIO):
        status = 200
    class Connection:
        def __init__(self, hostname, port, address, timeout):
            called.append((hostname, port, address))
        def request(self, method, target, *, body, headers):
            called.append((method, target, body, headers))
        def getresponse(self):
            return Response(b'{"next_offset": 3}')
        def close(self):
            pass
    monkeypatch.setattr(bilibili, "_PinnedUploadConnection", Connection)
    transport = bilibili.BilibiliHttpTransport("https://gateway.invalid", endpoints, resolve=_public_resolver)
    offset = transport.upload_chunk("synthetic-token", {"upload_url": "https://cdn.invalid/put?sig=synthetic"}, b"abc", 0, 3)
    assert offset == 3
    assert called[0] == ("cdn.invalid", 443, "8.8.8.8")
    assert called[1][0:3] == ("PUT", "/put?sig=synthetic", b"abc")
    assert "Authorization" not in called[1][3]


def test_local_llm_oversize_before_startup(settings, monkeypatch):
    model = settings.root / "synthetic.gguf"
    model.write_bytes(b"never loaded")
    values = replace(settings, local_llm_model_path=model)
    monkeypatch.setattr(local_ai, "MAX_TEXT_REQUEST_BYTES", 1024)
    launched = []
    monkeypatch.setattr(local_ai, "ensure_local_llm_server", lambda _: launched.append(1))
    with pytest.raises(ProviderRequestError, match="request body exceeds"):
        local_ai.call_local_structured_llm(values, system="s", user="x"*1024, schema={}, schema_name="test")
    assert launched == []


def test_quota_state_reparse_point_is_refused_before_dispatch(settings, monkeypatch):
    runtime = settings.root / "processing"
    runtime.mkdir()
    real_lstat = Path.lstat
    def lstat(path, *a, **k):
        if path == runtime:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return real_lstat(path, *a, **k)
    monkeypatch.setattr(Path, "lstat", lstat)
    sent = []
    request = Request("https://provider.invalid/v1", data=b"{}")
    with pytest.raises(ProviderRequestError, match="state is unavailable"):
        with ai_request_limits.open_limited_ai_url(settings, request, timeout=1, opener=lambda *a, **k: sent.append(a)):
            pytest.fail("must not reach response")
    assert sent == []
    assert not (runtime / ".ai-request-limits").exists()


def test_webhook_plan_rewrites_legacy_url_and_health_reports_only_configured(settings):
    secret = "https://example.invalid/webhook/synthetic-secret"
    ready = replace(settings, webhook_url=secret)
    folder = settings.root / "job"
    folder.mkdir()
    plan_file = folder / "webhook_plan.json"
    plan_file.write_text(json.dumps({"status": "ready", "url": secret}), encoding="utf-8")
    output = plans.generate_webhook_plan(ready, folder)
    assert output["webhook_configured"] is True and output["redacted"] is True
    assert secret not in plan_file.read_text(encoding="utf-8")
    payload = health.health_payload(ready)
    assert payload["settings"]["exports"]["webhook_configured"] is True
    assert secret not in json.dumps(payload)



@pytest.mark.parametrize("hide_names", [True, False])
def test_diagnostics_scrubs_launch_fragment_and_standalone_token(hide_names):
    from video_automation.diagnostics import redact
    synthetic = "TEST-" + "Abc_" * 9 + "zz"
    assert len(synthetic) == 43
    for value in (f"http://127.0.0.1:8765/#launch={synthetic}", synthetic,
                  "launch fragment http://127.0.0.1:8765/#launch=fake-one-use"):
        text = redact(value, hide_names=hide_names)
        assert synthetic not in text and "fake-one-use" not in text
        assert "[REDACTED]" in text


def test_diagnostics_does_not_read_job_alias_or_log_reparse(settings, monkeypatch):
    from video_automation import diagnostics
    root = settings.jobs_dir
    root.mkdir(parents=True)
    alias = root / "alias-job"
    alias.mkdir()
    (alias / "job.json").write_text('{"source_path":"synthetic-private.mp4"}')
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    bad_log = settings.logs_dir / "worker.log"
    bad_log.write_text("synthetic private")
    real_lstat = Path.lstat
    real_read = Path.read_text
    def lstat(path, *a, **k):
        if path == alias:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        if path == bad_log:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        return real_lstat(path, *a, **k)
    def read(path, *a, **kw):
        assert path not in {alias / "job.json", bad_log}, "must not read through reparse point"
        return real_read(path, *a, **kw)
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(Path, "read_text", read)
    assert diagnostics.known_names(settings) == []
    assert diagnostics.log_sources(settings, "") == []
