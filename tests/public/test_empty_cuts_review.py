"""A plan that keeps no clip asks for review instead of failing the job."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from video_automation.api import create_server
from video_automation.api_routes_jobs import JobRoutes
from video_automation.cuts_version import has_empty_cut_plan

from mp4_files import mp4
from pipeline_support import read_json


def write_empty_cuts(job_dir, duration, **kwargs):
    (job_dir / "cuts.json").write_text(
        json.dumps({"status": "needs_review", "duration_seconds": duration, "clips": []}),
        encoding="utf-8",
    )


def test_empty_cuts_requires_review_instead_of_failing(make_job, run_job, fake_media):
    fake_media.hooks["generate_cuts"] = write_empty_cuts
    job = make_job()

    run_job(job, render_review_enabled=True, render_final_enabled=True)

    assert job.status == "needs_review"
    assert job.error is None
    saved = read_json(job.state_path)
    assert saved["status"] == "needs_review"
    assert saved["error"] is None


def test_empty_cuts_skips_refinement_and_rendering(make_job, run_job, fake_media):
    fake_media.hooks["generate_cuts"] = write_empty_cuts

    run_job(make_job(), render_review_enabled=True, render_final_enabled=True)

    assert "generate_cuts" in fake_media.calls
    for skipped in (
        "refine_clip_boundaries", "generate_render_preview", "render_review_video", "render_final_video",
        "render_platform_variants", "render_web_preview",
    ):
        assert skipped not in fake_media.calls, f"{skipped} ran with no clip in cuts.json"


def test_a_plan_with_clips_still_refines_and_renders(make_job, run_job, fake_media):
    def write_one_clip(job_dir, duration, **kwargs):
        (job_dir / "cuts.json").write_text(
            json.dumps(
                {
                    "status": "needs_review",
                    "duration_seconds": duration,
                    "clips": [{"start": 0.0, "end": duration, "keep": True}],
                }
            ),
            encoding="utf-8",
        )

    fake_media.hooks["generate_cuts"] = write_one_clip
    job = make_job()

    run_job(job, render_review_enabled=True)

    assert job.status == "needs_review"
    assert "refine_clip_boundaries" in fake_media.calls
    assert "generate_render_preview" in fake_media.calls
    assert "render_review_video" in fake_media.calls


@pytest.mark.parametrize("raw", [None, "{", "[]", "{}", '{"clips":null}', '{"clips":"bad"}'])
def test_missing_or_invalid_plan_is_not_empty(tmp_path, raw):
    if raw is not None:
        (tmp_path / "cuts.json").write_text(raw, encoding="utf-8")
    assert not has_empty_cut_plan(tmp_path)


@pytest.mark.parametrize("stage", ["refine_cuts", "plan_render", "render_review", "render_final", "render_platform_variants", "render_web_preview"])
def test_empty_plan_stage_rerun_requires_review(make_job, run_job, fake_media, stage):
    job = make_job()
    write_empty_cuts(job.job_dir, 8)
    run_job(
        job, selected_stages=[stage], expand_selected_dependencies=False,
        render_review_enabled=True, render_final_enabled=True, completion_status="done",
    )
    assert job.status == "needs_review"
    assert job.error is None
    assert not set(fake_media.calls).intersection({
        "refine_clip_boundaries", "generate_render_preview", "render_review_video",
        "render_final_video", "render_platform_variants", "render_web_preview",
    })


@pytest.mark.parametrize("command", ["generate_project_export", "render_translated_subtitles"])
def test_empty_plan_rejected_before_queueing_direct_commands(make_job, settings, command):
    job = make_job(status="needs_review")
    write_empty_cuts(job.job_dir, 8)
    queue = Mock()
    queue.get_by_job.return_value = None
    routes = JobRoutes()
    routes.api_context = SimpleNamespace(settings=settings, queue_repository=queue)
    routes._json = Mock()

    assert routes._enqueue_job_command(job, command, {}) is None
    assert routes._json.call_args.kwargs["status"] == 409
    queue.enqueue.assert_not_called()
    assert read_json(job.state_path)["status"] == "needs_review"


@pytest.fixture
def approve(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def send(job):
        client = AuthenticatedConnection(server, timeout=10)
        try:
            client.request("POST", f"/jobs/{job.job_dir.name}/approve", "{}", {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        yield send
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("keeps_a_clip", [False, True])
def test_the_video_of_an_earlier_plan_cannot_approve_an_empty_one(make_job, run_job, fake_media, approve, keeps_a_clip):
    job = make_job()
    (job.job_dir / "manifest.json").write_text(json.dumps({"duration_seconds": 8}), encoding="utf-8")
    (job.job_dir / "clip_refinement.json").write_text(json.dumps({"status": "accepted"}), encoding="utf-8")
    earlier = mp4(8.0, "video of the earlier plan")
    (job.job_dir / "final.mp4").write_bytes(earlier)
    write_empty_cuts(job.job_dir, 8)
    if keeps_a_clip:
        (job.job_dir / "cuts.json").write_text(json.dumps({"clips": [{"start": 0, "end": 8, "keep": True}]}), encoding="utf-8")
    run_job(
        job, selected_stages=["render_final"], expand_selected_dependencies=False,
        render_final_enabled=True, completion_status="needs_review",
    )

    status, body = approve(job)

    if keeps_a_clip:
        assert (status, body["status"]) == (200, "done")
        return
    assert status == 409
    assert [item["code"] for item in body["error"]["details"]["blocking"]] == ["cut_plan_empty"]
    assert read_json(job.state_path)["status"] == "needs_review"
    assert (job.job_dir / "final.mp4").read_bytes() == earlier
