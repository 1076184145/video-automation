"""Explicit web credential clearing and current-authority snapshot tests (fake keyring)."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from video_automation import api_routes_system, api_settings, config, diagnostics
from video_automation.credentials import CONFIG_SECRET_REFERENCES, MemoryCredentialStore
from video_automation.runtime_config import apply_runtime_settings_snapshot, snapshot_runtime_settings


@pytest.mark.parametrize("updates,marker", [
    ({"OPENAI_API_KEY": "", "ASS_FONT_SIZE": 10}, "OPENAI_API_KEY"),
    ({"OPENAI_API_KEY": "new"}, "OPENAI_API_KEY"),
    ({"OPENAI_API_KEY": None}, "OPENAI_API_KEY"),
    ({"OPENAI_API_KEY": ""}, "GOOGLE_API_KEY"),
    ({"OPENAI_API_KEY": ""}, ""),
])
def test_invalid_clear_marker_refused_before_writes(settings, monkeypatch, updates, marker):
    sent = []
    fake = SimpleNamespace(api_context=SimpleNamespace(settings=settings),
                           _json=lambda payload, status=200: sent.append((status, payload)))
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", lambda *a, **k: pytest.fail("write"))
    monkeypatch.setattr(api_routes_system, "clear_settings_secret", lambda *a, **k: pytest.fail("clear"))
    api_routes_system.SystemRoutes._apply_validated_settings(fake, updates, marker)
    assert sent[0][0] == 400


def test_blank_form_keeps_existing_secret_and_regular_field_saves(settings, monkeypatch):
    key = "OPENAI_API_KEY"
    ref = CONFIG_SECRET_REFERENCES[key]
    store = MemoryCredentialStore()
    store.set(ref, "synthetic-secret")
    path = settings.root / ".env"
    path.write_text(f"{key}_REF={ref}\n", encoding="utf-8")
    assert api_settings.apply_settings_updates(settings.root, {key: "", "ASS_FONT_SIZE": "72"}, credential_store=store) == {"ASS_FONT_SIZE"}
    assert store.get(ref) == "synthetic-secret"
    assert f"{key}_REF={ref}" in path.read_text(encoding="utf-8")
    sent = []
    fake = SimpleNamespace(api_context=SimpleNamespace(settings=settings),
                           _json=lambda payload, status=200: sent.append((status, payload)))
    monkeypatch.setattr(api_routes_system, "health_payload", lambda _: {})
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", lambda *a, **k: pytest.fail("write"))
    api_routes_system.SystemRoutes._apply_validated_settings(fake, {key: ""})
    assert sent == [(200, {"changed": []})]


@pytest.mark.parametrize("fail_after_write", [False, True])
def test_explicit_clear_rollback_preserves_exact_dotenv_and_credential(settings, monkeypatch, fail_after_write):
    key = "COVER_API_KEY"
    ref = CONFIG_SECRET_REFERENCES[key]
    store = MemoryCredentialStore()
    store.set(ref, "synthetic-prior")
    path = settings.root / ".env"
    original = f"# note\r\n{key}_REF={ref}\r\nASS_FONT_SIZE=72\r\n".encode()
    path.write_bytes(original)
    real_write = api_settings.update_env_file
    def fail(*args, **kwargs):
        if fail_after_write:
            real_write(*args, **kwargs)
        raise OSError("synthetic write failure")
    monkeypatch.setattr(api_settings, "update_env_file", fail)
    with pytest.raises(OSError):
        api_settings.clear_settings_secret(settings.root, key, credential_store=store)
    assert store.get(ref) == "synthetic-prior"
    assert path.read_bytes() == original
    monkeypatch.setattr(api_settings, "update_env_file", real_write)
    assert api_settings.clear_settings_secret(settings.root, key, credential_store=store) == {key}
    assert store.get(ref) is None
    assert f"{key}_REF" not in path.read_text(encoding="utf-8")
    assert "ASS_FONT_SIZE=72" in path.read_text(encoding="utf-8")


def test_clear_plaintext_needs_no_keyring(settings, monkeypatch):
    path = settings.root / ".env"
    path.write_text("GOOGLE_API_KEY=synthetic-plain\nASS_FONT_SIZE=42\n")
    monkeypatch.setattr(api_settings, "SystemCredentialStore", lambda: pytest.fail("keyring not needed"))
    assert api_settings.clear_settings_secret(settings.root, "GOOGLE_API_KEY") == {"GOOGLE_API_KEY"}
    assert path.read_text() == "ASS_FONT_SIZE=42\n"


def test_current_key_rebinding_three_steps_through_route(settings, monkeypatch):
    key = "COVER_API_KEY"
    ref = CONFIG_SECRET_REFERENCES[key]
    store = MemoryCredentialStore()
    store.set(ref, "synthetic-old")
    path = settings.root / ".env"
    path.write_text(f"COVER_PROVIDER=openai\nCOVER_BASE_URL=https://api.openai.com/v1\n{key}_REF={ref}\n")
    monkeypatch.setattr(config, "SystemCredentialStore", lambda: store)
    monkeypatch.setattr(api_settings, "SystemCredentialStore", lambda: store)
    monkeypatch.setattr(api_routes_system, "health_payload", lambda _: {})
    monkeypatch.setattr(api_routes_system, "publish_event", lambda *a, **k: None)
    sent = []
    context = SimpleNamespace(settings=config.Settings.load())
    context.replace_settings = lambda value: setattr(context, "settings", value)
    fake = SimpleNamespace(api_context=context, _json=lambda payload, status=200: sent.append((status, payload)))
    apply = lambda updates, clear=None: api_routes_system.SystemRoutes._apply_validated_settings(fake, updates, clear)
    apply({"COVER_BASE_URL": "https://new.invalid/v1", key: "synthetic-new"})
    assert sent[-1][0] == 400 and store.get(ref) == "synthetic-old"
    apply({key: ""}, key)
    assert sent[-1][0] == 200 and not context.settings.cover_api_key and store.get(ref) is None
    apply({"COVER_BASE_URL": "https://new.invalid/v1"})
    assert sent[-1][0] == 200 and context.settings.cover_api_key_for_provider() == ""
    apply({key: "synthetic-new"})
    assert sent[-1][0] == 200 and context.settings.cover_api_key == "synthetic-new"
    assert context.settings.cover_base_url == "https://new.invalid/v1"


def test_live_authority_fields_cannot_be_restored_from_old_job_snapshot(settings, tmp_path):
    old = {
        "bgm_path": str(tmp_path/"old.mp3"),
        "uvr_path": str(tmp_path/"old-tool"),
        "funasr_model": "old-model-path", "funasr_vad_model": "old-vad", "funasr_punc_model": "old-punc",
        "whisper_model": "old-model", "whisper_model_fallbacks": ["old-fallback"],
        "demucs_model": "old-demucs", "cover_title_font": "old-font",
        "bilibili_api_base_url": "https://old.invalid",
        "bilibili_api_endpoints": {"publish":"https://old.invalid/publish"},
        "publish_enabled": True, "publish_providers": ["bilibili"],
    }
    models = {"whisper_model", "whisper_model_fallbacks", "demucs_model"}
    assert not (set(old) - models) & snapshot_runtime_settings(settings)["values"].keys()
    restored = apply_runtime_settings_snapshot(settings, {"schema_version": 1, "values": {
        **old, "llm_model": "job-selected-model", "ass_font_size": 77
    }})
    for name in old:
        assert getattr(restored, name) == getattr(settings, name)
    assert restored.llm_model == "job-selected-model" and restored.ass_font_size == 77


@pytest.mark.parametrize("length", [43, 64, 128])
def test_diagnostics_redact_exact_configured_token_and_timestamp_capability(monkeypatch, length):
    configured = ("SyntheticToken_"*10)[:length]
    monkeypatch.setenv("VIDEO_AUTOMATION_API_TOKEN", configured)
    capability = "1999999999_" + "AB_" * 14 + "z"
    assert len(capability.split("_", 1)[1]) == 43
    # A normal job ID remains readable when name hiding is off.
    job = "20300101-010101-ordinary-" + "a"*32
    redacted = diagnostics.redact(f"configured={configured} and capability {capability} job {job}", False)
    assert configured not in redacted and capability not in redacted
    assert job in redacted



def test_builtin_model_snapshots_preserved_but_custom_current_selection_is_live(settings):
    live = replace(settings, whisper_model="medium", whisper_model_fallbacks=("small",), demucs_model="htdemucs")
    snapshot = {"schema_version": 1, "values": {
        "whisper_model": "tiny.en", "whisper_model_fallbacks": ["base", "small.en"], "demucs_model": "htdemucs_ft"
    }}
    restored = apply_runtime_settings_snapshot(live, snapshot)
    assert restored.whisper_model == "tiny.en"
    assert restored.whisper_model_fallbacks == ("base", "small.en")
    assert restored.demucs_model == "htdemucs_ft"
    custom = replace(live, whisper_model="owner/model-path", demucs_model="owner/demucs-path",
                     whisper_model_fallbacks=("owner/fallback-path",))
    assert apply_runtime_settings_snapshot(custom, snapshot) == custom
    assert not {"whisper_model", "whisper_model_fallbacks", "demucs_model"} & snapshot_runtime_settings(custom)["values"].keys()
