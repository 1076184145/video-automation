"""A video that shows an earlier cut plan is not delivered as the result of the present one.

Planning the cuts again leaves the rendered video of the last plan in the job folder. The video's timeline map says which
pieces of the recording it plays; when those are not the clips the plan keeps now, in that order, packages, segments and
publish drafts are refused and the old files are no longer listed as current. Nothing else about a video proves this: not
that the file exists, not its age and not its duration. Without a timeline map (older versions, copied jobs) or without a
readable plan nothing is known to be wrong, and the video can be used as before.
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

from video_automation import project_exports, publish, render, segments
from video_automation.api import _execute_managed_job_command, create_server
from video_automation.cuts_version import cut_write_if_current, read_cuts_file_version
from video_automation.render_timeline_map import timeline_map_path

from mp4_files import mp4, mp4_of
from mp4_files import rendered as video_made_by
from pipeline_support import read_json, write_clip_timeline_map


def clip(start: float, end: float, keep: bool = True) -> dict[str, Any]:
    return {"start": start, "end": end, "duration": round(end - start, 3), "keep": keep}


A, B = clip(0.0, 4.0), clip(10.0, 14.0)
OTHER_PLANS = {
    "same-length-elsewhere": ([A], [B]),
    "same-length-shifted": ([A], [clip(0.05, 4.05)]),
    "reordered": ([A, B], [B, A]),
    "repeated": ([A], [A, A]),
    "repeat-removed": ([A, A], [A]),
    "clip-added": ([A], [A, B]),
    "clip-dropped": ([A, B], [A, {**B, "keep": False}]),
}
COMMANDS = {
    "publish/package": ("generate_publish_package", {"platforms": ["douyin"]}),
    "segments/generate": ("generate_segments", {"platforms": ["douyin"]}),
}
OUTDATED = "The video does not match the current clips"


def write_plan(job_dir: Path, clips: Any, **extra: Any) -> None:
    payload = {"status": "needs_review", "duration_seconds": 20.0, "clips": clips, **extra}
    (job_dir / "cuts.json").write_text(json.dumps(payload), encoding="utf-8")


def render_video(job_dir: Path, clips: list[dict[str, Any]], name: str = "final.mp4", age: int = 0) -> Path:
    """A video of these clips; ``age`` seconds old, because the same second can hold two renders in a test but not in use."""
    video = job_dir / name
    video.parent.mkdir(exist_ok=True)
    video.write_bytes(mp4_of(clips, f"{name} shows {[(item['start'], item['end']) for item in clips]}"))
    if age:
        then = video.stat().st_mtime - age
        os.utime(video, (then, then))
    write_clip_timeline_map(video, clips)
    return video


@pytest.fixture
def job(make_job):
    job = make_job(status="needs_review")
    words = [{"start": 0.5, "end": 1.0, "word": " Hello", "probability": 0.9}]
    for name, payload in {
        "manifest.json": {"duration_seconds": 20.0, "source_path": str(job.source_path), "width": 1920, "height": 1080, "fps": 30},
        "transcript.json": {"segments": [{"start": 0.5, "end": 1.0, "text": " Hello", "words": words}]},
    }.items():
        (job.job_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    write_plan(job.job_dir, [A])
    render_video(job.job_dir, [A], age=60)
    return job


@pytest.fixture(autouse=True)
def no_media_tools(monkeypatch):
    """Segments are cut with ffmpeg; here a segment is a copy of the video it was cut from."""
    monkeypatch.setattr(segments, "_probe_duration", lambda settings, source: 4.0)
    monkeypatch.setattr(segments, "_copy_segment", lambda settings, source, output, start, duration: output.write_bytes(source.read_bytes()))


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


def execute(settings, job, action: str, **payload: Any) -> None:
    """Run a queued command the way the queue worker does."""
    command, default = COMMANDS[action]
    _execute_managed_job_command(settings, job, command, {**default, **payload}, control_callback=lambda: None)


def contents(job) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(job.job_dir).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in job.job_dir.rglob("*") if path.is_file()
    }


def deliver(settings, job) -> None:
    for action in ("segments/generate", "publish/package"):
        execute(settings, job, action)


# ----- a known mismatch is refused -----

@pytest.mark.parametrize("cached", [False, True], ids=["no-earlier-output", "with-earlier-output"])
@pytest.mark.parametrize("force", [False, True], ids=["cached-allowed", "forced"])
@pytest.mark.parametrize("action", list(COMMANDS))
@pytest.mark.parametrize("plans", list(OTHER_PLANS))
def test_a_video_of_another_plan_is_refused_before_anything_is_queued(settings, job, api, plans, action, force, cached):
    shown, kept = OTHER_PLANS[plans]
    write_plan(job.job_dir, shown)
    render_video(job.job_dir, shown)
    if cached:
        deliver(settings, job)
    write_plan(job.job_dir, kept)
    before = contents(job)

    status, body = api("POST", f"/jobs/{job.job_dir.name}/{action}", {**COMMANDS[action][1], "force": force})

    assert status == 409
    assert (body["error"]["code"], body["error"]["retryable"]) == ("render_outdated", False)
    assert "Render it again" in body["error"]["message"]
    assert api("GET", "/api/v1/queue")[1]["items"] == []
    assert contents(job) == before


@pytest.mark.parametrize("cached", [False, True], ids=["no-earlier-output", "with-earlier-output"])
@pytest.mark.parametrize("force", [False, True], ids=["cached-allowed", "forced"])
@pytest.mark.parametrize("action", list(COMMANDS))
def test_a_plan_changed_while_the_command_waits_is_noticed_when_it_runs(settings, job, api, action, force, cached):
    if cached:
        deliver(settings, job)
    assert api("POST", f"/jobs/{job.job_dir.name}/{action}", COMMANDS[action][1])[0] == 202
    write_plan(job.job_dir, [B])
    before = contents(job)

    with pytest.raises(RuntimeError, match=OUTDATED):
        execute(settings, job, action, force=force)

    assert contents(job) == before


def test_a_plan_changed_while_segments_are_cut_leaves_no_list_of_them(settings, job, monkeypatch):
    cut = segments._copy_segment

    def cut_then_plan_again(*args: Any) -> None:
        cut(*args)
        write_plan(job.job_dir, [B])

    monkeypatch.setattr(segments, "_copy_segment", cut_then_plan_again)
    with pytest.raises(RuntimeError, match=OUTDATED):
        execute(settings, job, "segments/generate")
    assert not (job.job_dir / "segments_manifest.json").exists()


def test_a_video_rendered_again_while_segments_are_cut_leaves_no_list_of_them(settings, job, monkeypatch):
    cut = segments._copy_segment

    def cut_then_render_again(*args: Any) -> None:
        cut(*args)
        render_video(job.job_dir, [A])

    monkeypatch.setattr(segments, "_copy_segment", cut_then_render_again)
    with pytest.raises(RuntimeError, match="changed while"):
        execute(settings, job, "segments/generate")
    assert not (job.job_dir / "segments_manifest.json").exists()


def test_the_plan_cannot_change_while_a_package_is_written(settings, job, monkeypatch):
    """Every writer of the plan takes the job's save lock; the package holds it until its last file is written."""
    version, saved = read_cuts_file_version(job.job_dir), threading.Event()

    def save_another_plan() -> None:
        with cut_write_if_current(job.job_dir, version):
            write_plan(job.job_dir, [B])
        saved.set()

    writer = threading.Thread(target=save_another_plan, daemon=True)
    entry = publish._platform_entry

    def write_entry(*args: Any) -> Any:
        writer.start()
        assert not saved.wait(0.3)
        return entry(*args)

    monkeypatch.setattr(publish, "_platform_entry", write_entry)
    execute(settings, job, "publish/package")
    assert read_json(job.job_dir / "publish_package.json")["status"] == "ready"
    writer.join(10)
    assert saved.is_set()


def test_a_current_review_does_not_stand_in_for_an_outdated_final_video(settings, job, api):
    """final.mp4 is the video a creator publishes. A new review.mp4 says nothing about it: it has to be rendered again."""
    write_plan(job.job_dir, [B])
    render_video(job.job_dir, [B], "review.mp4")
    assert api("POST", f"/jobs/{job.job_dir.name}/publish/package", {})[1]["error"]["code"] == "render_outdated"
    (job.job_dir / "final.mp4").unlink()
    execute(settings, job, "publish/package")
    assert read_json(job.job_dir / "publish_package.json")["source_video"]["name"] == "review.mp4"


@pytest.mark.parametrize("action", list(COMMANDS))
def test_a_plan_with_every_clip_discarded_has_its_own_reason(settings, job, api, action):
    """There is nothing to render again: the cuts come first."""
    write_plan(job.job_dir, [{**A, "keep": False}])
    status, body = api("POST", f"/jobs/{job.job_dir.name}/{action}", {"force": True})
    assert (status, body["error"]["code"]) == (409, "cut_plan_empty")
    with pytest.raises(RuntimeError, match="no clips marked keep=true"):
        execute(settings, job, action, force=True)


def test_a_publish_draft_is_refused_too(settings, job, api):
    draft = {"job_id": job.job_dir.name, "provider": "bilibili"}
    status, attempt = api("POST", "/api/v1/publish-attempts", draft)
    assert status == 201
    write_plan(job.job_dir, [B])

    status, body = api("POST", "/api/v1/publish-attempts", draft)
    assert (status, body["error"]["code"]) == (409, "render_outdated")
    assert api("GET", "/api/v1/publish-attempts")[1]["count"] == 1
    for action in ("start", "retry"):
        status, body = api("POST", f"/api/v1/publish-attempts/{attempt['id']}/{action}", {})
        assert (status, body["error"]["code"]) == (409, "render_outdated")
    assert api("GET", f"/api/v1/publish-attempts/{attempt['id']}")[1]["status"] == attempt["status"]


# ----- a video that is current, or not known to be outdated -----

@pytest.mark.parametrize(
    "kept",
    [
        [A],
        [{**A, "content_score": 71.0, "semantic_reasons": ["scored again"]}],
        [A, {**B, "keep": False}],
        [clip(0.0001, 4.0004)],
    ],
    ids=["unchanged", "scored-again", "a-dropped-clip-added", "rounded"],
)
def test_the_same_clips_stay_current(settings, job, api, kept):
    write_plan(job.job_dir, kept, semantic_highlights=[{"start": 1}])
    assert api("POST", f"/jobs/{job.job_dir.name}/publish/package", {})[0] == 202
    deliver(settings, job)
    assert read_json(job.job_dir / "publish_package.json")["platforms"][0]["segments"][0]["file"]


@pytest.mark.parametrize("case", ["no-map", "map-of-another-file", "broken-map", "no-plan", "broken-plan", "no-clip-list"])
def test_a_video_is_usable_when_nothing_proves_it_outdated(settings, job, api, case):
    """Videos made before timeline maps were written, and jobs copied with new file times, stay usable."""
    video = job.job_dir / "final.mp4"
    write_plan(job.job_dir, [B])
    if case == "no-map":
        timeline_map_path(video).unlink()
    elif case == "map-of-another-file":
        os.utime(video, (1_700_000_000, 1_700_000_000))
    elif case == "broken-map":
        timeline_map_path(video).write_text("{", encoding="utf-8")
    elif case == "no-plan":
        (job.job_dir / "cuts.json").unlink()
    elif case == "broken-plan":
        (job.job_dir / "cuts.json").write_text("{", encoding="utf-8")
    else:
        write_plan(job.job_dir, "bad")

    for action in COMMANDS:
        assert api("POST", f"/jobs/{job.job_dir.name}/{action}", {})[0] in {202, 409}  # 409: one task per job
        assert api("GET", "/api/v1/queue")[1]["items"][0]["status"] == "pending"
        execute(settings, job, action, force=True)
    assert [Path(item["job"]["job_dir"]).name for item in api("GET", "/publish/packages")[1]["items"]] == [job.job_dir.name]


def test_a_missing_video_keeps_its_own_reason(settings, job, api):
    (job.job_dir / "final.mp4").unlink()
    write_plan(job.job_dir, [B])
    for action in COMMANDS:
        with pytest.raises(RuntimeError, match="final.mp4 or review.mp4 is required"):
            execute(settings, job, action)
    assert api("POST", f"/jobs/{job.job_dir.name}/publish/package", {})[0] == 202


# ----- rendering -----

@pytest.mark.parametrize("name", ["final.mp4", "review.mp4"])
def test_a_render_that_may_reuse_a_video_does_not_reuse_one_of_another_plan(settings, job, monkeypatch, name):
    rendered: list[list[str]] = []

    class Result:
        returncode, stderr = 0, ""

    def ffmpeg(_settings: Any, command: list[str], **_kwargs: Any) -> Result:
        rendered.append(command)
        Path(command[-1]).write_bytes(video_made_by(command, "rendered"))
        return Result()

    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", ffmpeg)
    monkeypatch.setattr(render, "_valid_media_output", lambda settings, path: path.exists())
    monkeypatch.setattr(render, "_refresh_web_preview", lambda *args, **kwargs: None)
    run = render.render_final_video if name == "final.mp4" else render.render_review_video
    (job.job_dir / name).unlink(missing_ok=True)

    run(settings, job.job_dir, job.source_path)
    run(settings, job.job_dir, job.source_path)
    assert len(rendered) == 1, "an unchanged plan needs no second render"
    write_plan(job.job_dir, [B])
    run(settings, job.job_dir, job.source_path)
    assert len(rendered) == 2
    spans = read_json(timeline_map_path(job.job_dir / name))["spans"]
    assert [(span["source_start"], span["source_end"]) for span in spans] == [(10.0, 14.0)]


# ----- what is shown as current -----

def marked(api, job) -> set[str]:
    files = api("GET", f"/jobs/{job.job_dir.name}")[1]["files"]
    return {file["name"] for file in files if file.get("from_earlier_plan")}


def listed(api) -> list[str]:
    return [Path(item["job"]["job_dir"]).name for item in api("GET", "/publish/packages")[1]["items"]]


def test_old_output_is_kept_but_not_offered_until_it_is_made_again(settings, job, api):
    for name in ("web_preview.mp4", "final_translated_en.mp4", "variants/bilibili.mp4"):
        render_video(job.job_dir, [A], name)
    (job.job_dir / "highlight.mp4").write_bytes(mp4(text="highlight"))
    for name in ("cover_vertical.jpg", "metadata.json"):
        (job.job_dir / name).write_bytes(b"{}")
    deliver(settings, job)
    delivered = {
        "segments_manifest.json", "segments/douyin_part_01.mp4", "publish_package.json", "publish_extension_manifest.json",
        "publish_packages/douyin/title.txt",
    }
    videos = {
        "final.mp4", "final_timeline_map.json", "web_preview.mp4", "final_translated_en.mp4", "variants/bilibili.mp4",
    }
    assert (marked(api, job), listed(api)) == (set(), [job.job_dir.name])

    write_plan(job.job_dir, [B])
    old = marked(api, job)
    assert old >= delivered | videos
    assert not old & {"highlight.mp4", "cover_vertical.jpg", "metadata.json", "transcript.json", "cuts.json", "job.json"}
    assert listed(api) == []
    reasons = {file["name"]: file.get("earlier_reason") for file in api("GET", f"/jobs/{job.job_dir.name}")[1]["files"]}
    assert reasons["final.mp4"] == "render_outdated" and reasons["cuts.json"] is None

    render_video(job.job_dir, [B])
    old = marked(api, job)
    assert old >= delivered | (videos - {"final.mp4", "final_timeline_map.json"}), "nothing but final.mp4 was made again"
    assert not old & {"final.mp4", "final_timeline_map.json"}
    assert listed(api) == []

    deliver(settings, job)
    assert not marked(api, job) & delivered
    assert listed(api) == [job.job_dir.name]
    assert (job.job_dir / "segments" / "douyin_part_01.mp4").read_bytes() == (job.job_dir / "final.mp4").read_bytes()

    write_plan(job.job_dir, [])
    reasons = {file["name"]: file.get("earlier_reason") for file in api("GET", f"/jobs/{job.job_dir.name}")[1]["files"]}
    assert reasons["final.mp4"] == "cut_plan_empty"


def test_a_package_is_not_offered_after_saved_cuts_removed_its_video(settings, job, api):
    """Saving cuts in the editor removes the video at once; the package of it stays in the folder."""
    deliver(settings, job)
    later = (job.job_dir / "publish_package.json").stat().st_mtime + 5
    (job.job_dir / "final.mp4").unlink()
    assert listed(api) == []
    write_plan(job.job_dir, [B])
    os.utime(job.job_dir / "cuts.json", (later, later))
    assert marked(api, job) >= {"publish_package.json", "segments_manifest.json", "segments/douyin_part_01.mp4"}


@pytest.mark.parametrize("saved", ["transcript", "cuts"])
@pytest.mark.parametrize("mapped", [True, False])
def test_the_browser_copy_of_a_video_that_a_save_removed_is_not_current(settings, job, api, saved, mapped):
    """Saving a correction or other clips removes final.mp4. Its small copy and the platform versions stay in the folder: they
    show the words and the clips from before the save, also where their timeline map still fits the plan, or is missing."""
    write_plan(job.job_dir, [A], invalid_segments=[], highlight_signals={"scene_count": 0, "scenes": []})
    copies = ["web_preview.mp4", "variants/bilibili.mp4"]
    for name in copies:
        video = render_video(job.job_dir, [A], name)
        if not mapped:
            timeline_map_path(video).unlink()
    (job.job_dir / "web_preview.json").write_text("{}", encoding="utf-8")
    copies.append("web_preview.json")
    assert not marked(api, job)
    if saved == "transcript":
        status, body = api("POST", f"/jobs/{job.job_dir.name}/transcript", {"segments": [{"start": 0.5, "end": 1.0, "text": "Hullo"}]})
    else:
        _, version = api("GET", f"/jobs/{job.job_dir.name}/cuts")
        status, body = api("POST", f"/jobs/{job.job_dir.name}/cuts", {"expected_version": version["cuts_version"], "clips": [B]})
    assert status in (200, 202), body
    assert not (job.job_dir / "final.mp4").exists()
    assert marked(api, job) >= set(copies)

    render_video(job.job_dir, [A if saved == "transcript" else B])
    render_video(job.job_dir, [A if saved == "transcript" else B], "web_preview.mp4")
    assert not marked(api, job) & {"final.mp4", "web_preview.mp4"}


# ----- project files -----

def export(settings, job, **payload: Any) -> dict[str, Any]:
    return project_exports.generate_project_exports(settings, job.job_dir, **payload)


def test_an_outdated_video_is_not_put_into_a_project_folder(settings, job):
    folder = job.job_dir / "project_exports" / "jianying_package"
    export(settings, job)
    assert (folder / "final.mp4").exists()
    write_plan(job.job_dir, [B])
    render_video(job.job_dir, [B], "review.mp4")

    result = export(settings, job)

    names = {file["name"] for file in result["exports"]["jianying"]["files"]}
    assert "final.mp4" not in names and not (folder / "final.mp4").exists()
    assert (folder / "review.mp4").read_bytes() == (job.job_dir / "review.mp4").read_bytes()
    assert result["status"] == "ready"
    assert (job.job_dir / "final.mp4").exists(), "the job keeps its old video"


def test_a_project_is_still_made_from_the_recording_without_a_current_video(settings, job):
    write_plan(job.job_dir, [B])
    result = export(settings, job)
    assert result["status"] == "ready"
    assert (result["exports"]["premiere"]["source_mode"], result["exports"]["premiere"]["clip_count"]) == ("original", 1)
    assert {"subtitles.srt", "clips.json"} <= {file["name"] for file in result["exports"]["jianying"]["files"]}


def test_an_outdated_video_does_not_replace_a_missing_recording(settings, job):
    job.source_path.unlink()
    write_plan(job.job_dir, [B])
    with pytest.raises(RuntimeError, match=OUTDATED):
        export(settings, job, targets=["premiere"])
    render_video(job.job_dir, [B])
    assert export(settings, job, targets=["premiere"])["exports"]["premiere"]["source_mode"] == "rendered_fallback"
