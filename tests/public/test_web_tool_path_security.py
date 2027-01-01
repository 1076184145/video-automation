"""A web session may manage settings but may not select a new executable by default."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from video_automation import api_routes_system, config
from video_automation.api import create_server
from video_automation.api_routes_system import SystemRoutes
from video_automation.api_settings import WEB_TOOL_PATH_OPT_IN, WEB_TOOL_PATH_SETTINGS
from video_automation.health import health_payload


class SettingsHandler(SystemRoutes):
    def __init__(self, settings, updates):
        self.api_context = SimpleNamespace(settings=settings, replace_settings=Mock())
        self.updates = updates
        self.response = None

    def _read_json(self):
        return {"env": self.updates}

    def _json(self, data, status=200):
        self.response = (status, data)

    def execute(self):
        self._route_update_settings(None, "")
        return self.response


@pytest.mark.parametrize("key", list(WEB_TOOL_PATH_SETTINGS))
def test_protected_path_rejected_before_any_write_or_probe(settings, monkeypatch, key):
    monkeypatch.delenv(WEB_TOOL_PATH_OPT_IN, raising=False)
    write = Mock(side_effect=AssertionError("settings write attempted"))
    health = Mock(side_effect=AssertionError("executable probe attempted"))
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", write)
    monkeypatch.setattr(api_routes_system, "health_payload", health)
    handler = SettingsHandler(settings, {key.lower(): "untrusted-command", "ASS_FONT_SIZE": 56})
    status, response = handler.execute()
    assert status == 403
    assert response["error"]["code"] == "web_tool_path_read_only"
    assert response["keys"] == [key]
    assert ".env" in response["error"]["message"]
    write.assert_not_called()
    health.assert_not_called()
    assert not (settings.root / ".env").exists()


@pytest.mark.parametrize("separator", ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_value_cannot_inject_another_env_key(settings, monkeypatch, separator):
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", Mock(side_effect=AssertionError("write attempted")))
    monkeypatch.setattr(api_routes_system, "health_payload", Mock(side_effect=AssertionError("probe attempted")))
    assert SettingsHandler(settings, {"ASS_FONT_NAME": f"normal{separator}FFMPEG_PATH=untrusted-command"}).execute()[0] == 400
    assert not (settings.root / ".env").exists()


def test_existing_custom_path_unchanged_value_passes_without_env_rewrite(settings, monkeypatch):
    monkeypatch.delenv(WEB_TOOL_PATH_OPT_IN, raising=False)
    path = Path("trusted-tool-path")
    settings = replace(settings, ffmpeg_path=path)
    writer = Mock(side_effect=AssertionError("unchanged protected path must not be persisted"))
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", writer)
    monkeypatch.setattr(api_routes_system, "health_payload", lambda _: {})
    status, response = SettingsHandler(settings, {"FFMPEG_PATH": str(path)}).execute()
    assert status == 200 and response["changed"] == []
    writer.assert_not_called()
    assert not (settings.root / ".env").exists()


def test_dotenv_opt_in_has_no_effect_but_actual_process_environment_works(settings, monkeypatch):
    monkeypatch.delenv(WEB_TOOL_PATH_OPT_IN, raising=False)
    conf = settings.root / ".env"
    conf.write_text(f"{WEB_TOOL_PATH_OPT_IN}=1\nFFMPEG_PATH=local-user-choice\n", encoding="utf-8")
    with patch.dict(os.environ, {}, clear=True):
        settings = config.Settings.load()
    assert str(settings.ffmpeg_path) == "local-user-choice"
    writer = Mock(return_value={"FFMPEG_PATH"})
    monkeypatch.setattr(api_routes_system, "apply_settings_updates", writer)
    monkeypatch.setattr(api_routes_system, "health_payload", lambda _: {})
    monkeypatch.setattr(api_routes_system, "publish_event", lambda *args, **kwargs: None)
    assert SettingsHandler(settings, {"FFMPEG_PATH": "changed"}).execute()[0] == 403
    writer.assert_not_called()
    assert SettingsHandler(settings, {WEB_TOOL_PATH_OPT_IN: "1"}).execute()[0] == 400
    monkeypatch.setenv(WEB_TOOL_PATH_OPT_IN, "1")
    assert SettingsHandler(settings, {"FFMPEG_PATH": "changed"}).execute()[0] == 200
    writer.assert_called_once_with(settings.root, {"FFMPEG_PATH": "changed"})


def test_unrelated_settings_and_unchanged_path_update_http(settings, monkeypatch):
    monkeypatch.delenv(WEB_TOOL_PATH_OPT_IN, raising=False)
    monkeypatch.setattr(api_routes_system, "health_payload", lambda _: {})
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(updates):
        conn = HTTPConnection(*server.server_address, timeout=5)
        try:
            conn.request("POST", "/settings", json.dumps({"env": updates}), {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {server.session_token}",
            })
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        assert post({"FFMPEG_PATH": "attempted", "ASS_FONT_SIZE": 55})[0] == 403
        assert not (settings.root / ".env").exists()
        status, result = post({"FFMPEG_PATH": str(settings.ffmpeg_path), "ASS_FONT_SIZE": 55})
        assert status == 200 and result["changed"] == ["ASS_FONT_SIZE"]
        assert (settings.root / ".env").read_text().strip().endswith("ASS_FONT_SIZE=55")
        assert "FFMPEG_PATH" not in (settings.root / ".env").read_text()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_health_policy_flag_tracks_process_opt_in(settings, monkeypatch):
    # Use the API's real health payload but substitute every executable/media probe.
    from video_automation import health

    monkeypatch.setattr(health, "_path_exists", lambda *args: True)
    monkeypatch.setattr(health, "_first_version_line", lambda *args: "test")
    monkeypatch.setattr(health, "_transcription_runtime_checks", lambda *_: [])
    monkeypatch.setattr(health, "_render_runtime_checks", lambda *_: [])
    monkeypatch.setattr(health, "_cover_runtime_checks", lambda *_: [])
    monkeypatch.setattr(health, "_optional_module_checks", lambda *_: [])
    monkeypatch.delenv(WEB_TOOL_PATH_OPT_IN, raising=False)
    health.clear_health_cache()
    assert health_payload(settings)["security"]["web_tool_paths_allowed"] is False
    monkeypatch.setenv(WEB_TOOL_PATH_OPT_IN, "1")
    assert health_payload(settings)["security"]["web_tool_paths_allowed"] is True
    health.clear_health_cache()
