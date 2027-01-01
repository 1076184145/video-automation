"""Output made from the cuts must belong to the cuts the job has now.

A new plan can keep nothing while the folder still holds final.mp4 of the earlier plan. Packaging, splitting, exporting
or rendering would then pass that old video off as the result, so those commands are refused before they are queued, and
again when they run. Commands that work from the recording or its transcript stay available. The old files are kept, but
no listing shows them as current. After a new render, results made from the previous video are not handed out again.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path
from typing import Any

import pytest

from video_automation import publish, render, segments
from video_automation.api import _execute_managed_job_command, create_server

from mp4_files import mp4
from pipeline_support import read_json

KEPT = [{"start": 0.0, "end": 3.0, "keep": True}, {"start": 4.0, "end": 8.0, "keep": True}]
DISCARDED = [{**clip, "keep": False} for clip in KEPT]
NEEDS_CLIPS = {
    "publish/package": ("generate_publish_package", {"platforms": ["douyin"]}),
    "segments/generate": ("generate_segments", {"platforms": ["douyin"]}),
    "project-export/generate": ("generate_project_export", {"targets": ["premiere", "jianying"]}),
    "subtitles/render-translated": ("render_translated_subtitles", {"target_language": "en"}),
}
NO_KEPT_CLIP = "cuts.json has no clips marked keep=true"


def write_plan(job_dir: Path, clips: Any, raw: str | None = None) -> None:
    (job_dir / "cuts.json").write_text(
        json.dumps({"status": "needs_review", "duration_seconds": 8.0, "clips": clips}) if raw is None else raw, encoding="utf-8"
    )


def render_video(job_dir: Path, content: bytes, age: int = 0) -> None:
    """A rendered video that holds ``content``; ``age`` seconds old, because the same second can hold two renders in a test
    but not in use."""
    (job_dir / "final.mp4").write_bytes(mp4(text=content.decode()))
    if age:
        then = (job_dir / "final.mp4").stat().st_mtime - age
        os.utime(job_dir / "final.mp4", (then, then))


@pytest.fixture
def job(make_job):
    job = make_job(status="needs_review")
    write_plan(job.job_dir, KEPT)
    words = [{"start": 0.5, "end": 1.0, "word": " Hello", "probability": 0.9}]
    for name, payload in {
        "manifest.json": {"duration_seconds": 8.0, "source_path": str(job.source_path), "width": 1920, "height": 1080, "fps": 30},
        "transcript.json": {"segments": [{"start": 0.5, "end": 1.0, "text": " Hello", "words": words}]},
    }.items():
        (job.job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    (job.job_dir / "subtitles_translated_en_clipped.ass").write_text("[Events]\n", encoding="utf-8")
    render_video(job.job_dir, b"video of the first plan", age=60)
    return job


@pytest.fixture(autouse=True)
def no_media_tools(monkeypatch):
    """Segments are cut with ffmpeg; here a segment is a copy of the video it was cut from."""
    monkeypatch.setattr(segments, "_probe_duration", lambda settings, source: 7.0)
    monkeypatch.setattr(segments, "_copy_segment", lambda settings, source, output, start, duration: output.write_bytes(source.read_bytes()))

    def no_render(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("nothing may be rendered here")

    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", no_render)


@pytest.fixture
def api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        client = AuthenticatedConnection(server, timeout=10)
        try:
            client.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        yield call
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def execute(settings, job, command: str, payload: dict[str, Any]) -> None:
    """Run a queued command the way the queue worker does."""
    _execute_managed_job_command(settings, job, command, payload, control_callback=lambda: None)


def contents(job) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(job.job_dir).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in job.job_dir.rglob("*") if path.is_file()
    }


def make_outputs(settings, job) -> None:
    for action in ("segments/generate", "publish/package", "project-export/generate"):
        execute(settings, job, *NEEDS_CLIPS[action])


# ----- an empty plan is refused -----

@pytest.mark.parametrize("cached", [False, True], ids=["no-earlier-output", "with-earlier-output"])
@pytest.mark.parametrize("force", [False, True], ids=["cached-allowed", "forced"])
@pytest.mark.parametrize("action", list(NEEDS_CLIPS))
def test_an_empty_plan_is_refused_before_anything_is_queued(settings, job, api, action, force, cached):
    if cached:
        make_outputs(settings, job)
    write_plan(job.job_dir, [])
    before = contents(job)

    status, body = api("POST", f"/jobs/{job.job_dir.name}/{action}", {**NEEDS_CLIPS[action][1], "force": force})

    assert status == 409
    assert (body["error"]["code"], body["error"]["retryable"]) == ("cut_plan_empty", False)
    assert api("GET", "/api/v1/queue")[1]["items"] == []
    assert contents(job) == before


@pytest.mark.parametrize("force", [False, True], ids=["cached-allowed", "forced"])
@pytest.mark.parametrize("action", list(NEEDS_CLIPS))
def test_a_plan_emptied_while_the_command_waits_is_refused_when_it_runs(settings, job, api, action, force):
    make_outputs(settings, job)
    (job.job_dir / "final_translated_en.mp4").write_bytes(mp4(text="translated video of the first plan"))
    assert api("POST", f"/jobs/{job.job_dir.name}/{action}", NEEDS_CLIPS[action][1])[0] == 202
    write_plan(job.job_dir, [])
    before = {name: entry for name, entry in contents(job).items() if not name.startswith("subtitle_translation_render")}

    command, payload = NEEDS_CLIPS[action]
    with pytest.raises(RuntimeError, match="The cut plan keeps no clips"):
        execute(settings, job, command, {**payload, "force": force})

    after = contents(job)
    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) <= {"subtitle_translation_render_en.json"}  # only the note that it failed


@pytest.mark.parametrize("force", [False, True], ids=["cached-allowed", "forced"])
@pytest.mark.parametrize("name", ["final.mp4", "review.mp4"])
def test_a_direct_render_of_an_empty_plan_keeps_the_old_video_and_does_not_return_it(settings, job, name, force):
    old = mp4(text="old")
    (job.job_dir / name).write_bytes(old)
    (job.job_dir / "render_preview.json").write_text(json.dumps({"output_path": str(job.job_dir / name), "clips": KEPT}), encoding="utf-8")
    (job.job_dir / "render_review.ps1").write_text("", encoding="utf-8")
    write_plan(job.job_dir, [])
    run = render.render_final_video if name == "final.mp4" else render.render_review_video

    with pytest.raises(RuntimeError, match="The cut plan keeps no clips"):
        run(settings, job.job_dir, job.source_path, force=force)

    assert (job.job_dir / name).read_bytes() == old


def test_a_publish_draft_is_refused_too(settings, job, api):
    draft = {"job_id": job.job_dir.name, "provider": "bilibili"}
    status, attempt = api("POST", "/api/v1/publish-attempts", draft)
    assert status == 201
    write_plan(job.job_dir, [])

    status, body = api("POST", "/api/v1/publish-attempts", draft)
    assert (status, body["error"]["code"]) == (409, "cut_plan_empty")
    assert api("GET", "/api/v1/publish-attempts")[1]["count"] == 1
    for action in ("start", "retry"):
        status, body = api("POST", f"/api/v1/publish-attempts/{attempt['id']}/{action}", {})
        assert (status, body["error"]["code"]) == (409, "cut_plan_empty")
    assert api("GET", f"/api/v1/publish-attempts/{attempt['id']}")[1]["status"] == attempt["status"]


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("covers/generate", {"frame_only": True}),
        ("metadata/generate", {}),
        ("highlights/generate", {}),
        ("subtitles/translate", {"target_language": "en"}),
    ],
)
def test_commands_that_use_the_recording_or_its_transcript_stay_available(job, api, action, payload):
    write_plan(job.job_dir, [])
    status, body = api("POST", f"/jobs/{job.job_dir.name}/{action}", payload)
    assert (status, body["queue"]["status"]) == (202, "pending")


# ----- plans that are not explicitly empty -----

@pytest.mark.parametrize("raw", [None, "{", "[]", "{}", '{"clips":null}', '{"clips":"bad"}'], ids=["missing", "broken", "list", "no-clips", "null", "text"])
def test_without_a_readable_plan_the_video_can_still_be_packaged(settings, job, api, raw):
    """Nothing says the video is outdated: older and imported jobs are packaged from their video, as before."""
    if raw is None:
        (job.job_dir / "cuts.json").unlink()
    else:
        write_plan(job.job_dir, None, raw)

    for action in ("segments/generate", "publish/package"):
        assert api("POST", f"/jobs/{job.job_dir.name}/{action}", NEEDS_CLIPS[action][1])[0] in {202, 409}  # 409: one task per job
        execute(settings, job, *NEEDS_CLIPS[action])
    assert read_json(job.job_dir / "publish_package.json")["platforms"][0]["segments"][0]["duration"] == 7.0
    with pytest.raises(RuntimeError, match=NO_KEPT_CLIP):  # a project needs the clips themselves
        execute(settings, job, *NEEDS_CLIPS["project-export/generate"])


@pytest.mark.parametrize("action", list(NEEDS_CLIPS))
def test_a_plan_with_every_clip_discarded_fails_with_its_own_reason(settings, job, api, action):
    """The clips can be switched back on, so the command is accepted; run as it is, it says what is missing."""
    write_plan(job.job_dir, DISCARDED)
    (job.job_dir / "final_translated_en.mp4").write_bytes(mp4(text="translated video of the first plan"))
    before = contents(job)
    assert api("POST", f"/jobs/{job.job_dir.name}/{action}", NEEDS_CLIPS[action][1])[0] == 202

    with pytest.raises(RuntimeError, match=NO_KEPT_CLIP):
        execute(settings, job, *NEEDS_CLIPS[action])

    after = contents(job)
    assert {name: after.get(name) for name in before} == before


# ----- what is shown as current -----

def test_old_output_is_marked_and_not_listed_for_publishing_while_the_plan_is_empty(settings, job, api):
    make_outputs(settings, job)
    for name in ("final_translated_en.mp4", "highlight.mp4"):
        (job.job_dir / name).write_bytes(mp4(text=name))
    for name in ("cover_vertical.jpg", "metadata.json"):
        (job.job_dir / name).write_bytes(b"{}")

    def marked() -> set[str]:
        files = api("GET", f"/jobs/{job.job_dir.name}")[1]["files"]
        return {file["name"] for file in files if file.get("from_earlier_plan")}

    def listed() -> list[str]:
        return [Path(item["job"]["job_dir"]).name for item in api("GET", "/publish/packages")[1]["items"]]

    assert (marked(), listed()) == (set(), [job.job_dir.name])
    write_plan(job.job_dir, [])
    old = marked()
    assert old >= {
        "final.mp4", "final_translated_en.mp4", "subtitles_translated_en_clipped.ass", "segments_manifest.json", "segments/douyin_part_01.mp4",
        "publish_package.json", "publish_extension_manifest.json", "publish_packages/douyin/title.txt",
        "project_export_manifest.json", "project_exports/premiere/premiere_subtitles.srt", "project_exports/jianying_package/final.mp4",
    }
    assert not old & {"highlight.mp4", "cover_vertical.jpg", "metadata.json", "transcript.json", "manifest.json", "cuts.json", "job.json"}
    assert listed() == []
    for raw in ("{", '{"clips":"bad"}', json.dumps({"clips": DISCARDED})):
        write_plan(job.job_dir, None, raw)
        assert (marked(), listed()) == (set(), [job.job_dir.name])
    write_plan(job.job_dir, KEPT)
    assert (marked(), listed()) == (set(), [job.job_dir.name])


# ----- a new plan and a new video -----

def test_results_of_the_previous_video_are_not_reused_after_a_new_render(settings, job):
    make_outputs(settings, job)
    write_plan(job.job_dir, KEPT[:1])
    render_video(job.job_dir, b"video of the second plan, with one clip")

    execute(settings, job, *NEEDS_CLIPS["publish/package"])
    package = read_json(job.job_dir / "publish_package.json")
    assert package["source_video"]["size_bytes"] == (job.job_dir / "final.mp4").stat().st_size
    assert [platform["segments"] for platform in package["platforms"]] == [[]], "segments of the previous video must not be packaged"

    execute(settings, job, *NEEDS_CLIPS["segments/generate"])
    assert (job.job_dir / "segments" / "douyin_part_01.mp4").read_bytes() == mp4(text="video of the second plan, with one clip")

    execute(settings, job, *NEEDS_CLIPS["project-export/generate"])
    assert read_json(job.job_dir / "project_export_manifest.json")["exports"]["premiere"]["clip_count"] == 1


def test_results_of_the_current_video_are_still_reused(settings, job, monkeypatch):
    make_outputs(settings, job)
    made = contents(job)
    monkeypatch.setattr(segments, "_copy_segment", lambda *args: pytest.fail("the segment exists already"))
    monkeypatch.setattr(publish, "_platform_entry", lambda *args: pytest.fail("the package exists already"))

    make_outputs(settings, job)

    rewritten = {name for name, entry in contents(job).items() if made.get(name) != entry}
    assert rewritten <= {"segments_manifest.json"}


def test_segments_listed_by_an_older_version_are_recognised_by_their_age(settings, job):
    """Manifests written before the video was recorded in them: parts cut from a video are newer than it."""
    execute(settings, job, *NEEDS_CLIPS["segments/generate"])
    manifest = read_json(job.job_dir / "segments_manifest.json")
    manifest.pop("source", None)
    (job.job_dir / "segments_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def packaged() -> int:
        execute(settings, job, "generate_publish_package", {"platforms": ["douyin"], "force": True})
        return len(read_json(job.job_dir / "publish_package.json")["platforms"][0]["segments"])

    assert packaged() == 1
    part = job.job_dir / "segments" / "douyin_part_01.mp4"
    os.utime(part, (part.stat().st_mtime - 3600, part.stat().st_mtime - 3600))
    assert packaged() == 0


def test_a_segment_left_from_another_platform_run_is_not_taken_for_a_current_one(settings, job):
    execute(settings, job, "generate_segments", {"platforms": ["bilibili"]})
    render_video(job.job_dir, b"second video")
    execute(settings, job, "generate_segments", {"platforms": ["douyin"]})

    execute(settings, job, "generate_segments", {"platforms": ["bilibili", "douyin"]})

    assert (job.job_dir / "segments" / "bilibili_part_01.mp4").read_bytes() == mp4(text="second video")
