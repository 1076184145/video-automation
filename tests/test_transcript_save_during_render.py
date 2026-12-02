from __future__ import annotations

import contextlib
import errno
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_automation import api_routes_jobs
from video_automation.api import create_server
from video_automation.jobs import load_job
from video_automation.library import LibraryRepository
from video_automation.library_api import library_database_path, preference_repository_for, repository_for
from video_automation.task_queue import QueueRepository

ORIGINAL = [{"start": 0.0, "end": 1.0, "text": "original line"}, {"start": 1.0, "end": 2.0, "text": "second line"}]
BUSY_ERROR = "job is already rendering_review; wait for it to finish before editing transcript"
READBACK_SQL = "SELECT * FROM revisions WHERE id = ?"


class _FailingReadback:
    """A library connection whose revision readback SELECT raises while armed; every other statement runs."""

    def __init__(self, connection: sqlite3.Connection, armed: threading.Event) -> None:
        self._connection, self._armed = connection, armed

    def execute(self, sql: str, *args):
        if self._armed.is_set() and " ".join(sql.split()) == READBACK_SQL:
            raise sqlite3.OperationalError("injected revision readback failure")
        return self._connection.execute(sql, *args)

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


class TranscriptSaveDuringRenderTests(unittest.TestCase):
    """The transcript route while a managed task (the "Save cuts" review re-render) owns the job."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.settings = SimpleNamespace(
            root=root,
            jobs_dir=root / "processing" / "jobs",
            api_host="127.0.0.1",
            api_port=0,
            api_parallel_jobs=1,
            api_allowed_origins=(),
            api_batch_limit=10,
        )
        self.job_dir = self.settings.jobs_dir / "job-one"
        self.job_dir.mkdir(parents=True)
        self._write_job("rendering_review")
        (self.job_dir / "transcript.json").write_text(json.dumps({"segments": ORIGINAL}), encoding="utf-8")
        repository_for(self.settings).index_existing_jobs(self.settings.jobs_dir)
        # Subtitle and preview generation need FFmpeg-era settings; the route behavior is what is under test.
        self.generated = []
        self.hooks = {}  # name -> callable run inside the patched step (test barrier or forced failure)
        for name in ("generate_ass_subtitles", "generate_clipped_ass_subtitles", "generate_render_preview"):
            patcher = patch.object(api_routes_jobs, name, side_effect=lambda *a, _n=name, **k: self._generate(_n, a[1]))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = create_server(self.settings, start_queue_worker=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.queue = self.server.RequestHandlerClass.api_context.queue_repository

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp_dir.cleanup()

    def _write_job(self, status: str) -> None:
        (self.job_dir / "job.json").write_text(json.dumps({
            "source_path": str(Path(self.temp_dir.name) / "source.mp4"),
            "job_dir": str(self.job_dir),
            "status": status,
            "created_at": "2026-11-25T10:00:00",
            "updated_at": "2026-11-25T10:00:00",
        }), encoding="utf-8")

    def _generate(self, name: str, job_dir: Path) -> None:
        """Stand-in for subtitle/preview generation: writes the same files, derived from transcript.json."""
        self.generated.append(name)
        hook = self.hooks.get(name)
        if hook is not None:
            hook()
        texts = " | ".join(self._texts())
        if name == "generate_ass_subtitles":
            (job_dir / "subtitles.ass").write_text(f"[Events]\nDialogue: {texts}\n", encoding="utf-8")
        elif name == "generate_clipped_ass_subtitles":
            (job_dir / "subtitles_clipped.ass").write_text(f"[Events]\nDialogue: {texts}\n", encoding="utf-8")
        else:
            (job_dir / "render_preview.json").write_text(json.dumps({"for": texts}), encoding="utf-8")
            (job_dir / "render_review.ps1").write_text(f"# {texts}\n", encoding="utf-8")

    def _make_approvable(self) -> None:
        """What the real quality gate needs: a non-empty review video and a known duration."""
        (self.job_dir / "review.mp4").write_bytes(b"approved review video")
        (self.job_dir / "manifest.json").write_text(json.dumps({"duration_seconds": 30}), encoding="utf-8")

    def _job_files(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in sorted(self.job_dir.iterdir())
                if path.is_file() and path.name != "job.json" and not path.name.startswith(".")}

    def _approve_in_thread(self, barrier_entered: threading.Event, barrier_release: threading.Event) -> dict:
        """Approve with the real quality gate, paused after the gate and before the status write."""
        real_gate = api_routes_jobs.evaluate_job_quality

        def paused_gate(*args, **kwargs):
            result = real_gate(*args, **kwargs)
            barrier_entered.set()
            barrier_release.wait(15)
            return result
        result: dict = {}
        patcher = patch.object(api_routes_jobs, "evaluate_job_quality", side_effect=paused_gate)
        patcher.start()
        self.addCleanup(patcher.stop)

        def run() -> None:
            result["response"] = self._post("/jobs/job-one/approve", {})
        result["thread"] = threading.Thread(target=run, daemon=True)
        result["thread"].start()
        result["patcher"] = patcher
        return result

    def _request(self, method: str, path: str, payload: object = None) -> tuple[int, dict]:
        host, port = self.server.server_address
        # GETs are retried: job_files() can stat a job.json temp file that vanishes during a concurrent
        # save and drop the connection (a separate, pre-existing issue). POSTs are never retried.
        for attempt in range(1 if method == "POST" else 10):
            connection = http.client.HTTPConnection(host, port, timeout=10)
            try:
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, json.loads(response.read().decode("utf-8"))
            except (ConnectionError, http.client.RemoteDisconnected):
                if method == "POST" or attempt == 9:
                    raise
                time.sleep(0.05)
            finally:
                connection.close()
        raise AssertionError("unreachable")

    def _post(self, path: str, payload: object) -> tuple[int, dict]:
        return self._request("POST", path, payload)

    def _save_state(self) -> object:
        return self._request("GET", "/jobs/job-one")[1].get("transcript_save")

    def _save(self, segments: object) -> tuple[int, dict]:
        return self._post("/jobs/job-one/transcript", {"segments": segments})

    def _start_managed_render(self) -> str:
        item = self.queue.enqueue("job-one", {"path": "source.mp4"})
        claimed = self.queue.claim_next(worker_pid=os.getpid())
        self.assertEqual(claimed["id"], item["id"])
        self.assertEqual(self.queue.get_by_job("job-one")["status"], "running")
        return str(item["id"])

    def _finish_render(self, queue_id: str, *, complete_queue: bool = True) -> None:
        load_job(self.job_dir / "job.json").set_status("needs_review")
        if complete_queue:
            self.queue.complete(queue_id)

    def _texts(self) -> list[str]:
        transcript = json.loads((self.job_dir / "transcript.json").read_text(encoding="utf-8"))
        return [segment["text"] for segment in transcript["segments"]]

    def _transcript_revisions(self) -> int:
        items = repository_for(self.settings).list_revisions("job-one")
        return sum(1 for item in items if item.get("kind") == "transcript")

    def _wait_for(self, condition, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return True
            time.sleep(0.05)
        return condition()

    def _edited(self, *texts: str) -> list[dict]:
        return [dict(segment, text=text) for segment, text in zip(ORIGINAL, texts, strict=True)]

    def _hold_applier(self) -> threading.Event:
        """A deterministic barrier after queue release: the held-save applier treats the job as busy
        until the event is set. The save route decides from the queue and never calls _job_is_idle."""
        release = threading.Event()
        real_idle = api_routes_jobs._job_is_idle
        patcher = patch.object(api_routes_jobs, "_job_is_idle",
                               side_effect=lambda *a, **k: release.is_set() and real_idle(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        return release

    def _held_edit_on_a_released_job(self, text: str = "held edit") -> threading.Event:
        """Edit A gets 202 while the worker owns the job; the queue then releases the job while the
        applier is held at the barrier, so A is still pending on an idle job."""
        release = self._hold_applier()
        self._make_approvable()
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited(text, "second line"))[0], 202)
        self._finish_render(queue_id)
        time.sleep(0.6)  # the applier polls and meets the barrier
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})
        return release

    def _sql_trigger(self, sql: str) -> None:
        """A real SQLite failure inside the library database's own transaction."""
        repository_for(self.settings)
        preference_repository_for(self.settings).events()  # both schemas exist before the trigger
        with sqlite3.connect(library_database_path(self.settings)) as connection:
            connection.execute(sql)
        connection.close()

    def _job_state(self) -> bytes:
        return (self.job_dir / "job.json").read_bytes()

    def _revision_texts(self) -> list[list[str]]:
        repository = repository_for(self.settings)
        return [[segment["text"] for segment in repository.get_revision(item["id"])["payload"]["segments"]]
                for item in repository.list_revisions("job-one") if item.get("kind") == "transcript"]

    def _subtitles_contain(self, wanted: str, unwanted: str) -> None:
        for name in ("subtitles.ass", "subtitles_clipped.ass"):
            text = (self.job_dir / name).read_text(encoding="utf-8")
            self.assertIn(wanted, text, name)
            self.assertNotIn(unwanted, text, name)

    def _no_backup_left(self) -> None:
        self.assertEqual([p.name for p in self.settings.jobs_dir.iterdir()], ["job-one"])

    def _fail_revision_readback(self) -> threading.Event:
        """Codex's injection on 1b0c650: the revision INSERT is left alone and only the SELECT that reads the new
        row back fails. Set the returned event to arm it."""
        armed = threading.Event()
        original = LibraryRepository._connect

        @contextmanager
        def connect(repository):
            with original(repository) as connection:
                yield _FailingReadback(connection, armed)
        patcher = patch.object(LibraryRepository, "_connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return armed

    def _revision_history(self) -> list[tuple]:
        return [(item["id"], item["revision"], item["kind"])
                for item in repository_for(self.settings).list_revisions("job-one")]

    def _assert_one_retry_saves(self, text: str, history: list[tuple]) -> None:
        """The retry after the fault is removed adds exactly one revision, and it holds the saved edit."""
        status, body = self._save(self._edited(text, "second line"))
        self.assertEqual(status, 200, body)
        after = self._revision_history()  # newest first
        self.assertEqual(after[1:], history)
        stored = repository_for(self.settings).get_revision(after[0][0])
        self.assertEqual(body["revision"], stored)  # the response is the stored revision, same shape
        self.assertEqual([segment["text"] for segment in stored["payload"]["segments"]], [text, "second line"])
        self.assertEqual(self._texts(), [text, "second line"])
        self._subtitles_contain(text, "original line")
        self.assertIsNone(self._save_state())

    def test_save_during_managed_render_is_held_then_applied_once(self) -> None:
        queue_id = self._start_managed_render()
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 202)
        self.assertEqual(set(body), {"job", "pending"})
        self.assertIs(body["pending"], True)
        self.assertEqual(body["job"]["status"], "rendering_review")
        time.sleep(0.6)  # several applier polls while the render still owns the job
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)
        self.assertEqual(self.generated, [])

        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: self._texts() == ["edited line", "second line"]))
        self.assertTrue(self._wait_for(lambda: self._transcript_revisions() == 1))
        time.sleep(0.6)
        self.assertEqual(self._transcript_revisions(), 1)
        self.assertEqual(self.generated.count("generate_render_preview"), 1)
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertFalse(api_routes_jobs.transcript_save_is_held(load_job(self.job_dir / "job.json")))

    def test_two_saves_during_one_render_apply_the_latest_full_transcript_once(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("first edit", "second line"))[0], 202)
        self.assertEqual(self._save(self._edited("first edit", "second edit"))[0], 202)
        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: self._texts() == ["first edit", "second edit"]))
        time.sleep(0.6)
        self.assertEqual(self._transcript_revisions(), 1)
        self.assertEqual(self.generated.count("generate_render_preview"), 1)

    def test_busy_job_without_a_managed_task_still_returns_409(self) -> None:
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual((status, body), (409, {"error": BUSY_ERROR}))
        self.assertFalse(api_routes_jobs.transcript_save_is_held(load_job(self.job_dir / "job.json")))

    def test_invalid_segments_during_render_are_rejected_and_not_held(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save("not a list"), (400, {"error": "segments must be a list"}))
        self.assertEqual(self._save([{"text": "no timing"}]),
                         (400, {"error": "transcript segment 1 start/end is invalid"}))
        self.assertFalse(api_routes_jobs.transcript_save_is_held(load_job(self.job_dir / "job.json")))
        self._finish_render(queue_id)
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)

    def test_approve_waits_until_the_held_save_is_applied(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self._finish_render(queue_id, complete_queue=False)  # job reads needs_review, worker still owns the item
        status, body = self._post("/jobs/job-one/approve", {})
        self.assertEqual((status, body), (409, {"error": "a transcript save is still being applied; try again in a moment"}))
        self.queue.complete(queue_id)
        # The guard holds until the whole apply has returned, so wait for the confirmed outcome.
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._transcript_revisions(), 1)
        # Once applied, approval goes on to the existing quality gate. A transcript save always removes
        # the render outputs, so this fixture (no video) is then blocked by "render_missing", as on base.
        status, body = self._post("/jobs/job-one/approve", {})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "quality_gate_failed")
        self.assertIn("render_missing", {item["code"] for item in body["error"]["details"]["blocking"]})

    def test_save_is_held_while_the_worker_still_owns_a_job_that_reads_needs_review(self) -> None:
        # Blocker 1: the worker writes needs_review before it releases its queue item.
        queue_id = self._start_managed_render()
        self._finish_render(queue_id, complete_queue=False)
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        (self.job_dir / "review.mp4").write_bytes(b"review video being finalized")
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 202, body)
        self.assertEqual(set(body), {"job", "pending"})
        time.sleep(0.8)  # several applier polls while the queue item still says running
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"review video being finalized")
        self.assertEqual(self._transcript_revisions(), 0)
        self.assertEqual(self.generated, [])
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})

        self.queue.complete(queue_id)
        self.assertTrue(self._wait_for(lambda: self._transcript_revisions() == 1))
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)
        self.assertEqual(self.generated.count("generate_render_preview"), 1)
        self.assertFalse((self.job_dir / "review.mp4").exists())  # removed by the apply, as by any transcript save
        self.assertEqual(self._save_state(), {"state": "applied", "error": None})

    def test_second_save_while_the_worker_still_owns_the_job_replaces_the_held_edit(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("held edit", "second line"))[0], 202)
        self._finish_render(queue_id, complete_queue=False)
        status, body = self._save(self._edited("newer edit", "second line"))
        self.assertEqual(status, 202, body)
        self.queue.complete(queue_id)
        self.assertTrue(self._wait_for(lambda: self._transcript_revisions() == 1))
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["newer edit", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)

    def test_direct_save_after_release_supersedes_a_held_edit_not_yet_applied(self) -> None:
        with patch.object(api_routes_jobs, "HELD_TRANSCRIPT_POLL_SECONDS", 3.0):
            queue_id = self._start_managed_render()
            self.assertEqual(self._save(self._edited("held edit", "second line"))[0], 202)
            self._finish_render(queue_id)  # released; the applier is still in its first 3 s poll
            status, body = self._save(self._edited("newer edit", "second line"))
            self.assertEqual(status, 200, body)
            self.assertEqual(set(body), {"job", "transcript", "revision"})
            self.assertIsNone(self._save_state())
            time.sleep(3.5)  # the applier wakes, finds nothing held, and exits
        self.assertEqual(self._texts(), ["newer edit", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)
        for name in ("subtitles.ass", "subtitles_clipped.ass"):
            text = (self.job_dir / name).read_text(encoding="utf-8")
            self.assertIn("newer edit", text)
            self.assertNotIn("held edit", text)

    def test_approve_stays_blocked_while_the_held_save_is_being_applied(self) -> None:
        # Blocker 2: the guard must cover the apply itself, not only the wait before it.
        entered, release = threading.Event(), threading.Event()
        self.hooks["generate_ass_subtitles"] = lambda: (entered.set(), release.wait(15))
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self._finish_render(queue_id)
        self.assertTrue(entered.wait(10), "the applier did not reach the barrier")
        guard = (409, {"error": "a transcript save is still being applied; try again in a moment"})
        try:
            # A permissive quality gate shows that the transcript guard, not the gate, refuses approval.
            with patch.object(api_routes_jobs, "evaluate_job_quality", return_value={"blocking": []}):
                for _ in range(4):
                    self.assertEqual(self._post("/jobs/job-one/approve", {}), guard)
                    self.assertEqual(self._save_state(), {"state": "applying", "error": None})
                    time.sleep(0.2)
            self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        finally:
            release.set()
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._transcript_revisions(), 1)
        status, body = self._post("/jobs/job-one/approve", {})  # the real gate: the apply removed the render
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "quality_gate_failed")
        self.assertIn("render_missing", {item["code"] for item in body["error"]["details"]["blocking"]})

    def test_failed_held_apply_is_reported_and_a_retry_applies_everything(self) -> None:
        # Blocker 3: a failure after transcript.json was written must stay visible, never look applied.
        def fail() -> None:
            raise RuntimeError("forced subtitle failure")
        self.hooks["generate_ass_subtitles"] = fail
        self._make_approvable()
        (self.job_dir / "subtitles.ass").write_text("[Events]\nDialogue: original line | second line\n", encoding="utf-8")
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self._finish_render(queue_id)
        before = self._job_files()
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
        self.assertEqual(self._save_state(), {"state": "failed", "error": "forced subtitle failure"})
        # The failure came after transcript.json was rewritten; the save is undone completely.
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)
        self.assertEqual(self.generated, ["generate_ass_subtitles"])
        self.assertFalse(api_routes_jobs.transcript_save_is_held(load_job(self.job_dir / "job.json")))
        self.assertEqual([p.name for p in self.settings.jobs_dir.iterdir()], ["job-one"])  # no backup left

        del self.hooks["generate_ass_subtitles"]
        status, body = self._save(self._edited("edited line", "second line"))  # the retry, job now idle
        self.assertEqual(status, 200, body)
        self.assertEqual(self._transcript_revisions(), 1)
        self.assertEqual(self.generated[1:], ["generate_ass_subtitles", "generate_clipped_ass_subtitles",
                                              "generate_render_preview"])
        self.assertIsNone(self._save_state())
        for name in ("subtitles.ass", "subtitles_clipped.ass"):
            self.assertIn("edited line", (self.job_dir / name).read_text(encoding="utf-8"))

    def test_approval_after_a_restored_failure_goes_through_the_real_gate(self) -> None:
        # P1-A, second case: the gate must never pass against a half-applied edit.
        self._make_approvable()
        self._write_job("needs_review")

        def fail() -> None:
            raise RuntimeError("forced subtitle failure")
        self.hooks["generate_ass_subtitles"] = fail
        before = self._job_files()
        self.assertEqual(self._save(self._edited("edited line", "second line")), (400, {"error": "forced subtitle failure"}))
        self.assertEqual(self._job_files(), before)  # previous state fully restored, review.mp4 included
        self.assertEqual(self._transcript_revisions(), 0)
        status, body = self._post("/jobs/job-one/approve", {})  # the real gate, on consistent files
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "done")

    def test_late_failure_restores_the_removed_review_video(self) -> None:
        # The preview step runs after the render outputs were removed; a failure there restores them too.
        self._make_approvable()
        self._write_job("needs_review")

        def fail() -> None:
            raise RuntimeError("forced preview failure")
        self.hooks["generate_render_preview"] = fail
        before = self._job_files()
        self.assertEqual(self._save(self._edited("edited line", "second line")), (400, {"error": "forced preview failure"}))
        self.assertEqual(self._job_files(), before)
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"approved review video")
        self.assertEqual(self._save_state(), {"state": "failed", "error": "forced preview failure"})

    def test_failed_retry_keeps_a_queryable_failure(self) -> None:
        # P1-B: a failed retry must not erase the earlier "failed" state.
        def fail() -> None:
            raise RuntimeError("forced subtitle failure")
        self.hooks["generate_ass_subtitles"] = fail
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
        self.hooks["generate_ass_subtitles"] = lambda: (_ for _ in ()).throw(RuntimeError("retry also failed"))
        self.assertEqual(self._save(self._edited("edited line", "second line")), (400, {"error": "retry also failed"}))
        self.assertEqual(self._save_state(), {"state": "failed", "error": "retry also failed"})
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)

    def test_invalid_save_after_release_keeps_the_held_edit(self) -> None:
        # P1-B: a rejected save changes nothing, so the edit that already got 202 still applies once.
        with patch.object(api_routes_jobs, "HELD_TRANSCRIPT_POLL_SECONDS", 2.0):
            queue_id = self._start_managed_render()
            self.assertEqual(self._save(self._edited("held edit", "second line"))[0], 202)
            self._finish_render(queue_id)  # released; the applier is still in its first 2 s poll
            self.assertEqual(self._save([{"text": "no timing"}]),
                             (400, {"error": "transcript segment 1 start/end is invalid"}))
            self.assertEqual(self._save("not a list"), (400, {"error": "segments must be a list"}))
            self.assertEqual(self._save_state(), {"state": "pending", "error": None})
            self.assertEqual(self._transcript_revisions(), 0)
            self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}, 8))
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["held edit", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)

    def test_failed_direct_save_after_release_keeps_the_pending_held_edit(self) -> None:
        # Codex P1 on 9efff49: a valid B supersedes the accepted A only once B is saved.
        release = self._held_edit_on_a_released_job()
        before, state_before = self._job_files(), self._job_state()

        def fail() -> None:
            raise RuntimeError("forced subtitle failure")
        self.hooks["generate_ass_subtitles"] = fail  # B fails after its transcript.json was written
        self.assertEqual(self._save(self._edited("newer edit", "second line")),
                         (400, {"error": "forced subtitle failure"}))
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self._no_backup_left()
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})
        self.assertEqual(self._transcript_revisions(), 0)
        del self.hooks["generate_ass_subtitles"]
        release.set()
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        time.sleep(0.6)  # nothing applies a second time
        self.assertEqual(self._texts(), ["held edit", "second line"])
        self.assertEqual(self._revision_texts(), [["held edit", "second line"]])
        self._subtitles_contain("held edit", "newer edit")

    def test_successful_direct_save_after_release_replaces_the_pending_held_edit(self) -> None:
        release = self._held_edit_on_a_released_job()
        status, body = self._save(self._edited("newer edit", "second line"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["revision"]["revision"], 1)
        self.assertIsNone(self._save_state())
        release.set()
        time.sleep(0.6)  # the applier finds nothing held and exits
        self.assertIsNone(self._save_state())
        self.assertEqual(self._texts(), ["newer edit", "second line"])
        self.assertEqual(self._revision_texts(), [["newer edit", "second line"]])
        self._subtitles_contain("newer edit", "held edit")

    def test_revision_failure_on_a_direct_save_restores_everything_and_a_retry_saves_once(self) -> None:
        # Codex P1 on 9efff49: the backup is kept until the revision and the status are written.
        self._make_approvable()
        self._write_job("needs_review")
        before, state_before = self._job_files(), self._job_state()
        self._sql_trigger("CREATE TRIGGER fail_revision BEFORE INSERT ON revisions WHEN NEW.kind = 'transcript' "
                          "BEGIN SELECT RAISE(ABORT, 'injected revision failure'); END")
        self.assertEqual(self._save(self._edited("edited line", "second line")),
                         (400, {"error": "injected revision failure"}))
        self.assertEqual(self.generated, ["generate_ass_subtitles", "generate_clipped_ass_subtitles",
                                          "generate_render_preview"])  # failed after the new files existed
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"approved review video")
        self._no_backup_left()
        self.assertEqual(self._transcript_revisions(), 0)
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision failure"})
        self._sql_trigger("DROP TRIGGER fail_revision")
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 200, body)
        self.assertIsNone(self._save_state())
        self.assertEqual(self._revision_texts(), [["edited line", "second line"]])
        self._subtitles_contain("edited line", "original line")

    def test_revision_failure_on_a_held_apply_restores_everything_and_a_retry_saves_once(self) -> None:
        release = self._held_edit_on_a_released_job()
        before, state_before = self._job_files(), self._job_state()
        self._sql_trigger("CREATE TRIGGER fail_revision BEFORE INSERT ON revisions WHEN NEW.kind = 'transcript' "
                          "BEGIN SELECT RAISE(ABORT, 'injected revision failure'); END")
        release.set()
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision failure"})
        self.assertEqual(len(self.generated), 3)
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"approved review video")
        self._no_backup_left()
        self.assertEqual(self._transcript_revisions(), 0)
        self._sql_trigger("DROP TRIGGER fail_revision")
        status, body = self._save(self._edited("held edit", "second line"))  # the retry, job idle
        self.assertEqual(status, 200, body)
        self.assertEqual(self._revision_texts(), [["held edit", "second line"]])
        self._subtitles_contain("held edit", "original line")

    def test_revision_readback_failure_on_a_direct_save_leaves_the_revision_history_unchanged(self) -> None:
        # Codex P1 on 1b0c650: a failed read of the new revision must not leave that revision committed.
        self._make_approvable()
        self._write_job("needs_review")
        repository_for(self.settings).create_revision("job-one", "cuts", {"clips": []}, summary="earlier cuts save")
        before, state_before, history = self._job_files(), self._job_state(), self._revision_history()
        armed = self._fail_revision_readback()
        armed.set()
        self.assertEqual(self._save(self._edited("edited line", "second line")),
                         (400, {"error": "injected revision readback failure"}))
        armed.clear()
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"approved review video")
        self._no_backup_left()
        self.assertEqual(self._revision_history(), history)
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision readback failure"})
        self._assert_one_retry_saves("edited line", history)

    def test_revision_readback_failure_on_a_held_apply_leaves_the_revision_history_unchanged(self) -> None:
        release = self._held_edit_on_a_released_job()
        repository_for(self.settings).create_revision("job-one", "cuts", {"clips": []}, summary="earlier cuts save")
        before, state_before, history = self._job_files(), self._job_state(), self._revision_history()
        armed = self._fail_revision_readback()
        armed.set()
        release.set()
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
        armed.clear()
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision readback failure"})
        self.assertEqual(len(self.generated), 3)  # the failure came after the new files were generated
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self.assertEqual((self.job_dir / "review.mp4").read_bytes(), b"approved review video")
        self._no_backup_left()
        self.assertEqual(self._revision_history(), history)
        self._assert_one_retry_saves("held edit", history)

    def test_status_write_failure_removes_the_new_revision_and_restores_the_files(self) -> None:
        self._make_approvable()
        self._write_job("done")
        before, state_before = self._job_files(), self._job_state()
        denied = PermissionError(13, "Access is denied", "job.json")
        with patch("video_automation.jobs.write_json_atomic", side_effect=denied):
            status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 400, body)
        self.assertIn("Access is denied", body["error"])
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self._no_backup_left()
        self.assertEqual(self._transcript_revisions(), 0)
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["revision"]["revision"], 1)
        self.assertEqual(self._revision_texts(), [["edited line", "second line"]])
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")

    # --- a held save across an API restart (409 follow-up item 6) -----------------------------------------------

    def _restart_api(self) -> None:
        """What an API restart leaves: the database and the job files, nothing of the old process's memory."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for name in ("_held_transcripts", "_transcript_save_outcomes", "_transcript_save_generations",
                     "_cuts_save_generations", "_cuts_saves_applying", "_transcript_apply_locks", "_leftover_revisions"):
            getattr(api_routes_jobs, name, {}).clear()
        time.sleep(0.6)  # the old process's applier thread sees its edit gone and ends, as if the process died
        self.server = create_server(self.settings, start_queue_worker=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.queue = self.server.RequestHandlerClass.api_context.queue_repository

    def _stored_holds(self) -> list[str]:
        return [item["job_name"] for item in repository_for(self.settings).held_transcript_saves()]

    def test_held_save_survives_an_api_restart_and_is_applied_once(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self._restart_api()
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})
        self.assertEqual(self._texts(), ["original line", "second line"])
        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self.assertEqual(self._revision_texts(), [["edited line", "second line"]])
        self.assertEqual(self._stored_holds(), [])
        self._restart_api()  # nothing is resumed a second time
        time.sleep(0.6)
        self.assertIsNone(self._save_state())
        self.assertEqual(self._transcript_revisions(), 1)

    def test_stored_held_save_replaced_by_a_later_save_is_not_resumed(self) -> None:
        # The old process stopped after a later save had replaced the held edit but before it removed its copy.
        repository_for(self.settings).hold_transcript_save("job-one", self._edited("stale held edit", "second line"))
        self._write_job("needs_review")
        status, body = self._save(self._edited("later edit", "second line"))
        self.assertEqual(status, 200, body)
        self._restart_api()
        time.sleep(0.6)
        self.assertIsNone(self._save_state())
        self.assertEqual(self._texts(), ["later edit", "second line"])
        self.assertEqual(self._stored_holds(), [])
        self.assertEqual(self._transcript_revisions(), 1)

    def _stored_hold_texts(self) -> list[list[str]]:
        with sqlite3.connect(library_database_path(self.settings)) as connection:
            rows = connection.execute("SELECT segments_json FROM held_transcript_saves").fetchall()
        connection.close()
        return [[segment["text"] for segment in json.loads(row[0])] for row in rows]

    def test_held_edit_whose_copy_cannot_be_stored_is_refused_and_nothing_is_held(self) -> None:
        queue_id = self._start_managed_render()
        with patch.object(LibraryRepository, "hold_transcript_save", side_effect=sqlite3.OperationalError("disk I/O error")):
            status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 500, body)
        self.assertEqual(body["error"]["code"], "transcript_not_held")
        self.assertTrue(body["error"]["retryable"])
        self.assertIsNone(self._save_state())
        self._finish_render(queue_id)
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)
        status, body = self._save(self._edited("edited line", "second line"))  # the client retries
        self.assertEqual(status, 200, body)
        self.assertEqual(self._revision_texts(), [["edited line", "second line"]])

    def test_failed_replacement_of_a_held_edit_keeps_the_first_edit_also_after_a_restart(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edit A", "second line"))[0], 202)
        self._sql_trigger("CREATE TRIGGER fail_held_replace BEFORE UPDATE ON held_transcript_saves "
                          "BEGIN SELECT RAISE(ABORT, 'injected held-save write failure'); END")
        status, body = self._save(self._edited("edit B", "second line"))
        self._sql_trigger("DROP TRIGGER fail_held_replace")
        self.assertEqual(status, 500, body)
        self.assertEqual(body["error"]["code"], "transcript_not_held")
        self.assertEqual(self._stored_hold_texts(), [["edit A", "second line"]])  # A is intact in the database...
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})  # ...and still held here
        self._restart_api()
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})
        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._texts(), ["edit A", "second line"])
        self.assertEqual(self._revision_texts(), [["edit A", "second line"]])
        status, body = self._save(self._edited("edit B", "second line"))  # B can still be sent again
        self.assertEqual(status, 200, body)
        self.assertEqual(self._texts(), ["edit B", "second line"])

    def test_stored_replacement_of_a_held_edit_is_the_one_applied_after_a_restart(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edit A", "second line"))[0], 202)
        self.assertEqual(self._save(self._edited("edit B", "second line"))[0], 202)
        self.assertEqual(self._stored_hold_texts(), [["edit B", "second line"]])
        self._restart_api()
        self._finish_render(queue_id)
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._texts(), ["edit B", "second line"])
        self.assertEqual(self._revision_texts(), [["edit B", "second line"]])
        self.assertEqual(self._stored_hold_texts(), [])

    # --- the status write and a revision delete both failing (409 follow-up item 7, review blocker 3) ------------
    # The status is written inside the revision's transaction, so a failed status write leaves no revision and
    # nothing has to be deleted: a delete that would fail too can no longer leave history behind.

    def _status_write_fault(self):
        return patch("video_automation.jobs.write_json_atomic",
                     side_effect=PermissionError(13, "Access is denied", "job.json"))

    def _delete_fault(self):
        return patch.object(LibraryRepository, "delete_revision",
                            side_effect=sqlite3.OperationalError("injected revision delete failure"))

    def _earlier_valid_save(self) -> list[tuple]:
        self._write_job("needs_review")
        status, body = self._save(self._edited("earlier edit", "second line"))
        self.assertEqual(status, 200, body)
        return self._revision_history()

    def _assert_saved_once(self, text: str, earlier: list[tuple]) -> None:
        """The edit is saved, the earlier history is kept, and exactly one valid, restorable revision holds it."""
        after = self._revision_history()  # newest first
        self.assertEqual(after[1:], earlier)
        stored = repository_for(self.settings).get_revision(after[0][0])
        self.assertEqual([segment["text"] for segment in stored["payload"]["segments"]], [text, "second line"])
        self.assertEqual(self._texts(), [text, "second line"])
        self._subtitles_contain(text, "earlier edit")
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        status, body = self._save(stored["payload"]["segments"])  # what the revision panel's Restore sends
        self.assertEqual(status, 200, body)
        self.assertEqual(self._texts(), [text, "second line"])

    def test_double_fault_on_a_direct_save_leaves_no_revision_and_a_retry_saves_once(self) -> None:
        earlier = self._earlier_valid_save()
        before, state_before = self._job_files(), self._job_state()
        with self._delete_fault() as deleter:
            with self._status_write_fault():
                for attempt in ("double fault", "retry while both writes still fail"):
                    status, body = self._save(self._edited("edited line", "second line"))
                    self.assertEqual((status, body), (400, {"error": "[Errno 13] Access is denied: 'job.json'"}), attempt)
                    self.assertEqual(self._revision_history(), earlier, attempt)  # nothing committed
                    self.assertEqual(self._job_files(), before, attempt)  # transcript, derived files, preview
                    self.assertEqual(self._job_state(), state_before, attempt)
                    self._no_backup_left()
            status, body = self._save(self._edited("edited line", "second line"))  # deletes still fail
            self.assertEqual(status, 200, body)
            deleter.assert_not_called()
        self._assert_saved_once("edited line", earlier)

    def test_double_fault_on_a_held_apply_leaves_no_revision_and_a_retry_saves_once(self) -> None:
        earlier = self._revision_history()
        release = self._held_edit_on_a_released_job()  # held edit pending on an idle job, applier at the barrier
        before, state_before = self._job_files(), self._job_state()
        with self._delete_fault() as deleter:
            with self._status_write_fault():
                release.set()
                self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
                self.assertEqual(self._save_state(), {"state": "failed", "error": "[Errno 13] Access is denied: 'job.json'"})
                status, body = self._save(self._edited("held edit", "second line"))  # retry, both still failing
                self.assertEqual(status, 400, body)
            self.assertEqual(self._revision_history(), earlier)
            self.assertEqual(self._job_files(), before)
            self.assertEqual(self._job_state(), state_before)
            status, body = self._save(self._edited("held edit", "second line"))  # deletes still fail
            self.assertEqual(status, 200, body)
            deleter.assert_not_called()
        self.assertEqual(self._revision_texts(), [["held edit", "second line"]])

    def test_double_fault_then_an_api_restart_and_a_retry_saves_once(self) -> None:
        for held in (False, True):
            with self.subTest(held=held):
                earlier = self._earlier_valid_save() if not held else self._revision_history()
                if held:
                    release = self._held_edit_on_a_released_job("held edit")
                with self._delete_fault(), self._status_write_fault():
                    if held:
                        release.set()
                        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
                    else:
                        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 400)
                self.assertEqual(self._revision_history(), earlier)
                self._restart_api()  # database writes work again; the old process's memory is gone
                text = "held edit" if held else "edited line"
                status, body = self._save(self._edited(text, "second line"))
                self.assertEqual(status, 200, body)
                self._assert_saved_once(text, earlier)
                (self.job_dir / "transcript.json").write_text(json.dumps({"segments": ORIGINAL}), encoding="utf-8")

    def test_a_saved_edit_publishes_its_job_event_once_its_revision_is_committed(self) -> None:
        from video_automation import events
        self._write_job("needs_review")
        published: list[tuple] = []
        real_store = events._publish_database_event

        def store(event_type, payload):
            if event_type == "job":
                with sqlite3.connect(library_database_path(self.settings), timeout=1) as connection:
                    visible = connection.execute("SELECT COUNT(*) FROM revisions WHERE job_name = 'job-one'").fetchone()[0]
                connection.close()
                published.append((payload.get("status"), visible))
            return real_store(event_type, payload)

        start = events.current_event_id()
        with patch.object(events, "_publish_database_event", side_effect=store):
            started = time.monotonic()
            status, body = self._save(self._edited("edited line", "second line"))
            seconds = time.monotonic() - started
        self.assertEqual(status, 200, body)
        self.assertLess(seconds, 5.0)  # an event published inside the revision transaction would wait 10 s
        self.assertEqual(published, [("needs_review", 1)])  # once, and the revision is already visible
        stored = [event.payload.get("status") for event in events.wait_for_events(start, timeout_seconds=0.5)
                  if event.type == "job"]
        self.assertEqual(stored, ["needs_review"])

    def test_failed_commit_after_the_status_write_puts_job_json_back_and_keeps_no_revision(self) -> None:
        earlier = self._earlier_valid_save()
        before, state_before = self._job_files(), self._job_state()
        armed = threading.Event()
        real_connect = sqlite3.connect

        class CommitFailsAfterRevisionInsert(sqlite3.Connection):
            def execute(self, sql, *args):
                if "INSERT INTO revisions" in sql:
                    self.inserted_revision = True
                return super().execute(sql, *args)

            def commit(self):
                if armed.is_set() and getattr(self, "inserted_revision", False):
                    raise sqlite3.OperationalError("injected commit failure")
                return super().commit()

        with patch("sqlite3.connect", side_effect=lambda *a, **k: real_connect(*a, factory=CommitFailsAfterRevisionInsert, **k)):
            armed.set()
            status, body = self._save(self._edited("edited line", "second line"))
            armed.clear()
        self.assertEqual((status, body), (400, {"error": "injected commit failure"}))
        self.assertEqual(self._revision_history(), earlier)
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)  # the status was written, then put back
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 200, body)
        self._assert_saved_once("edited line", earlier)

    # --- a save whose API process ends mid-way (review blocker 4) -----------------------------------------------
    # A process that ends runs neither the backup's restore nor its discard, and its open SQLite transaction is
    # never committed. These tests stop the save at the point with both disabled, then start a new API.

    def _interrupted_save(self, point: str, text: str = "edited line") -> None:
        class ProcessEnded(RuntimeError):
            pass

        def end(*_args, **_kwargs):
            raise ProcessEnded(f"the API process ended at {point}")
        real_set_status = api_routes_jobs.Job.set_status

        def set_status_then_end(job, status):
            real_set_status(job, status)
            if status == "needs_review":
                end()  # job.json is written; the revision transaction is still open
        patches = [patch.object(api_routes_jobs._TranscriptFilesBackup, "restore", lambda backup: None)]
        if point == "before_commit":
            patches.append(patch.object(api_routes_jobs.Job, "set_status", set_status_then_end))
        elif point == "after_commit":
            patches.append(patch.object(api_routes_jobs._TranscriptFilesBackup, "discard", end))
        else:
            self.hooks["generate_render_preview"] = end  # transcript and subtitles rewritten, outputs moved away
        for item in patches:
            item.start()
        try:
            status, body = self._save(self._edited(text, "second line"))
            self.assertEqual(status, 400, body)  # the client sees the request fail
        finally:
            for item in patches:
                item.stop()
            self.hooks.pop("generate_render_preview", None)
        self.assertEqual(len([p for p in self.settings.jobs_dir.iterdir() if p.name.startswith(".")]), 1)

    def test_save_interrupted_before_its_revision_commits_is_rolled_back_at_the_next_start(self) -> None:
        for point in ("before_commit", "in_files"):
            with self.subTest(point=point):
                earlier = self._earlier_valid_save()
                (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
                before, state_before = self._job_files(), self._job_state()
                self._interrupted_save(point)
                self.assertFalse((self.job_dir / "review.mp4").exists())  # what the old process left
                self._restart_api()
                self.assertEqual(self._job_files(), before)  # transcript, subtitles, cuts, preview, review.mp4
                self.assertEqual(self._job_state(), state_before)
                self.assertEqual(self._revision_history(), earlier)  # the attempt added no revision
                self._no_backup_left()
                status, body = self._save(self._edited("edited line", "second line"))  # explicit retry
                self.assertEqual(status, 200, body)
                self._assert_saved_once("edited line", earlier)
                self._restart_api()
                self.assertEqual(len(self._revision_history()), len(earlier) + 2)  # the retry and the restore check
                (self.job_dir / "transcript.json").write_text(json.dumps({"segments": ORIGINAL}), encoding="utf-8")

    def test_save_interrupted_after_its_revision_committed_is_kept_at_the_next_start(self) -> None:
        earlier = self._earlier_valid_save()
        (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
        self._interrupted_save("after_commit")
        self._restart_api()
        after = self._revision_history()
        self.assertEqual(after[1:], earlier)
        stored = repository_for(self.settings).get_revision(after[0][0])
        self.assertEqual([segment["text"] for segment in stored["payload"]["segments"]], ["edited line", "second line"])
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self._subtitles_contain("edited line", "earlier edit")
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertFalse((self.job_dir / "review.mp4").exists())  # removed by the save, as by any completed save
        self._no_backup_left()
        files, state = self._job_files(), self._job_state()
        self._restart_api()  # a second restart changes nothing
        self.assertEqual(self._revision_history(), after)
        self.assertEqual((self._job_files(), self._job_state()), (files, state))

    def test_backup_left_without_its_manifest_is_dropped_and_a_moved_video_is_put_back(self) -> None:
        self._write_job("needs_review")
        before = self._job_files()
        incomplete = self.settings.jobs_dir / ".job-one.transcript-save-0123"  # ended while copying files
        incomplete.mkdir()
        (incomplete / "transcript.json").write_text("{}", encoding="utf-8")
        legacy = self.settings.jobs_dir / ".job-one.transcript-save-4567"  # an older build moved review.mp4 here
        legacy.mkdir()
        (legacy / "review.mp4").write_bytes(b"old review video")
        self._restart_api()
        self._no_backup_left()
        self.assertEqual(self._job_files(), dict(before, **{"review.mp4": b"old review video"}))

    # --- a held edit whose apply failed or was cut short is not applied again on its own (review blocker 5) ------

    def _stored_hold_states(self) -> list[str]:
        with sqlite3.connect(library_database_path(self.settings)) as connection:
            rows = connection.execute("SELECT state FROM held_transcript_saves").fetchall()
        connection.close()
        return [row[0] for row in rows]

    def _assert_unapplied(self, before: dict, state_before: bytes, history: list[tuple]) -> None:
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._job_files(), before)
        self.assertEqual(self._job_state(), state_before)
        self.assertEqual(self._revision_history(), history)

    def test_held_edit_whose_apply_failed_is_not_applied_after_a_restart(self) -> None:
        release = self._held_edit_on_a_released_job("held edit")
        before, state_before, history = self._job_files(), self._job_state(), self._revision_history()
        self._sql_trigger("CREATE TRIGGER fail_revision_insert BEFORE INSERT ON revisions WHEN NEW.kind = 'transcript' "
                          "BEGIN SELECT RAISE(ABORT, 'injected revision insert failure'); END")
        self._sql_trigger("CREATE TRIGGER fail_held_delete BEFORE DELETE ON held_transcript_saves "
                          "BEGIN SELECT RAISE(ABORT, 'injected held-save delete failure'); END")
        release.set()
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") == "failed"))
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision insert failure"})
        self._assert_unapplied(before, state_before, history)
        self._sql_trigger("DROP TRIGGER fail_revision_insert")
        self._sql_trigger("DROP TRIGGER fail_held_delete")  # database writes work again
        self._restart_api()
        time.sleep(1.0)  # the new API settles and polls; no save request is sent
        self.assertEqual(self._save_state(), {"state": "failed", "error": "injected revision insert failure"})
        self._assert_unapplied(before, state_before, history)
        self.assertEqual(self._stored_hold_states(), ["failed"])
        status, body = self._save(self._edited("held edit", "second line"))  # the user retries
        self.assertEqual(status, 200, body)
        self.assertIsNone(self._save_state())
        self.assertEqual(self._stored_hold_states(), [])
        self._assert_saved_once("held edit", history)

    def test_held_edit_cut_short_while_applying_is_reported_failed_after_a_restart(self) -> None:
        class ProcessEnded(BaseException):  # not caught by the applier: its thread ends as with the process
            pass
        release = self._held_edit_on_a_released_job("held edit")
        before, state_before, history = self._job_files(), self._job_state(), self._revision_history()
        with patch.object(api_routes_jobs, "apply_transcript_save", side_effect=ProcessEnded()), \
                patch("threading.excepthook", lambda _args: None):  # the applier thread ending is intended here
            release.set()
            self.assertTrue(self._wait_for(lambda: self._stored_hold_states() == ["applying"]))
            time.sleep(0.3)
        self._restart_api()
        time.sleep(1.0)
        self.assertEqual(self._save_state(), {"state": "failed", "error": api_routes_jobs.HELD_APPLY_INTERRUPTED})
        self._assert_unapplied(before, state_before, history)
        status, body = self._save(self._edited("held edit", "second line"))
        self.assertEqual(status, 200, body)
        self._assert_saved_once("held edit", history)

    def test_held_edit_is_applied_only_once_the_start_of_its_apply_can_be_recorded(self) -> None:
        release = self._held_edit_on_a_released_job("held edit")
        self._sql_trigger("CREATE TRIGGER fail_held_update BEFORE UPDATE ON held_transcript_saves "
                          "BEGIN SELECT RAISE(ABORT, 'injected held-save update failure'); END")
        release.set()
        time.sleep(1.0)
        self.assertEqual(self._save_state(), {"state": "pending", "error": None})  # not tried, not failed
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.assertEqual(self._transcript_revisions(), 0)
        self._sql_trigger("DROP TRIGGER fail_held_update")
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._revision_texts(), [["held edit", "second line"]])
        self.assertEqual(self._stored_hold_states(), [])

    def test_interrupted_save_is_settled_only_once_the_database_can_be_read(self) -> None:
        earlier = self._earlier_valid_save()
        before, state_before = self._job_files(), self._job_state()
        self._interrupted_save("before_commit")
        with patch.object(LibraryRepository, "get_revision", side_effect=sqlite3.OperationalError("database is locked")):
            self._restart_api()
        self.assertEqual(len([p for p in self.settings.jobs_dir.iterdir() if p.name.startswith(".")]), 1)  # kept
        self._restart_api()
        self.assertEqual((self._job_files(), self._job_state()), (before, state_before))
        self.assertEqual(self._revision_history(), earlier)
        self._no_backup_left()

    # --- review round 4: a backup cut short, an old backup and a later save, an API process that cannot bind ----

    def _full_disk_while_copying(self, name: str):
        """The save backup's copy of `name` gets one byte onto the disk, then the write fails as on a full disk."""
        real_write_bytes = Path.write_bytes

        def write_bytes(path: Path, data: bytes) -> int:
            if api_routes_jobs._SAVE_BACKUP_MARK in path.parent.name and path.name == name:
                with open(path, "wb") as handle:
                    handle.write(data[:1])
                raise OSError(errno.ENOSPC, "No space left on device", str(path))
            return real_write_bytes(path, data)
        return patch.object(Path, "write_bytes", write_bytes)

    def test_backup_cut_short_by_a_full_disk_changes_nothing_and_a_retry_saves_once(self) -> None:
        for name, folder_stays in (("transcript.json", False), ("job.json", False), ("job.json", True)):
            with self.subTest(copy=name, folder_stays=folder_stays):
                earlier = self._earlier_valid_save()
                (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
                before, state_before = self._job_files(), self._job_state()
                folder_fault = (patch.object(api_routes_jobs.shutil, "rmtree", side_effect=PermissionError(13, "denied"))
                                if folder_stays else contextlib.nullcontext())
                with self._full_disk_while_copying(name), folder_fault:
                    status, body = self._save(self._edited("edited line", "second line"))
                self.assertEqual(status, 400, body)
                self.assertIn("No space left on device", body["error"])
                self.assertEqual(self._job_files(), before)  # transcript, subtitles, preview, review.mp4
                self.assertEqual(self._job_state(), state_before)
                self.assertEqual(self._revision_history(), earlier)
                hidden = [p for p in self.settings.jobs_dir.iterdir() if p.name.startswith(".")]
                self.assertEqual(len(hidden), 1 if folder_stays else 0)
                self._restart_api()
                self.assertEqual((self._job_files(), self._job_state()), (before, state_before))
                self.assertEqual(self._revision_history(), earlier)
                self._no_backup_left()
                status, body = self._save(self._edited("edited line", "second line"))  # no fault now: the retry
                self.assertEqual(status, 200, body)
                self._assert_saved_once("edited line", earlier)
                (self.job_dir / "transcript.json").write_text(json.dumps({"segments": ORIGINAL}), encoding="utf-8")

    def test_save_left_unsettled_at_start_is_settled_before_a_later_change_and_never_put_back_over_it(self) -> None:
        earlier = self._earlier_valid_save()
        (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
        before, state_before = self._job_files(), self._job_state()
        self._interrupted_save("before_commit", "interrupted edit")
        refused = (503, {"error": {"code": "save_not_settled", "message": api_routes_jobs.SAVE_NOT_SETTLED,
                                   "retryable": True}})
        with patch.object(LibraryRepository, "get_revision", side_effect=sqlite3.OperationalError("database is locked")):
            self._restart_api()  # the revision lookup fails: the backup stays
            left = (self._job_files(), self._job_state())
            self.assertEqual(self._texts(), ["interrupted edit", "second line"])
            not_blocking = {"blocking": False, "status": "pass", "checks": []}
            with patch.object(api_routes_jobs, "evaluate_job_quality", return_value=not_blocking):
                for label, path, payload in (
                    ("transcript", "/jobs/job-one/transcript", {"segments": self._edited("later edit", "second line")}),
                    ("cuts", "/jobs/job-one/cuts", {"clips": self.CLIPS}),
                    ("rerun", "/jobs/job-one/rerun", {"stage": "render_review"}),
                    ("approve", "/jobs/job-one/approve", {}),
                ):
                    self.assertEqual(self._post(path, payload), refused, label)
                    self.assertEqual((self._job_files(), self._job_state()), left, label)
            self.assertEqual(self._revision_history(), earlier)
            self.assertIsNone(self.queue.get_by_job("job-one"))
        status, body = self._save(self._edited("later edit", "second line"))  # the database can be read again
        self.assertEqual(status, 200, body)
        self._no_backup_left()
        after = self._revision_history()
        self.assertEqual(after[1:], earlier)  # the interrupted save added nothing
        saved = (self._job_files(), self._job_state())
        self.assertNotIn("review.mp4", saved[0])  # put back by the settle, then removed by the later save
        for restart in ("first restart", "second restart"):
            self._restart_api()
            self.assertEqual((self._job_files(), self._job_state()), saved, restart)
            self.assertEqual(self._revision_history(), after, restart)
            stored = repository_for(self.settings).get_revision(after[0][0])
            self.assertEqual(stored["payload"]["segments"],
                             json.loads((self.job_dir / "transcript.json").read_text(encoding="utf-8"))["segments"])
            self.assertEqual(self._texts(), ["later edit", "second line"])
            self._subtitles_contain("later edit", "interrupted edit")
            self.assertIn("later edit", (self.job_dir / "render_preview.json").read_text(encoding="utf-8"))
            self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertNotEqual(saved, (before, state_before))

    def test_held_edit_waits_for_an_unsettled_save_and_is_applied_once_it_is_settled(self) -> None:
        earlier = self._earlier_valid_save()
        self._interrupted_save("before_commit", "interrupted edit")
        with patch.object(LibraryRepository, "get_revision", side_effect=sqlite3.OperationalError("database is locked")):
            self._restart_api()
            queue_id = self._start_managed_render()  # a managed task owns the job (it changes no files here)
            self.assertEqual(self._save(self._edited("held edit", "second line"))[0], 202)
            self.queue.complete(queue_id)  # released: the applier finds the job idle, but the old save is unsettled
            time.sleep(1.0)
            self.assertEqual(self._save_state(), {"state": "pending", "error": None})  # not tried, not failed
            self.assertEqual(self._texts(), ["interrupted edit", "second line"])
            self.assertEqual(self._stored_hold_states(), ["pending"])
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self._no_backup_left()
        self._assert_saved_once("held edit", earlier)

    def test_api_that_cannot_bind_its_port_leaves_another_processs_running_save_alone(self) -> None:
        earlier = self._earlier_valid_save()
        (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
        entered, release = threading.Event(), threading.Event()
        real_record = api_routes_jobs._record_revision_and_status

        def paused_record(*args, **kwargs):
            entered.set()  # backup written, job files rewritten, revision not committed yet
            release.wait(15)
            return real_record(*args, **kwargs)
        result: dict = {}
        with patch.object(api_routes_jobs, "_record_revision_and_status", side_effect=paused_record):
            saver = threading.Thread(
                target=lambda: result.setdefault("response", self._save(self._edited("edited line", "second line"))),
                daemon=True,
            )
            saver.start()
            try:
                self.assertTrue(entered.wait(10), "the save did not reach its revision")
                folders = [p for p in self.settings.jobs_dir.iterdir() if p.name.startswith(".")]
                self.assertEqual(len(folders), 1)
                snapshot = lambda: ({p.name: p.read_bytes() for p in folders[0].iterdir()  # noqa: E731
                                     if p.name != api_routes_jobs._SAVE_BACKUP_OWNER},
                                    self._job_files(), self._job_state())
                in_flight = snapshot()
                self.assertEqual(self._texts(), ["edited line", "second line"])
                self.assertNotIn("review.mp4", in_flight[1])  # moved into the backup
                occupied = SimpleNamespace(**dict(vars(self.settings), api_port=self.server.server_address[1]))
                with self.assertRaises(OSError):  # a second API on the same jobs and the same, occupied port
                    create_server(occupied, start_queue_worker=False)
                self.assertEqual(snapshot(), in_flight)
                api_routes_jobs.recover_interrupted_saves(self.settings)  # one that did bind (another port)
                self.assertEqual(snapshot(), in_flight)
            finally:
                release.set()
                saver.join(10)
        status, body = result["response"]
        self.assertEqual(status, 200, body)
        after = self._revision_history()
        self.assertEqual(after[1:], earlier)  # exactly one new revision
        stored = repository_for(self.settings).get_revision(after[0][0])
        self.assertEqual(stored["payload"]["segments"],
                         json.loads((self.job_dir / "transcript.json").read_text(encoding="utf-8"))["segments"])
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self._subtitles_contain("edited line", "earlier edit")
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self._no_backup_left()

    # --- review round 5: queue actions over an unsettled save; two API processes on one jobs folder ------------

    def test_queue_actions_and_job_changes_wait_for_an_unsettled_save(self) -> None:
        earlier = self._earlier_valid_save()
        (self.job_dir / "review.mp4").write_bytes(b"rendered review video")
        queue_id = self._start_managed_render()
        self.queue.complete(queue_id)  # the review render that a stage retry would run again
        before, state_before = self._job_files(), self._job_state()
        self._interrupted_save("before_commit", "interrupted edit")
        refused = (503, {"error": {"code": "save_not_settled", "message": api_routes_jobs.SAVE_NOT_SETTLED,
                                   "retryable": True}})
        with patch.object(LibraryRepository, "get_revision", side_effect=sqlite3.OperationalError("database is locked")):
            self._restart_api()  # the backup stays
            left = (self._job_files(), self._job_state())
            completed = self.queue.get(queue_id)
            self.assertEqual(self._post(f"/api/v1/queue/{queue_id}/retry-stage", {"stage": "render_review"}), refused)
            self.assertEqual(self.queue.get(queue_id), completed)  # not pending: no worker can start the stage
            with sqlite3.connect(library_database_path(self.settings)) as connection:
                connection.execute("UPDATE task_queue SET status = 'paused' WHERE id = ?", (queue_id,))
            connection.close()
            self.assertEqual(self._post(f"/api/v1/queue/{queue_id}/resume", {}), refused)
            self.assertEqual(self.queue.get(queue_id)["status"], "paused")
            with sqlite3.connect(library_database_path(self.settings)) as connection:
                connection.execute("UPDATE task_queue SET status = 'completed' WHERE id = ?", (queue_id,))
            connection.close()
            for path, payload in (("/jobs/job-one/clip-feedback", {"action": "keep", "clip_key": "0-10"}),
                                  ("/jobs/job-one/metadata", {"title": "a title"})):
                self.assertEqual(self._post(path, payload), refused, path)  # any change to the job waits too
            self.assertEqual((self._job_files(), self._job_state()), left)
            self.assertEqual(self._revision_history(), earlier)
        status, body = self._post(f"/api/v1/queue/{queue_id}/retry-stage", {"stage": "render_review"})
        self.assertEqual(status, 200, body)  # lookups work again: settled first, then queued
        self._no_backup_left()
        self.assertEqual(self._job_files(), before)  # the interrupted save was put back, review.mp4 included
        self.assertEqual(self.queue.get(queue_id)["status"], "pending")
        self.assertEqual(self.queue.get(queue_id)["retry_stage"], "render_review")
        self.assertEqual(load_job(self.job_dir / "job.json").status, "queued")
        queued = (self._job_files(), self._job_state())
        self._restart_api()  # nothing is left to put back over the queued render
        self.assertEqual((self._job_files(), self._job_state()), queued)
        self.assertNotEqual(state_before, queued[1])

    def _store_as_another_process(self, text: str) -> str:
        """What another API process on the same jobs folder does when it accepts a held edit: store it."""
        return repository_for(self.settings).hold_transcript_save("job-one", self._edited(text, "second line"))

    def _apply_as_another_process(self, text: str, hold_id: str) -> None:
        """What that process's applier then does (under the job's save lock, which is cross-process): claim, apply,
        forget."""
        repository = repository_for(self.settings)
        with api_routes_jobs._transcript_apply_lock(str(self.job_dir.resolve())):
            self.assertTrue(repository.claim_held_transcript_save("job-one", hold_id))
            api_routes_jobs.apply_transcript_save(self.settings, load_job(self.job_dir / "job.json"),
                                                  self._edited(text, "second line"))
            repository.drop_held_transcript_save("job-one", hold_id)

    def test_held_edit_that_another_process_replaced_and_applied_is_dropped_not_applied(self) -> None:
        earlier = self._earlier_valid_save()
        release = self._held_edit_on_a_released_job("edit A")  # this process holds A, its applier waits
        hold_b = self._store_as_another_process("edit B")
        self._apply_as_another_process("edit B", hold_b)
        self.assertEqual(self._texts(), ["edit B", "second line"])
        history_with_b = self._revision_history()
        self.assertEqual(history_with_b[1:], earlier)
        release.set()
        self.assertTrue(self._wait_for(lambda: self._save_state() is None))  # A dropped, not applied, not failed
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["edit B", "second line"])
        self._subtitles_contain("edit B", "edit A")
        self.assertEqual(self._revision_history(), history_with_b)  # one revision for B, none for A
        stored = repository_for(self.settings).get_revision(history_with_b[0][0])
        self.assertEqual([segment["text"] for segment in stored["payload"]["segments"]], ["edit B", "second line"])
        self.assertEqual(self._stored_holds(), [])
        self._restart_api()
        time.sleep(1.0)
        self.assertEqual(self._texts(), ["edit B", "second line"])
        self.assertEqual(self._revision_history(), history_with_b)
        self._assert_saved_once("edit B", earlier)  # B is valid and restorable

    def test_held_edit_superseded_by_a_save_in_another_process_is_dropped_with_its_stored_copy(self) -> None:
        earlier = self._earlier_valid_save()
        release = self._held_edit_on_a_released_job("edit A")
        with api_routes_jobs._transcript_apply_lock(str(self.job_dir.resolve())):  # another process saves C
            api_routes_jobs.apply_transcript_save(self.settings, load_job(self.job_dir / "job.json"),
                                                  self._edited("edit C", "second line"))
        self.assertEqual(self._stored_holds(), ["job-one"])  # A is still stored there, now superseded
        history_with_c = self._revision_history()
        release.set()
        self.assertTrue(self._wait_for(lambda: self._save_state() is None and self._stored_holds() == []))
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["edit C", "second line"])
        self.assertEqual(self._revision_history(), history_with_c)
        self.assertEqual(history_with_c[1:], earlier)

    def test_job_save_lock_also_excludes_another_process(self) -> None:
        self._write_job("needs_review")
        lock_path = self.settings.jobs_dir.parent / api_routes_jobs._SAVE_LOCKS_FOLDER / "job-one.lock"
        go = Path(self.temp_dir.name) / "release-lock"
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, time, pathlib\n"
             "from video_automation.resources import CrossProcessFileLock\n"
             "lock = CrossProcessFileLock(pathlib.Path(sys.argv[1])); lock.acquire()\n"
             "print('held', flush=True)\n"
             "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
             "lock.release()\n",
             str(lock_path), str(go)],
            stdout=subprocess.PIPE, text=True, cwd=str(Path(api_routes_jobs.__file__).parents[1]),
        )
        result: dict = {}
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            saver = threading.Thread(
                target=lambda: result.setdefault("response", self._save(self._edited("edited line", "second line"))),
                daemon=True,
            )
            saver.start()
            saver.join(1.0)
            self.assertTrue(saver.is_alive(), "the save ran while another process held the job's save lock")
            self.assertEqual(self._texts(), ["original line", "second line"])
        finally:
            go.write_text("go", encoding="utf-8")  # the other process gives the lock up (and ends) in every case
            holder.wait(10)
            holder.stdout.close()
        saver.join(10)
        self.assertEqual(result["response"][0], 200, result["response"][1])
        self.assertEqual(self._texts(), ["edited line", "second line"])

    # --- review round 6: an API's start drops only the stored edit it read ------------------------------------

    def _stored_hold_rows(self) -> list[tuple]:
        return [(row["hold_id"], row["state"], [segment["text"] for segment in row["segments"]])
                for row in repository_for(self.settings).held_transcript_saves()]

    def test_start_dropping_a_superseded_edit_leaves_a_newer_edit_another_process_stored(self) -> None:
        earlier = self._earlier_valid_save()
        repository = repository_for(self.settings)
        hold_a = repository.hold_transcript_save("job-one", self._edited("edit A", "second line"))
        with sqlite3.connect(library_database_path(self.settings)) as connection:  # a revision since A: superseded
            connection.execute("UPDATE held_transcript_saves SET base_revision_id = 'revision_older' WHERE hold_id = ?",
                               (hold_a,))
        connection.close()
        real_read, real_hold = LibraryRepository.held_transcript_saves, LibraryRepository.hold_transcript_save
        hold_b: dict = {}

        def read_then_another_process_stores_b(repo):
            rows = real_read(repo)  # this API's start has read A (superseded) ...
            hold_b["id"] = real_hold(repo, "job-one", self._edited("edit B", "second line"))  # ... then B is stored
            return rows
        with patch.object(LibraryRepository, "held_transcript_saves", read_then_another_process_stores_b):
            self._restart_api()  # its cleanup of A runs after B replaced A in the database
        self.assertNotEqual(hold_b["id"], hold_a)
        self.assertEqual(self._stored_hold_rows(), [(hold_b["id"], "pending", ["edit B", "second line"])])
        self.assertEqual(self._texts(), ["earlier edit", "second line"])
        self._restart_api()  # the next start holds B again and applies it once
        self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        self.assertEqual(self._stored_hold_rows(), [])
        history = self._revision_history()
        self.assertEqual(history[1:], earlier)  # exactly one revision for B
        stored = repository.get_revision(history[0][0])
        self.assertEqual(stored["payload"]["segments"],
                         json.loads((self.job_dir / "transcript.json").read_text(encoding="utf-8"))["segments"])
        self._subtitles_contain("edit B", "edit A")
        self._restart_api()
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["edit B", "second line"])  # A stays unapplied
        self.assertEqual(self._revision_history(), history)
        self._assert_saved_once("edit B", earlier)  # valid and restorable

    def _fail_the_second_correction(self) -> None:
        # The first subtitle correction is stored, the second fails: a partial preference write.
        self._sql_trigger(
            "CREATE TRIGGER fail_correction BEFORE INSERT ON preference_events WHEN NEW.kind = 'subtitle_correction' "
            "AND EXISTS (SELECT 1 FROM preference_events WHERE kind = 'subtitle_correction') "
            "BEGIN SELECT RAISE(ABORT, 'injected preference failure'); END")

    def _corrections(self) -> int:
        return sum(1 for event in preference_repository_for(self.settings).events()
                   if event["kind"] == "subtitle_correction")

    def test_preference_failure_after_a_direct_save_still_reports_the_committed_save(self) -> None:
        # Preference hints are best-effort: the edit, its outputs and its single revision are already saved.
        self._write_job("needs_review")
        self._fail_the_second_correction()
        status, body = self._save(self._edited("edited line", "edited second"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["revision"]["revision"], 1)
        self.assertIsNone(self._save_state())
        self.assertEqual(self._texts(), ["edited line", "edited second"])
        self.assertEqual(self._revision_texts(), [["edited line", "edited second"]])
        self.assertEqual(self._corrections(), 1)
        self._subtitles_contain("edited second", "original line")
        self._no_backup_left()

    def test_preference_failure_after_a_held_apply_still_reports_it_applied(self) -> None:
        release = self._hold_applier()
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "edited second"))[0], 202)
        self._finish_render(queue_id)
        self._fail_the_second_correction()
        release.set()
        # One read per poll, and that read is the one tested: two GETs need not see the same answer (on Windows a
        # read of job.json can fail while the apply replaces it, and the route then answers 404 without a state).
        self.assertTrue(self._wait_for(lambda: (self._save_state() or {}).get("state") in {"applied", "failed"}))
        self.assertEqual(self._save_state(), {"state": "applied", "error": None})
        self.assertEqual(self._texts(), ["edited line", "edited second"])
        self.assertEqual(self._revision_texts(), [["edited line", "edited second"]])
        self._subtitles_contain("edited second", "original line")

    def test_approval_paused_after_the_gate_does_not_commit_over_a_held_save(self) -> None:
        # P1-A, first case: approve passed the real gate, then a save was accepted and applied.
        self._make_approvable()
        queue_id = self._start_managed_render()
        self._finish_render(queue_id, complete_queue=False)  # job reads needs_review; the worker owns it
        entered, release = threading.Event(), threading.Event()
        approval = self._approve_in_thread(entered, release)
        self.assertTrue(entered.wait(10), "approval did not reach the barrier")
        try:
            self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
            self.queue.complete(queue_id)
            self.assertTrue(self._wait_for(lambda: self._save_state() == {"state": "applied", "error": None}))
        finally:
            release.set()
        approval["thread"].join(10)
        approval["patcher"].stop()
        self.assertEqual(approval["response"],
                         (409, {"error": "the transcript was saved during approval; review the job and approve again"}))
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)
        status, body = self._post("/jobs/job-one/approve", {})  # the usual gate: the apply removed the video
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "quality_gate_failed")
        self.assertIn("render_missing", {item["code"] for item in body["error"]["details"]["blocking"]})

    def test_approval_paused_after_the_gate_does_not_commit_over_a_direct_save(self) -> None:
        self._make_approvable()
        self._write_job("needs_review")
        entered, release = threading.Event(), threading.Event()
        approval = self._approve_in_thread(entered, release)
        self.assertTrue(entered.wait(10), "approval did not reach the barrier")
        try:
            status, body = self._save(self._edited("edited line", "second line"))  # not blocked by approval
            self.assertEqual(status, 200, body)
        finally:
            release.set()
        approval["thread"].join(10)
        approval["patcher"].stop()
        self.assertEqual(approval["response"],
                         (409, {"error": "the transcript was saved during approval; review the job and approve again"}))
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertFalse((self.job_dir / "review.mp4").exists())

    def test_approval_without_a_concurrent_save_still_commits(self) -> None:
        self._make_approvable()
        self._write_job("needs_review")
        entered, release = threading.Event(), threading.Event()
        approval = self._approve_in_thread(entered, release)
        self.assertTrue(entered.wait(10))
        release.set()
        approval["thread"].join(10)
        approval["patcher"].stop()
        self.assertEqual(approval["response"][0], 200, approval["response"])
        self.assertEqual(load_job(self.job_dir / "job.json").status, "done")

    def test_held_save_waits_through_pause_and_applies_after_cancel(self) -> None:
        queue_id = self._start_managed_render()
        self.assertEqual(self._save(self._edited("edited line", "second line"))[0], 202)
        self.queue.pause(queue_id)
        self.queue.acknowledge_control(queue_id, "paused")
        load_job(self.job_dir / "job.json").set_status("paused")
        self.assertEqual(self._save(self._edited("edited while paused", "second line"))[0], 202)
        time.sleep(0.6)
        self.assertEqual(self._texts(), ["original line", "second line"])
        self.queue.cancel(queue_id)
        load_job(self.job_dir / "job.json").cancel()
        self.assertTrue(self._wait_for(lambda: self._texts() == ["edited while paused", "second line"]))
        time.sleep(0.6)
        self.assertEqual(self._transcript_revisions(), 1)
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")

    def test_idle_job_save_response_is_unchanged(self) -> None:
        self._write_job("needs_review")
        status, body = self._save(self._edited("edited line", "second line"))
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"job", "transcript", "revision"})
        self.assertEqual(self._texts(), ["edited line", "second line"])
        self.assertEqual(self._transcript_revisions(), 1)

    # --- "Save cuts" against Approve, and a failed cuts save (409 follow-up item 3) ---------------------------

    CLIPS = [{"start": 0.0, "end": 10.0, "keep": True}, {"start": 10.0, "end": 20.0, "keep": True}]

    def _write_cuts(self) -> None:
        (self.job_dir / "cuts.json").write_text(json.dumps({
            "duration_seconds": 30, "clips": self.CLIPS, "transcript_segments": [], "invalid_segments": [],
            "highlight_signals": {"scene_count": 0, "scenes": []},
        }), encoding="utf-8")

    def _save_cuts(self, clips: list[dict]) -> tuple[int, dict]:
        return self._post("/jobs/job-one/cuts", {"clips": clips})

    def _dropped_clip(self) -> list[dict]:
        return [self.CLIPS[0], dict(self.CLIPS[1], keep=False)]

    def _cuts_revisions(self) -> int:
        return sum(1 for item in repository_for(self.settings).list_revisions("job-one") if item.get("kind") == "cuts")

    def _cuts_ready_for_approval(self, status: str = "needs_review") -> None:
        self._make_approvable()
        self._write_cuts()
        self._write_job(status)

    def test_cuts_save_while_approval_is_paused_after_its_gate_makes_approval_fail(self) -> None:
        # Approve passed the real gate on the old cuts and review video; a cuts save then replaced both.
        self._cuts_ready_for_approval()
        entered, release = threading.Event(), threading.Event()
        approval = self._approve_in_thread(entered, release)
        self.assertTrue(entered.wait(10), "approval did not reach the barrier")
        try:
            status, body = self._save_cuts(self._dropped_clip())  # not blocked by the paused approval
            self.assertEqual(status, 200, body)
        finally:
            release.set()
        approval["thread"].join(10)
        approval["patcher"].stop()
        self.assertEqual(approval["response"],
                         (409, {"error": "the clips were saved during approval; review the job and approve again"}))
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertFalse((self.job_dir / "review.mp4").exists())
        self.assertEqual(self._cuts_revisions(), 1)

    def test_approval_while_a_cuts_save_is_being_applied_is_refused(self) -> None:
        self._cuts_ready_for_approval()
        entered, release = threading.Event(), threading.Event()
        self.hooks["generate_clipped_ass_subtitles"] = lambda: (entered.set(), release.wait(10))
        result: dict = {}
        saver = threading.Thread(target=lambda: result.setdefault("cuts", self._save_cuts(self._dropped_clip())))
        saver.start()
        try:
            self.assertTrue(entered.wait(10), "the cuts save did not reach the barrier")
            status, body = self._post("/jobs/job-one/approve", {})  # cuts.json is already rewritten here
        finally:
            release.set()
            saver.join(10)
        self.assertEqual((status, body), (409, {"error": "a clips save is still being applied; try again in a moment"}))
        self.assertEqual(result["cuts"][0], 200, result["cuts"])
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertEqual(self._cuts_revisions(), 1)

    def test_failed_cuts_save_restores_every_file_and_a_retry_saves_once(self) -> None:
        self._cuts_ready_for_approval()
        before, state_before = self._job_files(), self._job_state()

        def fail() -> None:
            raise RuntimeError("forced preview failure")
        self.hooks["generate_render_preview"] = fail  # after cuts.json, the clipped subtitles and the outputs changed
        status, body = self._save_cuts(self._dropped_clip())
        self.assertEqual((status, body), (400, {"error": "forced preview failure"}))
        self.assertEqual(self._job_files(), before)  # cuts.json, cuts.md and review.mp4 included
        self.assertEqual(self._job_state(), state_before)
        self._no_backup_left()
        self.assertEqual(self._cuts_revisions(), 0)
        del self.hooks["generate_render_preview"]
        status, body = self._save_cuts(self._dropped_clip())
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"job", "cuts", "revision"})
        self.assertEqual(body["revision"]["revision"], 1)
        self.assertEqual(self._cuts_revisions(), 1)
        self.assertFalse(json.loads((self.job_dir / "cuts.json").read_text(encoding="utf-8"))["clips"][1]["keep"])

    def test_cuts_revision_failure_leaves_an_approved_job_and_its_files_unchanged(self) -> None:
        self._cuts_ready_for_approval("done")
        before, state_before = self._job_files(), self._job_state()
        self._sql_trigger("CREATE TRIGGER fail_cuts_revision BEFORE INSERT ON revisions WHEN NEW.kind = 'cuts' "
                          "BEGIN SELECT RAISE(ABORT, 'injected cuts revision failure'); END")
        status, body = self._save_cuts(self._dropped_clip())
        self.assertEqual((status, body), (400, {"error": "injected cuts revision failure"}))
        self.assertEqual(self._job_state(), state_before)  # still "done": job.json is not rewritten
        self.assertEqual(self._job_files(), before)
        self._no_backup_left()
        self.assertEqual(self._cuts_revisions(), 0)

    # --- the rerun route (409 follow-up item 1) ---------------------------------------------------------------

    def _eager_worker(self) -> list[dict]:
        """A queue worker that claims the moment any queue write commits: the tightest interleaving a real
        worker can hit. Records, for its one claim, the item's retry stage and the status job.json had then."""
        claims: list[dict] = []
        original = QueueRepository._connect
        local = threading.local()

        @contextmanager
        def connect(repository):
            with original(repository) as connection:
                yield connection
            if claims or getattr(local, "claiming", False):
                return
            local.claiming = True
            try:
                item = repository.claim_next(worker_pid=os.getpid())
                if item is not None:
                    claims.append({"retry_stage": item.get("retry_stage"),
                                   "job_status": load_job(self.job_dir / "job.json").status})
            finally:
                local.claiming = False
        patcher = patch.object(QueueRepository, "_connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return claims

    def test_a_worker_claiming_the_rerun_at_once_gets_its_stage_on_a_queued_job(self) -> None:
        # A job that was never queued (no queue row) and one that was, each claimed as early as possible.
        for has_row in (False, True):
            with self.subTest(has_row=has_row):
                self._write_job("needs_review")
                if has_row:
                    queue_id = self._start_managed_render()
                    self.queue.complete(queue_id)
                claims = self._eager_worker()
                status, body = self._post("/jobs/job-one/rerun", {"stage": "render_review"})
                self.assertEqual(status, 202, body)
                self.assertEqual(claims, [{"retry_stage": "render_review", "job_status": "queued"}])
                self.assertEqual(body["status"], "queued")
                self.assertEqual(body["queue"]["retry_stage"], "render_review")
                patch.stopall()
                self.queue.complete(self.queue.get_by_job("job-one")["id"])

    def test_rerun_posted_during_a_direct_transcript_save_waits_until_the_save_is_applied(self) -> None:
        self._write_job("needs_review")
        entered, release = threading.Event(), threading.Event()
        self.hooks["generate_ass_subtitles"] = lambda: (entered.set(), release.wait(10))
        results: dict = {}
        saver = threading.Thread(target=lambda: results.setdefault("save", self._save(self._edited("edited line", "second line"))))
        saver.start()
        rerun = None
        try:
            self.assertTrue(entered.wait(10), "the save did not reach the barrier")
            rerun = threading.Thread(target=lambda: results.setdefault(
                "rerun", self._post("/jobs/job-one/rerun", {"stage": "render_review"})))
            rerun.start()
            time.sleep(0.5)
            answered_during_save = "rerun" in results
            item_during_save = self.queue.get_by_job("job-one")
        finally:
            release.set()
            saver.join(10)
            if rerun is not None:
                rerun.join(10)
        self.assertFalse(answered_during_save, results.get("rerun"))
        self.assertIsNone(item_during_save)  # no worker could have started on the half-saved files
        self.assertEqual(results["save"][0], 200, results["save"])
        self.assertEqual(results["rerun"][0], 202, results["rerun"])
        item = self.queue.get_by_job("job-one")
        self.assertEqual((item["status"], item["retry_stage"]), ("pending", "render_review"))
        self.assertEqual(load_job(self.job_dir / "job.json").status, "queued")
        self.assertEqual(self._texts(), ["edited line", "second line"])

    def test_rerun_that_loses_the_queue_item_to_another_task_changes_nothing(self) -> None:
        # The route's activity check passed, but the item is already running when the rerun is queued.
        self._write_job("needs_review")
        queue_id = self._start_managed_render()
        running = self.queue.get(queue_id)
        with patch.object(api_routes_jobs.JobRoutes, "_job_runtime", return_value={"active": False}):
            status, body = self._post("/jobs/job-one/rerun", {"stage": "render_review"})
        self.assertEqual((status, body), (409, {"error": "another managed task is already active for this job"}))
        self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
        self.assertEqual(self.queue.get(queue_id), running)

    def _queue_row(self) -> dict | None:
        return self.queue.get_by_job("job-one")

    def test_rerun_whose_queue_write_fails_changes_nothing_and_a_retry_queues_it_once(self) -> None:
        # A real SQLite failure in the queue transaction: inserting the job's first row, or updating its finished row.
        for path in ("insert", "update"):
            with self.subTest(path=path):
                if path == "update":
                    queue_id = self._start_managed_render()
                    self.queue.complete(queue_id)
                else:
                    with sqlite3.connect(library_database_path(self.settings)) as connection:
                        connection.execute("DELETE FROM task_queue WHERE job_name = 'job-one'")
                    connection.close()
                self._write_job("failed")
                job = load_job(self.job_dir / "job.json")
                job.error, job.error_advice = "previous run failed", {"title": "previous advice"}
                job.save()
                prior = (job.status, job.error, job.error_advice)
                row_before = self._queue_row()
                event = "INSERT" if path == "insert" else "UPDATE"
                self._sql_trigger(f"CREATE TRIGGER fail_queue_write BEFORE {event} ON task_queue "
                                  "BEGIN SELECT RAISE(ABORT, 'injected queue write failure'); END")
                status, body = self._post("/jobs/job-one/rerun", {"stage": "render_review"})
                self.assertEqual(status, 500, body)
                self.assertEqual(body["error"]["code"], "rerun_not_queued")
                self.assertTrue(body["error"]["retryable"])
                restored = load_job(self.job_dir / "job.json")
                self.assertEqual((restored.status, restored.error, restored.error_advice), prior)
                self.assertEqual(self._queue_row(), row_before)  # absent for insert, unchanged for update
                self.assertIsNone(self.queue.claim_next(worker_pid=os.getpid()))
                self._sql_trigger("DROP TRIGGER fail_queue_write")
                status, body = self._post("/jobs/job-one/rerun", {"stage": "render_review"})
                self.assertEqual(status, 202, body)
                self.assertEqual(load_job(self.job_dir / "job.json").status, "queued")
                claimed = self.queue.claim_next(worker_pid=os.getpid())
                self.assertEqual((claimed["job_name"], claimed["retry_stage"]), ("job-one", "render_review"))
                self.assertIsNone(self.queue.claim_next(worker_pid=os.getpid()))  # exactly one claimable item
                self._finish_render(str(claimed["id"]))
                self.assertEqual(load_job(self.job_dir / "job.json").status, "needs_review")
                self.assertEqual(self._queue_row()["status"], "completed")


if __name__ == "__main__":
    unittest.main()
