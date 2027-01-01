"""Public review-marker contracts. All inputs are generated; media commands are fakes."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from video_automation import review_markers
from video_automation.api import create_server
from video_automation.job_save_lock import job_save_lock, review_save_lock
from video_automation.render_timeline_map import media_identity, timeline_map_path


@pytest.fixture
def review_api(settings, make_job, monkeypatch):
    """Use the real authenticated loopback entry point; only the decoder boundary is substituted."""
    job = make_job(status="done", name="fixture-review")
    root = job.job_dir
    video = root / "final.mp4"
    video.write_bytes(b"synthetic video identity, not decodable media")
    calls = []
    state = {"fail_capture": False}

    def media_command(argv, **options):
        calls.append(tuple(argv))
        assert options["stop_process_tree"] is True
        assert options["timeout"] in (15, 25)
        assert argv[argv.index("-protocol_whitelist") + 1] == "file"
        assert argv[argv.index("-enable_drefs") + 1] == "0"
        if "-show_entries" in argv:
            assert Path(argv[-1]) == video
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
                "streams": [{"duration": "2.050", "avg_frame_rate": "20/1"}]
            }))
        assert Path(argv[argv.index("-i") + 1]) == video
        assert argv[argv.index("-frames:v") + 1] == "1"
        assert Path(argv[-1]).parent == root / "final.review.frames"
        if state["fail_capture"]:
            return subprocess.CompletedProcess(argv, 1)
        Image.new("RGB", (32, 24), (121, 22, 71)).save(argv[-1], format="JPEG")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(review_markers, "run_command", media_command)
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    worker.start()

    def request(method, url, payload=None, *, auth=True, headers=None, raw=False):
        connection = HTTPConnection(*server.server_address, timeout=10)
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        if auth:
            req_headers["Authorization"] = f"Bearer {server.session_token}"
        try:
            connection.request(method, url, json.dumps(payload).encode() if payload is not None else None, req_headers)
            result = connection.getresponse()
            body = result.read()
            return result.status, body if raw else json.loads(body)
        finally:
            connection.close()

    yield request, root, video, calls, state
    server.shutdown()
    server.server_close()
    worker.join(5)
    assert not worker.is_alive()


ROUTE = "/jobs/fixture-review/review-markers"
GET = ROUTE + "?video=final.mp4"


def read(request):
    status, result = request("GET", GET)
    assert status == 200
    return result


def mutation(snapshot, action, marker=None, **extra):
    return {
        "video": "final.mp4", "expected_revision": snapshot["revision"],
        "video_version": snapshot["video_version"], "action": action, "marker": marker, **extra,
    }


def note(start=400, end=None, **extra):
    return {"start_ms": start, "end_ms": end, "category": "visual",
            "comment": "Synthetic note <&> 示例", "status": "pending", **extra}


def add_note(request, snapshot, marker=None):
    status, result = request("POST", ROUTE, mutation(snapshot, "create", marker or note()))
    assert status == 200
    return result


def test_review_marker_round_trip_and_immutable_media(review_api):
    request, root, video, calls, _ = review_api
    original = video.read_bytes()
    job_state = (root / "job.json").read_bytes()
    empty = read(request)
    assert empty["revision"] == 0 and empty["markers"] == []
    assert empty["video"]["duration_ms"] == 2050
    assert not (root / "final.review.json").exists()
    one = add_note(request, empty, note(2050, 2050))
    first = one["markers"][0]
    assert first["end_ms"] is None and first["screenshot"]["capture_ms"] == 2000
    assert first["screenshot"]["status"] == "ready"
    picture = root / first["screenshot"]["path"]
    with Image.open(picture) as frame:
        assert frame.size == (32, 24)
    assert calls[-1][calls[-1].index("-ss") + 1] == "2.000"
    two = add_note(request, one, note(250, 1000))
    assert [entry["start_ms"] for entry in two["markers"]] == [250, 2050]
    status, three = request("POST", ROUTE, mutation(two, "update", {
        "id": first["id"], "status": "fixed", "comment": "Synthetic revision"
    }))
    assert status == 200 and three["revision"] == 3
    assert three["markers"][-1]["screenshot"] == first["screenshot"]
    assert three["markers"][-1]["status"] == "fixed"
    status, four = request("POST", ROUTE, mutation(three, "delete", {"id": first["id"]}))
    assert status == 200 and four["revision"] == 4 and len(four["markers"]) == 1
    assert read(request) == four
    assert picture.is_file()  # previous archives/exports can still reference it
    assert video.read_bytes() == original and (root / "job.json").read_bytes() == job_state


def test_review_marker_stale_revision_is_rejected_without_overwriting(review_api):
    request, root, _, _, _ = review_api
    initial = read(request)
    committed = add_note(request, initial)
    snapshot_bytes = (root / "final.review.json").read_bytes()
    status, body = request("POST", ROUTE, mutation(initial, "create", note(comment="Stale synthetic edit")))
    assert status == 409
    assert "review_revision_conflict" in json.dumps(body)
    assert (root / "final.review.json").read_bytes() == snapshot_bytes
    assert read(request) == committed


def test_review_marker_concurrent_writers_and_lock_domain(review_api):
    request, root, _, _, _ = review_api
    initial = read(request)
    # Holding the ordinary edit lock must not block a review GET.
    with job_save_lock(root):
        assert read(request) == initial
        review_lock = review_save_lock(root)
        assert review_lock.acquire(blocking=False)
        review_lock.release()
    barrier = threading.Barrier(2)

    def writer(number):
        barrier.wait(timeout=5)
        return request("POST", ROUTE, mutation(initial, "create", note(comment=f"Synthetic {number}")))[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(writer, (1, 2)))
    assert sorted(outcomes) == [200, 409]
    assert len(read(request)["markers"]) == 1


def test_review_marker_video_replacement_requires_explicit_archive(review_api):
    request, root, video, _, _ = review_api
    saved = add_note(request, read(request), note(350, 800, comment="合成区间：检查画面"))
    old = (root / "final.review.json").read_bytes()
    screenshot = root / saved["markers"][0]["screenshot"]["path"]
    status, previous_export = request("POST", ROUTE + "/export", mutation(saved, "export"))
    assert status == 200
    old_pair = {root / previous_export[key]: (root / previous_export[key]).read_bytes()
                for key in ("markdown_path", "json_path")}
    new_bytes = b"distinct synthetic rerender, longer bytes"
    video.write_bytes(new_bytes)
    changed = read(request)
    assert changed["video_changed"] and changed["markers"] == saved["markers"]
    rejected, _ = request("POST", ROUTE, mutation(changed, "update", {"id": saved["markers"][0]["id"], "status": "fixed"}))
    assert rejected == 409
    rejected, _ = request("POST", ROUTE + "/export", mutation(changed, "export"))
    assert rejected == 409
    assert (root / "final.review.json").read_bytes() == old
    status, fresh = request("POST", ROUTE, mutation(changed, "archive", current_video_version=changed["current_video_version"]))
    assert status == 200 and fresh["revision"] == 0 and fresh["markers"] == []
    assert (root / fresh["archive_path"]).read_bytes() == old
    assert screenshot.is_file() and video.read_bytes() == new_bytes
    assert all(path.read_bytes() == value for path, value in old_pair.items())


def test_review_marker_invalid_and_corrupt_data_are_preserved(review_api):
    request, root, _, _, state = review_api
    empty = read(request)
    for bad in (note(-1), note(500, 400), note(2051), note(True), note(comment=" "), note(category="bad")):
        assert request("POST", ROUTE, mutation(empty, "create", bad))[0] == 400
    assert not (root / "final.review.json").exists()
    state["fail_capture"] = True
    saved = add_note(request, empty)
    entry = saved["markers"][0]
    assert entry["screenshot"]["status"] == "failed" and entry["comment"] == note()["comment"]
    state["fail_capture"] = False
    status, retried = request("POST", ROUTE, mutation(saved, "update", {"id": entry["id"], "retry_screenshot": True}))
    assert status == 200 and retried["markers"][0]["screenshot"]["status"] == "ready"
    path = root / "final.review.json"
    broken = b'{"schema_version": 1, broken'
    path.write_bytes(broken)
    assert request("GET", GET)[0] == 409
    assert request("POST", ROUTE, mutation(retried, "create", note()))[0] == 409
    assert path.read_bytes() == broken


def test_review_marker_auth_owner_paths_and_exact_file_access(review_api):
    request, root, _, calls, _ = review_api
    baseline_calls = len(calls)
    assert request("GET", GET, auth=False)[0] == 401
    assert request("POST", ROUTE, {}, auth=False)[0] == 401
    assert request("POST", ROUTE + "/export", {}, auth=False)[0] == 401
    assert request("GET", GET, headers={"Origin": "https://untrusted.example.invalid"})[0] in (401, 403)
    decoy = root.parent / "fixture-decoy"
    decoy.mkdir()
    (decoy / "job.json").write_text("{}", encoding="utf-8")
    (decoy / "final.mp4").write_bytes(b"not an owned job")
    assert request("GET", "/jobs/fixture-decoy/review-markers?video=final.mp4")[0] == 404
    assert request("GET", "/jobs/%2e%2e/review-markers?video=final.mp4")[0] in (400, 404)
    for name in ("../final.mp4", r"\untrusted.example.invalid\share\final.mp4", "other.mp4"):
        assert request("GET", ROUTE + "?video=" + quote(name, safe=""))[0] == 400
    assert len(calls) == baseline_calls
    saved = add_note(request, read(request))
    path = saved["markers"][0]["screenshot"]["path"]
    status, capability = request("GET", "/auth/file?job=fixture-review&file=" + quote(path, safe=""))
    assert status == 200
    token = capability["media_token"]
    file_route = "/jobs/fixture-review/files/" + quote(path) + "?media_token=" + quote(token)
    assert request("GET", file_route, auth=False, raw=True)[0] == 200
    assert request("GET", GET + "&media_token=" + quote(token), auth=False)[0] == 401
    assert request("GET", "/jobs/fixture-review/files/final.mp4?media_token=" + quote(token),
                   auth=False, raw=True)[0] in (401, 403)


def test_review_marker_export_both_formats_and_partial_mapping(review_api):
    request, root, video, calls, _ = review_api
    timeline_map_path(video).write_text(json.dumps({
        "version": 1, "media": media_identity(video),
        "spans": [
            {"source_start": 10, "source_end": 11, "output_start": 0, "output_end": 1},
            {"source_start": 20, "source_end": 21, "output_start": 1, "output_end": 2},
        ],
    }), encoding="utf-8")
    (root / "cuts.json").write_text('{"clips":[]}', encoding="utf-8")
    (root / "transcript.json").write_text(json.dumps({"segments": [
        {"start": 10.8, "end": 11, "text": "Synthetic alpha"},
        {"start": 20, "end": 20, "text": "zero duration"},
        {"start": 20, "end": 20.9, "text": "Synthetic beta"},
    ]}), encoding="utf-8")
    saved = add_note(request, read(request), note(900, 2050))
    probes = len([cmd for cmd in calls if "-show_entries" in cmd])
    status, exported = request("POST", ROUTE + "/export", mutation(saved, "export"))
    assert status == 200
    assert len([cmd for cmd in calls if "-show_entries" in cmd]) == probes + 1
    text_path, json_path = root / exported["markdown_path"], root / exported["json_path"]
    assert text_path.parent == json_path.parent
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    markdown = text_path.read_text(encoding="utf-8")
    assert payload["revision"] == saved["revision"] == exported["revision"]
    assert payload["video_version"] == saved["video_version"]
    assert payload["video_matches_current_cut_plan"] is False
    marker = payload["markers"][0]
    assert marker["source_match"] == "partial" and marker["source_unmapped_tail_ms"] == 50
    assert [(r["source_start_ms"],r["source_end_ms"]) for r in marker["source_ranges"]] == [(10900,11000),(20000,21000)]
    assert [cue["text"] for cue in marker["subtitles"]] == ["Synthetic alpha", "Synthetic beta"]
    assert marker["id"] in markdown and marker["comment"] in markdown
    assert marker["screenshot"]["status"] == "ready"
    old_pair = (text_path.read_bytes(), json_path.read_bytes())
    status, later = request("POST", ROUTE + "/export", mutation(saved, "export"))
    assert status == 200 and later["json_path"] != exported["json_path"]
    assert (text_path.read_bytes(), json_path.read_bytes()) == old_pair

def test_review_marker_cross_process_lock_and_safe_delete(review_api):
    request, root, _, _, _ = review_api
    program = (
        "import sys; from pathlib import Path; "
        "from video_automation.job_save_lock import review_save_lock, job_save_lock; "
        "root=Path(sys.argv[1]); "
        "ordinary=job_save_lock(root); assert ordinary.acquire(blocking=False); ordinary.release(); "
        "lock=review_save_lock(root); acquired=lock.acquire(blocking=False); "
        "assert acquired == (sys.argv[2]=='available'); "
        "lock.release() if acquired else None"
    )
    repo = Path(__file__).resolve().parents[2]

    def check(expected):
        result = subprocess.run([sys.executable, "-B", "-c", program, str(root), expected],
                                cwd=repo, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr

    with review_save_lock(root):
        check("held")
        status, body = request("DELETE", "/jobs/fixture-review")
        assert status == 409 and body["code"] == "job_files_in_use"
        assert root.is_dir()
    check("available")
    status, body = request("DELETE", "/jobs/fixture-review")
    assert status in (200, 202) and body["deleted"] == "fixture-review"
    assert not root.exists()
