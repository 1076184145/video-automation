"""Offline regression controls: mock provider transports; never use real API keys."""
from __future__ import annotations

import json
import traceback
from dataclasses import replace
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from video_automation import covers, llm_tools, local_ai, url_security
from video_automation.provider_errors import (
    MAX_PROVIDER_ERROR_BYTES,
    ProviderRequestError,
    provider_http_error,
    provider_network_error,
    read_provider_error,
    read_provider_json,
)


@pytest.mark.parametrize("url", [
    "http://example.invalid/v1", "http://localhost.example.invalid/", "http://10.0.0.1/",
    "ftp://localhost/", "https://user:pass@example.invalid/v1", "https://example.invalid:0/",
    "https://example.invalid/v1\n/more",
])
def test_unsafe_provider_url(url):
    with pytest.raises(ValueError):
        url_security.require_http_url(url)


@pytest.mark.parametrize("url", [
    "https://example.invalid/v1", "http://localhost:8766/v1",
    "http://127.0.0.1:8766/v1", "http://[::1]:8766/v1",
])
def test_safe_provider_url(url):
    assert url_security.require_http_url(url) == url


@pytest.mark.parametrize("target", [
    "https://other.invalid/v2", "http://provider.invalid/v2", "https://provider.invalid:444/v2",
    "https://user@provider.invalid/v2", "https://provider.invalid.evil.invalid/v2",
    "http://127.0.0.1/v2", "ftp://provider.invalid/v2",
])
def test_cross_origin_redirect_blocked_before_credentials_are_copied(target):
    request = Request("https://provider.invalid/v1", data=b"{}", method="POST", headers={
        "Authorization": "Bearer SYNTHETIC-BEARER", "X-Goog-Api-Key": "SYNTHETIC-GOOGLE",
    })
    response = BytesIO(b"")
    with pytest.raises(url_security.ProviderTransportError, match="same secure origin") as raised:
        url_security.SameOriginRedirectHandler().redirect_request(request, response, 302, "Found", {}, target)
    assert response.closed
    assert "SYNTHETIC" not in str(raised.value)
    assert target not in str(raised.value)


def test_same_origin_redirect_allows_expected_urllib_behavior():
    request = Request("https://provider.invalid/v1", data=b"{}", method="POST", headers={
        "Authorization": "Bearer SYNTHETIC", "X-Goog-Api-Key": "SYNTHETIC",
    })
    redirected = url_security.SameOriginRedirectHandler().redirect_request(
        request, BytesIO(b""), 302, "Found", {}, "https://provider.invalid:443/v2"
    )
    assert redirected.full_url.endswith("/v2")
    assert redirected.get_header("Authorization") == "Bearer SYNTHETIC"
    assert redirected.get_header("X-goog-api-key") == "SYNTHETIC"


def test_open_helper_protects_transport_and_loopback_proxy(monkeypatch):
    called = []
    class Opener:
        def open(self, request, timeout):
            called.append((request.full_url, timeout))
            return BytesIO(b"{}")
    def build(*handlers):
        assert any(isinstance(h, url_security.SameOriginRedirectHandler) for h in handlers)
        if len(called) == 0:
            assert any(isinstance(h, url_security.ProxyHandler) and not h.proxies for h in handlers)
        return Opener()
    monkeypatch.setattr(url_security, "build_opener", build)
    assert url_security.open_provider_url(Request("http://127.0.0.1:8766/v1"), timeout=2).read() == b"{}"
    assert url_security.open_provider_url(Request("https://provider.invalid/v1"), timeout=5).read() == b"{}"
    with pytest.raises(ValueError):
        url_security.open_provider_url(Request("http://provider.invalid/v1"), timeout=9)
    assert called == [("http://127.0.0.1:8766/v1", 2), ("https://provider.invalid/v1", 5)]


@pytest.mark.parametrize("status,body,native_code", [
    (401, {"error": {"message": "Invalid API key SYNTHETIC-KEY PRIVATE-TRANSCRIPT"}}, "credentials_invalid"),
    (429, {"error": {"code": "insufficient_quota", "message": "SYNTHETIC-KEY"}}, "quota_exhausted"),
    (429, {"message": "PRIVATE-TRANSCRIPT"}, "rate_limited"),
    (404, {"error": "unsupported model SYNTHETIC-KEY"}, "model_unavailable"),
    (500, {"error": "PRIVATE-TRANSCRIPT"}, "provider_error"),
])
def test_provider_errors_preserve_diagnostics_without_raw_body(status, body, native_code):
    failure = provider_http_error("Provider", "request", status, json.dumps(body))
    assert failure.code == native_code and failure.http_status == status
    assert not {"SYNTHETIC-KEY", "PRIVATE-TRANSCRIPT"} & set(str(failure).split())
    assert "SYNTHETIC-KEY" not in str(failure)
    assert "PRIVATE-TRANSCRIPT" not in str(failure)


def test_network_errors_no_raw_url():
    error = provider_network_error("Provider", "request", URLError("https://provider.invalid/?key=SYNTHETIC"))
    assert error.code == "network_error"
    assert "SYNTHETIC" not in str(error)
    assert "timed out" in str(provider_network_error("Provider", "request", TimeoutError("secret")))


def test_bounded_provider_reads():
    error = HTTPError("https://provider.invalid", 500, "Error", Message(), BytesIO(b"x" * (MAX_PROVIDER_ERROR_BYTES+10)))
    assert len(read_provider_error(error)) == MAX_PROVIDER_ERROR_BYTES
    assert error.fp.closed
    assert read_provider_json(BytesIO(b'{"ok": true}'), 50, "Provider", "request") == {"ok": True}
    with pytest.raises(ProviderRequestError, match="allowed size"):
        read_provider_json(BytesIO(b"x"*51), 50, "Provider", "request")
    with pytest.raises(ProviderRequestError, match="invalid JSON"):
        read_provider_json(BytesIO(b"PRIVATE-TRANSCRIPT"), 50, "Provider", "request")


@pytest.mark.parametrize("route", ["openai", "compatible", "google", "cover_openai", "cover_openrouter", "cover_google", "local"])
def test_each_ai_route_uses_protected_transport_and_hides_raw_http_error(settings, monkeypatch, route):
    ready = replace(
        settings, openai_api_key="SYNTHETIC-KEY", google_api_key="SYNTHETIC-KEY",
        cover_api_key="SYNTHETIC-KEY", llm_model="stub", cover_model="stub", cover_provider="openai",
    )
    called = []
    def fail(request, timeout):
        called.append(request)
        raise HTTPError(
            "https://provider.invalid/?key=SYNTHETIC-KEY", 401, "PRIVATE-TRANSCRIPT", Message(),
            BytesIO(b'{"error":{"message":"Invalid API key SYNTHETIC-KEY PRIVATE-TRANSCRIPT"}}'),
        )
    if route.startswith("cover"):
        monkeypatch.setattr(covers, "open_provider_url", fail)
        if route == "cover_openai":
            call = lambda: covers._openai_generate_images(ready, "synthetic prompt", 1, "1024x1024")
        elif route == "cover_openrouter":
            ready = replace(ready, cover_provider="openrouter", cover_base_url="https://openrouter.ai/api/v1")
            call = lambda: covers._openrouter_generate_images(ready, "synthetic prompt", 1, "1:1")
        else:
            ready = replace(ready, cover_provider="google")
            call = lambda: covers._google_generate_images(ready, "synthetic prompt", 1, "1:1")
    elif route == "local":
        model = settings.root / "synthetic-model.gguf"
        model.write_bytes(b"synthetic fixture, never loaded")
        ready = replace(ready, local_llm_model_path=model)
        monkeypatch.setattr(local_ai, "open_provider_url", fail)
        monkeypatch.setattr(local_ai, "ensure_local_llm_server", lambda _: None)
        call = lambda: local_ai.call_local_structured_llm(
            ready, system="s", user="u", schema={}, schema_name="test"
        )
    else:
        monkeypatch.setattr(llm_tools, "open_provider_url", fail)
        if route == "compatible":
            ready = replace(ready, llm_openai_base_url="https://provider.invalid/v1")
        if route == "google":
            call = lambda: llm_tools._request_google_text(ready, system="s", user="u", schema={})
        else:
            call = lambda: llm_tools._request_openai_text(ready, system="s", user="u", schema={}, schema_name="test")
    with pytest.raises(ProviderRequestError) as raised:
        call()
    assert len(called) == 1
    assert raised.value.code == "credentials_invalid"
    rendered = "".join(traceback.format_exception(raised.value))
    assert "SYNTHETIC-KEY" not in str(raised.value)
    assert "PRIVATE-TRANSCRIPT" not in rendered


@pytest.mark.parametrize("location,allowed", [
    ("/same-origin", True),
    ("https://other.invalid/cross-origin", False),
    ("http://provider.invalid/downgrade", False),
    ("//other.invalid/scheme-relative", False),
])
def test_actual_urllib_redirect_pipeline_with_in_memory_https_handler(monkeypatch, location, allowed):
    from urllib.request import HTTPSHandler, build_opener
    from urllib.response import addinfourl

    requests = []

    class InMemoryHTTPS(HTTPSHandler):
        def https_open(self, request):
            requests.append(request)
            headers = Message()
            first = len(requests) == 1
            if first:
                headers["Location"] = location
            response = addinfourl(BytesIO(b"{}"), headers, request.full_url, 302 if first else 200)
            response.msg = "Found" if first else "OK"
            return response

    # Supply a real urllib opener with the actual security handler, but an
    # in-memory HTTPS handler and disabled proxies: no socket can be opened.
    def safe_build(*handlers):
        return build_opener(url_security.ProxyHandler({}), InMemoryHTTPS(), *handlers)
    monkeypatch.setattr(url_security, "build_opener", safe_build)
    request = Request("https://provider.invalid/v1", data=b"{}", method="POST", headers={
        "Authorization": "Bearer SYNTHETIC", "X-Goog-Api-Key": "SYNTHETIC",
    })
    if allowed:
        with url_security.open_provider_url(request, timeout=5) as response:
            assert response.read() == b"{}"
        assert len(requests) == 2
        assert requests[1].get_header("Authorization") == "Bearer SYNTHETIC"
    else:
        with pytest.raises(url_security.ProviderTransportError):
            url_security.open_provider_url(request, timeout=5)
        assert len(requests) == 1


@pytest.mark.parametrize("route", ["openai", "compatible", "google", "local"])
def test_text_provider_legitimate_response(settings, monkeypatch, route):
    ready = replace(settings, openai_api_key="SYNTHETIC", google_api_key="SYNTHETIC", llm_model="stub")
    if route == "openai":
        response = {"output_text": '{"ok": true}'}
    elif route == "google":
        response = {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}
    else:
        response = {"choices": [{"message": {"content": '{"ok": true}'}}]}
    sent = []
    def respond(request, timeout):
        sent.append(request)
        return BytesIO(json.dumps(response).encode())
    if route == "local":
        model = settings.root / "fixture.gguf"
        model.write_bytes(b"fixture, never loaded")
        ready = replace(ready, local_llm_model_path=model)
        monkeypatch.setattr(local_ai, "ensure_local_llm_server", lambda _: None)
        monkeypatch.setattr(local_ai, "open_provider_url", respond)
        value = local_ai.call_local_structured_llm(ready, system="s", user="u", schema={}, schema_name="test")
    else:
        monkeypatch.setattr(llm_tools, "open_provider_url", respond)
        if route == "compatible":
            ready = replace(ready, llm_openai_base_url="https://provider.invalid/v1")
        if route == "google":
            value = json.loads(llm_tools._request_google_text(ready, system="s", user="u", schema={}))
        else:
            value = json.loads(llm_tools._request_openai_text(ready, system="s", user="u", schema={}, schema_name="test"))
    assert value == {"ok": True}
    assert len(sent) == 1
    assert sent[0].get_method() == "POST"
