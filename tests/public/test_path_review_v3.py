"""Round-three path/ownership regression: synthetic jobs and local files only."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import json
import threading

import pytest

from auth_test_support import AuthenticatedConnection
from video_automation.api import create_server
from video_automation.api_routes_base import CoreHTTPRoutes
from video_automation.api_routes_jobs import JobRoutes
from video_automation import api_routes_jobs, api_system, covers, health, path_security
from video_automation.jobs import Job
from video_automation.worker import bootstrap_dirs


@pytest.fixture
def http(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    def request(method, path, payload=None):
        client = AuthenticatedConnection(server)
        try:
            client.request(method, path, body=json.dumps(payload).encode() if payload is not None else None,
                           headers={"Content-Type":"application/json"} if payload is not None else {})
            result = client.getresponse()
            return result.status, json.loads(result.read())
        finally:
            client.close()
    yield request
    server.shutdown(); server.server_close(); thread.join()


def forbid(*_args, **_kwargs):
    raise AssertionError("unsafe lookup or external call occurred")


def symbolic_link(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"synthetic symlink unsupported: {exc}")


def test_invalid_job_state_cannot_read_review_or_send_draft(http, settings, monkeypatch):
    directory=settings.jobs_dir/"not-a-job";directory.mkdir(parents=True)
    (directory/"job.json").write_text("{}")
    (directory/"cuts.json").write_text('{"decoy":"synthetic"}')
    (directory/"transcript.json").write_text('{"decoy":"synthetic"}')
    monkeypatch.setattr(api_routes_jobs,"call_structured_llm",forbid)
    for route in ("cuts", "transcript"):
        status, body=http("GET",f"/jobs/not-a-job/{route}")
        assert status==404 and "decoy" not in json.dumps(body)
    assert http("POST","/jobs/not-a-job/ai-cut-draft", {})[0] == 404


def test_review_routes_reject_only_relevant_linklike_artifacts(http, make_job, tmp_path, monkeypatch):
    job=make_job(status="needs_review",name="valid-job")
    directory=job.job_dir
    (directory/"cuts.json").write_text('{"clips":[],"duration_seconds":1}')
    (directory/"transcript.json").write_text('{"segments":[]}')
    decoy=tmp_path/"outside.json";decoy.write_text('{"decoy":"synthetic"}')
    symbolic_link(directory/"unrelated.txt",decoy)
    assert http("GET","/jobs/valid-job/cuts")[0] == 200
    assert http("GET","/jobs/valid-job/transcript")[0] == 200
    (directory/"transcript.json").unlink();symbolic_link(directory/"transcript.json",decoy)
    monkeypatch.setattr(api_routes_jobs,"call_structured_llm",forbid)
    monkeypatch.setattr(api_routes_jobs,"apply_cuts_save",forbid)
    monkeypatch.setattr(api_routes_jobs,"apply_transcript_save",forbid)
    for method,route,payload in (("GET","transcript",None),("GET","cuts",None),
                                 ("POST","ai-cut-draft",{"expected_version":"a"*64}),
                                 ("POST","cuts",{"expected_version":"a"*64,"clips":[]}),
                                 ("POST","transcript",{"segments":[]})):
        status,body=http(method,f"/jobs/valid-job/{route}",payload)
        assert status in {409,503} and "decoy" not in json.dumps(body)
    assert decoy.read_text()=='{"decoy":"synthetic"}'


def test_legacy_source_does_not_probe_unrelated_offline_drive(settings,tmp_path,monkeypatch):
    settings.input_recordings_dir.mkdir(parents=True)
    target=settings.input_recordings_dir/"clip.mp4";target.write_bytes(b"clip")
    Job(source_path=Path(r"Z:\offline\clip.mp4"),job_dir=settings.jobs_dir/"old-drive").save()
    Job(source_path=Path(r"\\example.invalid\share\unrelated.mp4"),job_dir=settings.jobs_dir/"old-unc").save()
    orig=Path.lstat
    def spy(path,*args,**kwargs):
        if "example.invalid" in str(path) or "Z:" in str(path):forbid()
        return orig(path,*args,**kwargs)
    monkeypatch.setattr(Path,"lstat",spy)
    result=api_system.delete_recording(settings,"clip.mp4")
    assert result["status"]=="deleted" and not target.exists()
    assert Path(result["recovery_path"]).read_bytes()==b"clip"
    target.write_bytes(b"new clip")
    Job(source_path=target,job_dir=settings.jobs_dir/"related").save()
    with pytest.raises(RuntimeError,match="referenced"):
        api_system.delete_recording(settings,"clip.mp4")
    assert target.read_bytes()==b"new clip"


def test_remote_candidate_is_rejected_before_any_drive_probe(settings,tmp_path,monkeypatch):
    monkeypatch.setattr(path_security,"require_local_drive",forbid)
    with pytest.raises(ValueError,match="remote input"):
        path_security.checked_local_source(tmp_path/"outside.mp4",approved_root=settings.input_recordings_dir)


@pytest.mark.parametrize("candidate", [r"\\example.invalid\share\cover_9x16_1.jpg", "../../cover_9x16_1.jpg", "folder/cover_9x16_1.jpg", "cover_9x16_1\x7f.jpg"])
def test_cover_candidate_never_resolves_untrusted_spelling(tmp_path,candidate,monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(Path,"resolve",forbid);patch.setattr(Path,"lstat",forbid)
        with pytest.raises(RuntimeError):
            covers.select_cover(tmp_path,aspect="9:16",candidate=candidate)


def test_cover_select_link_denied_and_regular_image_allowed(tmp_path):
    job=tmp_path/"job";job.mkdir();outside=tmp_path/"decoy.jpg";outside.write_bytes(b"synthetic decoy")
    source=job/"cover_9x16_1.jpg";symbolic_link(source,outside)
    with pytest.raises(RuntimeError,match="invalid cover artifact"):
        covers.select_cover(job,aspect="9:16",candidate=source.name)
    assert not (job/"cover_vertical.jpg").exists()
    source.unlink();source.write_bytes(b"synthetic regular jpeg")
    covers.select_cover(job,aspect="9:16",candidate=source.name)
    assert (job/"cover_vertical.jpg").read_bytes()==source.read_bytes()


def test_configured_root_error_visible_without_following_alias(settings,tmp_path,monkeypatch):
    outside=tmp_path/"other";outside.mkdir();alias=tmp_path/"alias";symbolic_link(alias,outside,directory=True)
    cfg=replace(settings,input_recordings_dir=alias,jobs_dir=alias)
    orig=Path.lstat
    def spy(path,*args,**kwargs):
        if path.parent==alias or path==outside:forbid()
        return orig(path,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path,"lstat",spy);patch.setattr(Path,"resolve",forbid)
        h=CoreHTTPRoutes();h.api_context=SimpleNamespace(settings=cfg);h._json=Mock()
        h._route_recordings(None,"");assert h._json.call_args.kwargs["status"]==409
        assert "INPUT_RECORDINGS_DIR" in h._json.call_args.args[0]["error"]["message"]
        j=JobRoutes();j.api_context=SimpleNamespace(settings=cfg);j._json=Mock()
        j._route_jobs(None,"");assert j._json.call_args.kwargs["status"]==409
        assert "JOBS_DIR" in j._json.call_args.args[0]["error"]["message"]
        status=health._with_configured_root_state({"checks":[],"security":{}},cfg)
        assert any(w.get("setting")=="INPUT_RECORDINGS_DIR" for w in status["warnings"])
        with pytest.raises(ValueError,match="INPUT_RECORDINGS_DIR"):
            api_system.recording_upload_path(cfg,"source.mp4")
        with pytest.raises(RuntimeError,match="INPUT_RECORDINGS_DIR"):
            bootstrap_dirs(cfg)
    assert list(outside.iterdir())==[]


def test_clean_bootstrap_and_del_upload_filename(settings):
    bootstrap_dirs(settings)
    for root in (settings.input_recordings_dir, settings.jobs_dir, settings.logs_dir): assert root.is_dir()
    target=api_system.recording_upload_path(settings,"source\x7f.mp4")
    assert "\x7f" not in target.name and target.parent==settings.input_recordings_dir


def test_recording_delete_refuses_unavailable_jobs_root(settings,tmp_path):
    settings.input_recordings_dir.mkdir(parents=True)
    target=settings.input_recordings_dir/"clip.mp4"; target.write_bytes(b"keep")
    outside=tmp_path/"not-jobs"; outside.mkdir(); alias=tmp_path/"job-alias"; symbolic_link(alias,outside,directory=True)
    with pytest.raises(RuntimeError,match="JOBS_DIR"):
        api_system.delete_recording(replace(settings,jobs_dir=alias),target.name)
    assert target.read_bytes()==b"keep"


def test_save_lock_refuses_preplaced_link(tmp_path):
    from video_automation.job_save_lock import job_save_lock
    job=tmp_path/"jobs"/"job-one";job.mkdir(parents=True)
    outside=tmp_path/"secret";outside.write_bytes(b"keep")
    lock_dir=tmp_path/"job-save-locks"; lock_dir.mkdir()
    symbolic_link(lock_dir/"job-one.lock",outside)
    lock=job_save_lock(job)
    with pytest.raises(ValueError,match="links or reparse"):
        lock.acquire()
    assert outside.read_bytes()==b"keep" and not lock.locked()
    (lock_dir/"job-one.lock").unlink()
    with lock:
        assert lock.locked()


def test_same_leaf_legacy_alias_conservative_but_clean_different_path_allowed(settings,tmp_path):
    settings.input_recordings_dir.mkdir(parents=True)
    target=settings.input_recordings_dir/"clip.mp4";target.write_bytes(b"keep")
    real=tmp_path/"other-local";real.mkdir();(real/target.name).write_bytes(b"different")
    alias=tmp_path/"legacy-alias";symbolic_link(alias,settings.input_recordings_dir,directory=True)
    assert path_security.source_may_reference_recording(alias/target.name,target)
    assert not path_security.source_may_reference_recording(real/target.name,target)
    assert not path_security.source_may_reference_recording(alias/"other.mp4",target)
