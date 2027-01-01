"""Regression for trusted roots, remote source containment and reparse denial.
All unsafe path spellings are mocked; no network destination is ever probed.
"""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import json
import stat
import zipfile

import pytest

from video_automation import api_settings, api_system
from video_automation.api_routes_system import SystemRoutes
from video_automation.api_routes_base import CoreHTTPRoutes
from video_automation.jobs import load_job, list_jobs
from video_automation.path_security import checked_local_source, walk_regular_files
from video_automation.local_ai import _missing_local_cover_files
from video_automation.api_job_utils import job_files
from video_automation.portable_project import create_portable_project_package
from video_automation.plans import generate_webhook_plan


def never_probe(*args, **kwargs):
    raise AssertionError("invalid path probed")


@pytest.mark.parametrize("key", list(api_settings.WEB_TRUSTED_CONFIG_SETTINGS))
def test_trusted_data_settings_are_locked_even_tool_opt_in(settings, monkeypatch, key):
    monkeypatch.setenv(api_settings.WEB_TOOL_PATH_OPT_IN, "1")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", never_probe)
        patch.setattr(Path, "lstat", never_probe)
        with pytest.raises(api_settings.WebToolPathForbidden):
            api_settings.restrict_web_tool_path_updates(settings, {key: r"\\example.invalid\untrusted"})
    assert key not in api_settings.restrict_web_tool_path_updates(
        settings, {key: str(getattr(settings, api_settings.WEB_TRUSTED_CONFIG_SETTINGS[key]))})


@pytest.mark.parametrize("key,value", [("WHISPER_MODEL", "small"), ("WHISPER_MODEL_FALLBACKS", "small,medium,large-v3"), ("DEMUCS_MODEL", "htdemucs_ft")])
def test_builtin_model_choices_remain_usable(settings, key, value):
    assert api_settings.restrict_web_tool_path_updates(settings,{key:value}) == {key:value}


@pytest.mark.parametrize("key,value", [("WHISPER_MODEL", "../model"), ("WHISPER_MODEL_FALLBACKS", "tiny,evil/pickle"), ("DEMUCS_MODEL", r"C:\outside")])
def test_web_model_paths_rejected(settings, key, value):
    with pytest.raises(api_settings.WebToolPathForbidden):
        api_settings.restrict_web_tool_path_updates(settings,{key:value})


@pytest.mark.parametrize("raw", [r"\\example.invalid\share\clip.mp4", "//example.invalid/share/clip.mp4",r"C:clip.mp4",r"\\?\C:\clip.mp4", "../clip.mp4"])
def test_invalid_source_does_not_probe_filesystem(raw, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", never_probe)
        patch.setattr(Path, "resolve", never_probe)
        with pytest.raises(ValueError):
            checked_local_source(Path(raw))


def test_remote_source_outside_approved_root_never_probed(settings,tmp_path,monkeypatch):
    # Simulate a loopback reverse proxy in explicit remote mode.
    route = SystemRoutes()
    route.api_context = SimpleNamespace(settings=replace(settings,api_allow_remote=True))
    route.client_address = ("127.0.0.1",12345)
    with monkeypatch.context() as patch:
        patch.setattr(Path,"lstat",never_probe)
        patch.setattr(Path,"resolve",never_probe)
        with pytest.raises(ValueError,match="remote input"):
            route._prepare_process_payload({"path":str(tmp_path / "outside.mp4")})
    recordings = settings.input_recordings_dir
    recordings.mkdir(parents=True)
    clip=recordings/"inside.mp4";clip.write_bytes(b"synthetic")
    assert route._prepare_process_payload({"path":str(clip)}).source == clip
    local = SystemRoutes()
    local.api_context = SimpleNamespace(settings=settings)
    local.client_address=("127.0.0.1",12345)
    clip=tmp_path/"local-drag-in.mp4";clip.write_bytes(b"synthetic")
    assert local._prepare_process_payload({"path":str(clip)}).source == clip
    with pytest.raises(ValueError,match="unsupported recording type"):
        route._prepare_process_payload({"path":str(recordings/"config.txt")})


def test_fake_job_directory_cannot_authorize_file(settings):
    fake=settings.jobs_dir/"not-a-job";fake.mkdir(parents=True)
    (fake/"file.txt").write_text("synthetic decoy")
    routes=CoreHTTPRoutes();routes.api_context=SimpleNamespace(settings=settings);routes._json=Mock()
    assert routes._safe_job_file(fake.name,"file.txt") is None
    routes._json.assert_called_once_with({"error":"job not found"},status=404)


def test_legacy_webhook_plan_hidden_and_denied(settings, make_job):
    job=make_job(name="legacy-webhook")
    raw=job.job_dir/"webhook_plan.json";raw.write_text(json.dumps({"webhook_url":"https://example.invalid/fake-secret"}))
    routes=CoreHTTPRoutes();routes.api_context=SimpleNamespace(settings=settings);routes._json=Mock()
    assert routes._safe_job_file(job.job_dir.name,raw.name) is None
    assert raw.name not in {f["name"] for f in job_files(job.job_dir)}
    assert "fake-secret" in raw.read_text()
    generate_webhook_plan(settings,job.job_dir)
    assert routes._safe_job_file(job.job_dir.name,raw.name)==raw
    assert "fake-secret" not in raw.read_text()


def test_junction_simulation_is_pruned_without_descending(tmp_path,monkeypatch):
    root=tmp_path/"root";root.mkdir();child=root/"junction";child.mkdir()
    allowed=root/"safe.txt";allowed.write_text("synthetic")
    blocked=child/"outside.txt";blocked.write_text("synthetic decoy")
    original=Path.lstat
    def pretend_reparse(path,*args,**kwargs):
        if path == blocked:never_probe()
        if path == child:return SimpleNamespace(st_mode=stat.S_IFDIR,st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path,"lstat",pretend_reparse)
        assert list(walk_regular_files(root)) == [allowed]
        with pytest.raises(ValueError):checked_local_source(blocked)


def test_linklike_job_and_zip_artifacts_are_not_read(settings,make_job,tmp_path):
    job=make_job(name="valid-job")
    outside=tmp_path/"other";outside.mkdir();decoy=outside/"config.txt";decoy.write_text("synthetic secret")
    try:
        (job.job_dir/"manifest.json").symlink_to(decoy)
        (settings.jobs_dir/"alias-job").symlink_to(job.job_dir,target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot make a synthetic symbolic link: {exc}")
    assert [j.job_dir.name for j in list_jobs(settings)] == ["valid-job"]
    assert load_job(settings.jobs_dir/"alias-job"/"job.json") is None
    assert "manifest.json" not in {f["name"] for f in job_files(job.job_dir)}
    routes=CoreHTTPRoutes();routes.api_context=SimpleNamespace(settings=settings);routes._json=Mock()
    assert routes._safe_job_file("valid-job","manifest.json") is None
    library=Mock(); library.get_project.return_value={"id":"p"};library.list_indexed_jobs.return_value=[{"job_name":"valid-job","job_dir":str(outside)}, {"job_name":"alias-job","job_dir":str(outside)}]
    package=create_portable_project_package(settings,library,Mock(),"p")
    with zipfile.ZipFile(package["path"]) as z:
        assert "jobs/valid-job/job.json" in z.namelist()
        assert not any("manifest.json" in n or "alias-job" in n for n in z.namelist())


def test_safetensors_only_local_cover_bundle(tmp_path):
    model=tmp_path/"cover";model.mkdir();(model/"model_index.json").write_text("{}")
    (model/"weights.safetensors").write_bytes(b"synthetic")
    assert _missing_local_cover_files(model)==[]
    (model/"weights.bin").write_bytes(b"synthetic pickle-like artifact")
    assert any("safetensors-only" in reason for reason in _missing_local_cover_files(model))


@pytest.mark.parametrize("raw",[r"C:clip.mp4",r"\\example.invalid\share\clip.mp4",r"\rooted.mp4","../clip.mp4","NUL.mp4","file.mp4:stream"])
def test_recording_delete_rejects_unsafe_paths_before_filesystem(settings,monkeypatch,raw):
    with monkeypatch.context() as patch:
        patch.setattr(Path,"lstat",never_probe)
        patch.setattr(Path,"resolve",never_probe)
        with pytest.raises(ValueError):api_system.delete_recording(settings,raw)


def test_historical_job_cannot_restore_host_authority_settings(settings):
    from video_automation.runtime_config import apply_runtime_settings_snapshot, snapshot_runtime_settings
    bad = {key: "//untrusted.invalid/fixture" for key in (
        "ffmpeg_path", "ffprobe_path", "audiowaveform_path", "whisper_bin", "demucs_path",
        "local_models_dir", "local_llm_server_path", "local_llm_model_path", "local_cover_model_path",
        "transcribe_audio_filter",
    )}
    bad["api_allow_remote"] = True
    snapshot = {"schema_version": 1, "values": bad}
    loaded = apply_runtime_settings_snapshot(settings, snapshot)
    assert all(getattr(loaded, name) == getattr(settings, name) for name in bad)
    assert not set(bad) & snapshot_runtime_settings(settings)["values"].keys()
