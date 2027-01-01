"""Quota location changes must never turn uncertainty into a new empty ledger."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request
import io
import sqlite3
import stat

import pytest

from video_automation import ai_request_limits
from video_automation.ai_request_limits import quota_state_health
from video_automation.provider_errors import ProviderRequestError


REMOTE = Request("https://provider.invalid/v1", data=b"{}")


def attempt(settings):
    with ai_request_limits.open_limited_ai_url(settings, REMOTE, timeout=1, opener=lambda *a, **k: io.BytesIO(b"{}")) as body:
        return body.read()


def assert_blocked(settings, phrase):
    sent = []
    with pytest.raises(ProviderRequestError, match=phrase):
        with ai_request_limits.open_limited_ai_url(settings, REMOTE, timeout=1, opener=lambda *a, **k: sent.append(a)):
            pytest.fail("no provider request should be reached")
    assert sent == []


def test_explicit_alternate_when_default_absent_and_app_parent_read_only(settings, tmp_path, monkeypatch):
    selected = tmp_path / "owner-private-ledger"
    configured = replace(settings, ai_limit_state_dir=selected)
    actual = ai_request_limits._writable_directory
    monkeypatch.setattr(ai_request_limits, "_writable_directory",
                        lambda path, info: False if path == settings.root else actual(path, info))
    assert quota_state_health(settings)["status"] == "unavailable"
    health = quota_state_health(configured)
    assert health["available"] and health["status"] == "not_initialized"
    assert not selected.exists(), "health must not initialize state"
    assert attempt(configured) == b"{}"
    assert not (settings.root / "processing").exists()
    with sqlite3.connect(selected / "daily.sqlite") as db:
        assert db.execute("SELECT SUM(attempts) FROM daily").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["reparse", "permission"])
def test_explicit_alternate_refused_when_previous_default_cannot_be_verified(settings, tmp_path, monkeypatch, kind):
    runtime = settings.root / "processing"
    runtime.mkdir()
    configured = replace(settings, ai_limit_state_dir=tmp_path / "empty-alternate")
    original_lstat = Path.lstat
    descendants = []

    def lstat(path, *args, **kwargs):
        if path == runtime:
            if kind == "permission":
                raise PermissionError("synthetic denial")
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        if runtime in path.parents:
            descendants.append(path)
            raise AssertionError("must not probe beneath unsafe ancestor")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    health = quota_state_health(configured)
    assert not health["available"] and health["status"] == "prior_state_unknown"
    assert "cannot be safely inspected" in health["message"]
    assert "do not assume" in health["message"]
    assert_blocked(configured, "previous default quota location cannot be safely inspected")
    assert descendants == []
    assert not configured.ai_limit_state_dir.exists()


def test_existing_default_ledger_not_reset_and_offline_move_retains_count(settings, tmp_path):
    original = settings.root / "processing" / ".ai-request-limits"
    configured = replace(settings, ai_limit_state_dir=tmp_path / "migrated-ledger")
    assert attempt(settings) == b"{}"
    assert attempt(replace(settings, ai_limit_state_dir=original)) == b"{}"
    assert quota_state_health(configured)["status"] == "migration_required"
    assert_blocked(configured, "existing quota state")
    assert not configured.ai_limit_state_dir.exists()
    # Synthetic offline migration only: provider contexts above are closed.
    # No actual user's ledger is copied, moved, read or altered.
    original.rename(configured.ai_limit_state_dir)
    assert quota_state_health(configured)["status"] == "location_checked"
    assert attempt(configured) == b"{}"
    with sqlite3.connect(configured.ai_limit_state_dir / "daily.sqlite") as db:
        assert db.execute("SELECT SUM(attempts) FROM daily").fetchone()[0] == 3
    assert not original.exists()


def test_selected_read_only_directory_refused_before_dispatch(settings, tmp_path, monkeypatch):
    directory = tmp_path / "owner-read-only"
    directory.mkdir(mode=0o700)
    configured = replace(settings, ai_limit_state_dir=directory)
    actual = ai_request_limits._writable_directory
    monkeypatch.setattr(ai_request_limits, "_writable_directory",
                        lambda path, info: False if path == directory else actual(path, info))
    assert quota_state_health(configured)["status"] == "unavailable"
    assert_blocked(configured, "state is unavailable")
    assert not list(directory.iterdir())


def test_sidecar_reparse_is_rejected_without_following(settings, monkeypatch):
    directory = settings.root / "processing" / ".ai-request-limits"
    directory.mkdir(parents=True, mode=0o700)
    sidecar = directory / "daily.sqlite-wal"
    sidecar.write_bytes(b"synthetic")
    original = Path.lstat
    def lstat(path, *args, **kwargs):
        if path == sidecar:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", lstat)
    assert quota_state_health(settings)["status"] == "unavailable"
    assert_blocked(settings, "state is unavailable")
    assert not (directory / "daily.sqlite").exists()


def test_health_status_refresh_removes_resolved_warning_without_writing(settings, tmp_path, monkeypatch):
    from video_automation import health
    directory = tmp_path / "private-quota"
    configured = replace(settings, ai_limit_state_dir=directory)
    actual = ai_request_limits._writable_directory
    monkeypatch.setattr(ai_request_limits, "_writable_directory", lambda *_: False)
    payload = health._with_ai_quota_state({"warnings": [{"code": "unchanged"}]}, configured)
    assert payload["security"]["ai_quota_state"]["status"] == "unavailable"
    assert {w["code"] for w in payload["warnings"]} == {"unchanged", "ai_quota_state_unavailable"}
    monkeypatch.setattr(ai_request_limits, "_writable_directory", actual)
    health._with_ai_quota_state(payload, configured)
    assert payload["security"]["ai_quota_state"]["status"] == "not_initialized"
    assert payload["warnings"] == [{"code": "unchanged"}]
    assert not directory.exists()


def test_prior_directory_enumeration_error_means_unknown_not_absent(settings, tmp_path, monkeypatch):
    old = settings.root / "processing" / ".ai-request-limits"
    old.mkdir(parents=True, mode=0o700)
    configured = replace(settings, ai_limit_state_dir=tmp_path / "alternate")
    original = Path.iterdir
    def iterdir(path):
        if path == old:
            raise PermissionError("synthetic directory enumeration refusal")
        return original(path)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert quota_state_health(configured)["status"] == "prior_state_unknown"
    assert_blocked(configured, "previous default quota location cannot be safely inspected")
    assert not configured.ai_limit_state_dir.exists()


def test_accessible_empty_previous_directory_allows_new_explicit_path(settings, tmp_path):
    old = settings.root / "processing" / ".ai-request-limits"
    old.mkdir(parents=True, mode=0o700)
    configured = replace(settings, ai_limit_state_dir=tmp_path / "alternate")
    assert quota_state_health(configured)["status"] == "not_initialized"
    assert attempt(configured) == b"{}"
    assert not list(old.iterdir())


def test_existing_manually_seeded_legacy_sqlite_counter_survives(settings, tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(ai_request_limits, "_utc_day", lambda: "2030-02-03")
    old = settings.root / "processing" / ".ai-request-limits"
    old.mkdir(parents=True, mode=0o700)
    database = old / "daily.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE daily (day TEXT PRIMARY KEY, attempts INTEGER NOT NULL)")
        db.execute("INSERT INTO daily VALUES (?, ?)", ("2030-02-03", 7))
    # sqlite3.Connection.__exit__ commits but does not close the connection;
    # Windows cannot rename a directory containing a still-open database.
    db.close()
    os.chmod(database, 0o600)
    alternate = tmp_path / "alternate"
    configured = replace(settings, ai_limit_state_dir=alternate)
    assert quota_state_health(configured)["status"] == "migration_required"
    assert_blocked(configured, "existing quota state")
    assert not alternate.exists()
    old.rename(alternate)
    assert attempt(configured) == b"{}"
    with sqlite3.connect(alternate / "daily.sqlite") as db:
        assert db.execute("SELECT SUM(attempts) FROM daily").fetchone()[0] == 8
    db.close()
