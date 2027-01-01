"""Request accounting, concurrency and recovery without external requests."""
from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import multiprocessing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from urllib.request import Request

import pytest

from video_automation import ai_request_limits, covers, llm_tools
from video_automation.provider_errors import ProviderRequestError


REMOTE = Request("https://provider.invalid/v1", data=b"{}", method="POST")
LOCAL = Request("http://127.0.0.1:8766/v1", data=b"{}", method="POST")


def _fake_response(request, *, timeout):
    return BytesIO(b"{}")


def _attempt(settings, request=REMOTE, opener=_fake_response):
    with ai_request_limits.open_limited_ai_url(settings, request, timeout=1, opener=opener) as response:
        return response.read()


def _counts(root):
    with sqlite3.connect(root / "processing" / ".ai-request-limits" / "daily.sqlite") as db:
        return dict(db.execute("SELECT day, attempts FROM daily"))


def test_daily_limit_is_shared_across_new_settings_and_utc_day_rolls_over(settings, monkeypatch):
    limited = replace(settings, ai_remote_max_requests_per_day=2)
    monkeypatch.setattr(ai_request_limits, "_utc_day", lambda: "2030-01-01")
    assert _attempt(limited) == b"{}"
    assert _attempt(replace(limited)) == b"{}"
    sent = []
    with pytest.raises(ProviderRequestError, match="daily remote AI") as raised:
        _attempt(replace(limited), opener=lambda *a, **kw: sent.append(a))
    assert raised.value.code == "quota_exhausted"
    assert sent == []
    assert _counts(settings.root) == {"2030-01-01": 2}
    monkeypatch.setattr(ai_request_limits, "_utc_day", lambda: "2030-01-02")
    assert _attempt(limited) == b"{}"
    assert _counts(settings.root) == {"2030-01-01": 2, "2030-01-02": 1}
    # Clock movement back cannot reset the previous day's quota.
    monkeypatch.setattr(ai_request_limits, "_utc_day", lambda: "2030-01-01")
    with pytest.raises(ProviderRequestError, match="daily remote AI"):
        _attempt(limited)


def test_failed_attempt_counts_but_slot_releases(settings):
    limited = replace(settings, ai_remote_max_requests_per_day=2, ai_remote_max_concurrent=1)
    def fail(request, *, timeout):
        raise TimeoutError("synthetic failed request")
    with pytest.raises(TimeoutError):
        _attempt(limited, opener=fail)
    assert _attempt(limited) == b"{}"
    with pytest.raises(ProviderRequestError, match="daily remote AI"):
        _attempt(limited)
    assert sum(_counts(settings.root).values()) == 2


def test_concurrent_limit_held_until_response_context_closes(settings):
    limited = replace(settings, ai_remote_max_concurrent=2, ai_remote_max_requests_per_day=5)
    with ai_request_limits.open_limited_ai_url(limited, REMOTE, timeout=1, opener=_fake_response):
        with ai_request_limits.open_limited_ai_url(limited, REMOTE, timeout=1, opener=_fake_response):
            with pytest.raises(ProviderRequestError, match="concurrent remote AI") as raised:
                _attempt(limited)
            assert raised.value.code == "rate_limited"
            assert sum(_counts(settings.root).values()) == 2
        assert _attempt(limited) == b"{}"
    assert _attempt(limited) == b"{}"
    assert sum(_counts(settings.root).values()) == 4


def _worker_hold(root, started, finish):
    limited = SimpleNamespace(root=Path(root), ai_remote_max_concurrent=1, ai_remote_max_requests_per_day=10)
    with ai_request_limits.open_limited_ai_url(limited, REMOTE, timeout=1, opener=_fake_response):
        started.set()
        finish.wait(timeout=10)


@pytest.mark.parametrize("forced_exit", [False, True])
def test_independent_processes_share_slot_and_release_after_exit(settings, forced_exit):
    limited = replace(settings, ai_remote_max_concurrent=1, ai_remote_max_requests_per_day=10)
    context = multiprocessing.get_context("spawn")
    started, finish = context.Event(), context.Event()
    worker = context.Process(target=_worker_hold, args=(str(settings.root), started, finish))
    worker.start()
    try:
        assert started.wait(timeout=10), "mock provider worker failed to acquire its slot"
        with pytest.raises(ProviderRequestError, match="concurrent remote AI"):
            _attempt(limited)
    finally:
        if forced_exit:
            worker.terminate()
        else:
            finish.set()
        worker.join(timeout=10)
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=10)
    assert worker.exitcode is not None
    if not forced_exit:
        assert worker.exitcode == 0
    assert _attempt(limited) == b"{}"
    assert sum(_counts(settings.root).values()) == 2


def test_loopback_nonbillable_and_no_state(settings):
    limited = replace(settings, ai_remote_max_concurrent=1, ai_remote_max_requests_per_day=1)
    for target in [LOCAL, Request("https://localhost:8766/v1"), Request("http://[::1]:8766/v1")]:
        assert _attempt(limited, target) == b"{}"
    assert not (settings.root / "processing" / ".ai-request-limits").exists()


def test_invalid_state_fails_closed_without_attempt(settings):
    directory = settings.root / "processing" / ".ai-request-limits"
    directory.parent.mkdir(parents=True)
    directory.write_bytes(b"not a directory")
    sent = []
    with pytest.raises(ProviderRequestError, match="state is unavailable"):
        _attempt(settings, opener=lambda *a, **kw: sent.append(a))
    assert sent == []


def test_text_and_cover_provider_share_daily_quota(settings, monkeypatch):
    ready = replace(settings, openai_api_key="SYNTHETIC", cover_api_key="SYNTHETIC",
                    llm_model="stub", cover_model="stub", cover_provider="openai",
                    ai_remote_max_requests_per_day=1)
    calls = []
    def fake(request, *, timeout):
        calls.append(request.full_url)
        return BytesIO(b'{"output_text":"{}"}')
    monkeypatch.setattr(llm_tools, "open_provider_url", fake)
    monkeypatch.setattr(covers, "open_provider_url", fake)
    assert llm_tools._request_openai_text(ready, system="s", user="u", schema={}, schema_name="test") == "{}"
    with pytest.raises(ProviderRequestError, match="daily remote AI"):
        covers._openai_generate_images(ready, "synthetic prompt", 3, "1024x1024")
    assert len(calls) == 1


def test_serialized_body_limit_rejects_before_accounting_or_open(settings, monkeypatch):
    ready = replace(settings, openai_api_key="SYNTHETIC", llm_model="stub",
                    cover_api_key="SYNTHETIC", cover_model="stub", cover_provider="openai")
    called = []
    monkeypatch.setattr(llm_tools, "open_provider_url", lambda *a, **k: called.append(a))
    monkeypatch.setattr(covers, "open_provider_url", lambda *a, **k: called.append(a))
    oversized = "x" * ai_request_limits.MAX_TEXT_REQUEST_BYTES
    with pytest.raises(ProviderRequestError, match="request body exceeds"):
        llm_tools._request_openai_text(ready, system="s", user=oversized, schema={}, schema_name="test")
    # The image route has a separate 30 MiB ceiling. Lower only the test
    # threshold to keep this regression small while exercising its actual call.
    assert covers.MAX_IMAGE_REQUEST_BYTES == 30 * 1024 * 1024
    monkeypatch.setattr(covers, "MAX_IMAGE_REQUEST_BYTES", 1024)
    with pytest.raises(ProviderRequestError, match="request body exceeds"):
        covers._openai_generate_images(ready, "x" * 1024, 3, "1024x1024")
    assert called == []
    assert not (settings.root / "processing" / ".ai-request-limits").exists()
    # Exactly-at-limit bytes remain valid (no silent clipping).
    exact = Request("https://provider.invalid/v1", data=b"x"*1024, method="POST")
    with ai_request_limits.open_limited_ai_url(
        ready, exact, timeout=1, opener=_fake_response, max_request_bytes=1024
    ) as response:
        assert response.read() == b"{}"
    assert sum(_counts(settings.root).values()) == 1


@pytest.mark.parametrize("param", ["none", "max_tokens", "max_completion_tokens"])
def test_compatible_output_token_field_is_explicit(settings, monkeypatch, param):
    import json
    ready = replace(settings, openai_api_key="SYNTHETIC", llm_model="stub",
                    llm_openai_base_url="https://provider.invalid/v1", ai_compatible_output_token_param=param,
                    ai_remote_max_output_tokens=1234)
    sent = []
    def respond(request, *, timeout):
        sent.append(json.loads(request.data))
        return BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
    monkeypatch.setattr(llm_tools, "open_provider_url", respond)
    assert llm_tools._request_compatible_text(ready, system="s", user="u", schema={}, schema_name="test") == "{}"
    assert len(sent) == 1
    limits = set(sent[0]) & {"max_tokens", "max_completion_tokens"}
    assert limits == (set() if param == "none" else {param})
    if param != "none":
        assert sent[0][param] == 1234


@pytest.mark.parametrize("provider", ["openai", "google"])
def test_subtitle_translation_batch_emits_official_output_ceiling_and_preserves_timing(settings, monkeypatch, provider):
    import json
    from video_automation.subtitle_translation import _segment_batches, _translate_batch

    ready = replace(settings, openai_api_key="SYNTHETIC", google_api_key="SYNTHETIC",
                    llm_model="stub", llm_provider=provider, ai_remote_max_output_tokens=16384)
    source = [{"start": float(i), "end": i + 0.75, "text": "Synthetic subtitle"} for i in range(25)]
    sent = []
    def respond(request, *, timeout):
        body = json.loads(request.data)
        if provider == "openai":
            assert body["max_output_tokens"] == 16384
            payload = json.loads(body["input"][1]["content"])
        else:
            assert body["generationConfig"]["maxOutputTokens"] == 16384
            payload = json.loads(body["contents"][0]["parts"][0]["text"])
        sent.append(payload)
        translated = {"translations": [{"id": item["id"], "text": "测试字幕"} for item in payload["segments"]]}
        text = json.dumps(translated, ensure_ascii=False)
        response = {"output_text": text} if provider == "openai" else {
            "candidates": [{"content": {"parts": [{"text": text}]}}]
        }
        return BytesIO(json.dumps(response).encode())
    monkeypatch.setattr(llm_tools, "open_provider_url", respond)
    batches = _segment_batches(source, max_segments=24, max_chars=6000)
    merged = [item for batch in batches for item in _translate_batch(ready, batch, "zh")]
    assert len(sent) == 2
    assert len(merged) == 25
    assert [(item["start"], item["end"]) for item in merged] == [(item["start"], item["end"]) for item in source]
    assert {item["text"] for item in merged} == {"测试字幕"}
    assert sum(_counts(settings.root).values()) == 2


def test_output_ceiling_configuration_clamps_sane_range(settings, monkeypatch):
    from video_automation.config import Settings
    monkeypatch.setenv("AI_REMOTE_MAX_OUTPUT_TOKENS", "0")
    assert Settings.load().ai_remote_max_output_tokens == 256
    monkeypatch.setenv("AI_REMOTE_MAX_OUTPUT_TOKENS", "999999999")
    assert Settings.load().ai_remote_max_output_tokens == 65536
    monkeypatch.setenv("AI_REMOTE_MAX_OUTPUT_TOKENS", "bad")
    assert Settings.load().ai_remote_max_output_tokens == 16384


def test_explicit_state_allows_install_without_old_ledger(settings, tmp_path):
    directory = tmp_path / "private-quota"
    ready = replace(settings, ai_limit_state_dir=directory)
    assert _attempt(ready) == b"{}"
    assert not (settings.root / "processing" / ".ai-request-limits").exists()
    with sqlite3.connect(directory / "daily.sqlite") as db:
        assert db.execute("SELECT SUM(attempts) FROM daily").fetchone()[0] == 1


def test_override_refuses_to_reset_existing_quota_and_same_path_preserves(settings, tmp_path):
    assert _attempt(settings) == b"{}"
    directory = tmp_path / "new-quota"
    attempted = []
    with pytest.raises(ProviderRequestError, match="existing quota state"):
        _attempt(replace(settings, ai_limit_state_dir=directory), opener=lambda *a, **kw: attempted.append(a))
    assert not directory.exists() and not attempted
    existing = settings.root / "processing" / ".ai-request-limits"
    assert _attempt(replace(settings, ai_limit_state_dir=existing)) == b"{}"
    assert sum(_counts(settings.root).values()) == 2


def test_explicit_quota_state_must_be_trusted_absolute_local(settings):
    with pytest.raises(ProviderRequestError, match="state is unavailable"):
        _attempt(replace(settings, ai_limit_state_dir=Path("relative-quota")))
    from video_automation.api_settings import EDITABLE_ENV_KEYS
    assert "AI_LIMIT_STATE_DIR" not in EDITABLE_ENV_KEYS


def test_old_queue_snapshot_cannot_override_live_credential_routes_and_limits(settings, tmp_path):
    from video_automation.runtime_config import apply_runtime_settings_snapshot, snapshot_runtime_settings
    live = replace(
        settings, llm_openai_base_url="https://new.invalid/v1", google_base_url="https://new-google.invalid/v1",
        cover_base_url="https://new-image.invalid/v1", cover_provider="google",
        local_llm_base_url="http://127.0.0.1:8766/v1", ai_limit_state_dir=tmp_path / "live-quota",
        ai_remote_max_requests_per_day=10, ai_remote_max_concurrent=1, ai_remote_max_output_tokens=4096,
        ai_compatible_output_token_param="max_completion_tokens", openai_api_key="synthetic-current-key",
    )
    unsafe_old_values = {
        "llm_openai_base_url": "https://old.invalid/v1", "google_base_url": "https://old-google.invalid/v1",
        "cover_base_url": "https://old-image.invalid/v1", "cover_provider": "openai",
        "local_llm_base_url": "http://127.0.0.1:9999/v1", "ai_limit_state_dir": str(tmp_path / "old-quota"),
        "ai_remote_max_requests_per_day": 100000, "ai_remote_max_concurrent": 16, "ai_remote_max_output_tokens": 65536,
        "ai_compatible_output_token_param": "none", "openai_api_key": "synthetic-old-key",
    }
    assert not set(unsafe_old_values) & snapshot_runtime_settings(live)["values"].keys()
    previous = {"schema_version": 1, "values": {**unsafe_old_values, "llm_model": "old-job-selected-model"}}
    restored = apply_runtime_settings_snapshot(live, previous)
    for attribute in unsafe_old_values:
        assert getattr(restored, attribute) == getattr(live, attribute)
    assert restored.llm_model == "old-job-selected-model"
