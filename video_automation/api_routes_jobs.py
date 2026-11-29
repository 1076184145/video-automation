from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .api_job_utils import (
    job_feedback,
    job_files,
    job_is_terminal,
    job_runtime_state,
    record_transcript_preferences,
    remove_render_outputs,
    save_clip_feedback,
    transcript_summary,
    update_transcript_from_editor,
    validate_transcript_segments,
)
from .api_system import schedule_tombstone_cleanup
from .cuts import update_cuts_from_editor
from .events import deferred_events
from .io_utils import read_json_file, write_json_atomic
from .jobs import Job, list_jobs, load_job, safe_job_dir
from .library import new_revision_id
from .library_api import (
    delete_job_records,
    evaluate_job_quality,
    job_library_fields,
    job_library_fields_map,
    library_database_path,
    preference_repository_for,
    record_job_revision,
    repository_for,
    structured_error,
)
from .pipeline_spec import PIPELINE_STAGE_SPECS
from .render import generate_render_preview
from .resources import CrossProcessFileLock, ResourceWaitTimeout
from .routing import RouteMatch
from .runtime_config import snapshot_runtime_settings
from .stage_runs import StageRunRepository
from .subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles


RERUN_STATUS = frozenset(PIPELINE_STAGE_SPECS)


class JobRoutes:
    """Job lifecycle, review editing, queue control, and shared job helpers."""

    def _route_jobs(self, _matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        jobs = list_jobs(settings)
        library_fields = job_library_fields_map(
            settings,
            [job.job_dir.name for job in jobs],
        )
        self._json(
            [
                self._job_payload(
                    job,
                    library_fields=library_fields.get(job.job_dir.name),
                )
                for job in jobs
            ]
        )

    def _route_job(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        job_name = matched.params.get("job_name", "")
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return
        job = load_job(job_dir / "job.json")
        if job is None:
            self._json({"error": "job not found"}, status=404)
            return
        payload = self._job_payload(job, include_runtime=True)
        payload["pipeline_runs"] = StageRunRepository(
            library_database_path(settings)
        ).list_for_job(job_name)
        latest_run = payload["pipeline_runs"][0] if payload["pipeline_runs"] else None
        payload["active_stages"] = [
            stage
            for stage in (latest_run or {}).get("stages", [])
            if stage.get("status") == "running"
        ]
        save_state = transcript_save_state(job)
        if save_state is not None:
            payload["transcript_save"] = save_state
        self._json(payload)

    def _route_approve_job(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        job_name = matched.params.get("job_name", "")
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return
        job = load_job(job_dir / "job.json")
        if job is None:
            self._json({"error": "job not found"}, status=404)
            return
        if job.status != "needs_review":
            self._json(
                {"error": f"job is not waiting for review: {job.status}"},
                status=409,
            )
            return
        key = _held_transcript_key(job)
        lock = _transcript_apply_lock(key)
        generation = _transcript_save_generation(key)
        cuts_generation = _cuts_save_generation(key)
        if transcript_save_is_held(job) or lock.locked():
            self._json({"error": _save_busy_error(key)}, status=409)
            return
        quality = evaluate_job_quality(settings, job_name)
        if quality["blocking"]:
            self._json(
                structured_error(
                    "quality_gate_failed",
                    "Quality checks must be resolved before approval",
                    retryable=False,
                    action="open_review_quality",
                    details=quality,
                ),
                status=409,
            )
            return
        # Commit only if no transcript or cuts save was accepted or applied while the gate ran: such a
        # save replaces the files the gate just checked. Saves take this lock while they decide and apply.
        if not lock.acquire(blocking=False):
            self._json({"error": _save_busy_error(key)}, status=409)
            return
        try:
            if transcript_save_is_held(job):
                self._json({"error": TRANSCRIPT_SAVE_BUSY}, status=409)
                return
            if _transcript_save_generation(key) != generation:
                self._json(
                    {"error": "the transcript was saved during approval; review the job and approve again"},
                    status=409,
                )
                return
            if _cuts_save_generation(key) != cuts_generation:
                self._json(
                    {"error": "the clips were saved during approval; review the job and approve again"},
                    status=409,
                )
                return
            # An earlier save of this job that did not finish is settled before the status is written (its backup
            # holds a job.json); settling it may put files back that the gate checked, so then approve again.
            settled = _settle_earlier_saves(settings, job)
            if settled == "pending":
                self._json(_save_not_settled_error(), status=503)
                return
            if settled == "settled":
                self._json(
                    {"error": "an earlier save of this job that did not finish was settled; review the job and "
                              "approve again"},
                    status=409,
                )
                return
            job = load_job(job_dir / "job.json") or job
            if job.status != "needs_review":
                self._json(
                    {"error": f"job is not waiting for review: {job.status}"},
                    status=409,
                )
                return
            job.set_status("done")
        finally:
            lock.release()
        payload = job.to_dict()
        payload["files"] = job_files(job.job_dir)
        self._json(payload)

    def _route_update_job_cuts(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        job = self._load_job_for_mutation(matched.params.get("job_name", ""))
        if job is None:
            return
        if not job_is_terminal(job):
            self._json(
                {"error": f"job is already {job.status}; wait for it to finish before editing cuts"},
                status=409,
            )
            return
        payload = self._read_json()
        if payload is None:
            return
        key = _held_transcript_key(job)
        with _transcript_apply_lock(key):
            # Decide again under the job's save lock, which transcript saves and Approve's commit share:
            # a transcript save being applied finishes first, and Approve refuses to commit while this save
            # runs or after it changed the files its gate checked (the cuts save generation).
            job = load_job(job.job_dir / "job.json") or job
            if not job_is_terminal(job):
                self._json(
                    {"error": f"job is already {job.status}; wait for it to finish before editing cuts"},
                    status=409,
                )
                return
            settled = _settle_earlier_saves(settings, job)
            if settled == "pending":
                self._json(_save_not_settled_error(), status=503)
                return
            if settled == "settled":
                job = load_job(job.job_dir / "job.json") or job
            _begin_cuts_save(key)
            try:
                cuts, revision = apply_cuts_save(settings, job, payload.get("clips", []))
            except Exception as exc:
                self._json({"error": str(exc)}, status=400)
                return
            finally:
                _end_cuts_save(key)
        self._json({"job": self._job_payload(job), "cuts": cuts, "revision": revision})

    def _route_update_job_transcript(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        # Settled below, under the job's lock, before a direct save; holding an edit changes no job file, and the
        # held edit's apply settles first too.
        job = self._load_job_for_mutation(matched.params.get("job_name", ""), settle_earlier_saves=False)
        if job is None:
            return
        if self._transcript_save_mode(job) == "busy":
            self._transcript_busy(job)
            return
        payload = self._read_json()
        if payload is None:
            return
        segments = payload.get("segments", [])
        key = _held_transcript_key(job)
        with _transcript_apply_lock(key):
            # Decide again under the lock. Queue ownership is authoritative: a worker writes
            # needs_review to job.json before it releases its queue item.
            job = load_job(job.job_dir / "job.json") or job
            mode = self._transcript_save_mode(job)
            if mode == "busy":
                self._transcript_busy(job)
                return
            # A rejected edit changes nothing: an edit held earlier stays held, a failure stays reported.
            try:
                if not isinstance(segments, list):
                    raise RuntimeError("segments must be a list")
                validate_transcript_segments(segments)
            except Exception as exc:
                self._json({"error": str(exc)}, status=400)
                return
            if mode == "hold":
                # A managed task (e.g. the review re-render after "Save cuts") owns the job files.
                # Hold the edit and apply it once when that task ends.
                try:
                    hold_transcript_save(self.api_context, job, segments)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Could not store the held transcript save for %s", job.job_dir.name
                    )
                    self._json(
                        structured_error(
                            "transcript_not_held",
                            "The transcript could not be stored to apply after the current task, so it was not "
                            "accepted; an edit accepted earlier is unchanged. Save it again.",
                            retryable=True,
                        ),
                        status=500,
                    )
                    return
                self._json({"job": self._job_payload(job), "pending": True}, status=202)
                return
            # What an earlier save of this job left behind is settled before this one changes the job; if it
            # cannot be yet, this save is refused and changes nothing (a held edit stays held).
            settled = _settle_earlier_saves(settings, job)
            if settled == "pending":
                self._json(_save_not_settled_error(), status=503)
                return
            if settled == "settled":
                job = load_job(job.job_dir / "job.json") or job
            # This newer full transcript supersedes a held edit only once it is saved. If it fails, its
            # files are restored, its caller gets the error, and a held edit stays queued for the applier.
            _bump_transcript_save_generation(key)
            try:
                transcript, revision = apply_transcript_save(settings, job, segments)
            except Exception as exc:
                if not transcript_save_is_held(job):
                    _record_transcript_save_outcome(key, {"state": "failed", "error": str(exc)})
                self._json({"error": str(exc)}, status=400)
                return
            # A held edit this save supersedes, or one reported failed, is no longer stored either, whichever API
            # process holds it (its claim then fails and it is dropped there).
            _clear_transcript_save_state(key)
            _forget_held_transcript(settings, job.job_dir.name)
        self._json(
            {"job": self._job_payload(job), "transcript": transcript, "revision": revision}
        )

    def _transcript_save_mode(self, job: Job) -> str:
        queue_item = self.api_context.queue_repository.get_by_job(job.job_dir.name)
        if str((queue_item or {}).get("status") or "") in {"pending", "paused", "running"}:
            return "hold"
        return "direct" if job_is_terminal(job) else "busy"

    def _transcript_busy(self, job: Job) -> None:
        self._json(
            {
                "error": (
                    f"job is already {job.status}; wait for it to finish "
                    "before editing transcript"
                )
            },
            status=409,
        )

    def _route_save_clip_feedback(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        job = self._load_job_for_mutation(matched.params.get("job_name", ""))
        if job is None:
            return
        payload = self._read_json()
        if payload is None:
            return
        try:
            feedback = save_clip_feedback(job.job_dir, payload)
            preference_repository_for(settings).record(
                "clip_feedback",
                {
                    "action": str(payload.get("action") or ""),
                    "clip_key": str(payload.get("clip_key") or "")[:120],
                    "reason": str(payload.get("reason") or "")[:200],
                },
                job_name=job.job_dir.name,
            )
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
            return
        self._json({"job": self._job_payload(job), "feedback": feedback})

    def _route_rerun_job_stage(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        queue_repository = self.api_context.queue_repository
        job = self._load_job_for_mutation(matched.params.get("job_name", ""))
        if job is None:
            return
        if not job_is_terminal(job):
            self._json(
                {"error": f"job is already {job.status}; wait for it to finish"},
                status=409,
            )
            return
        if self._job_runtime(job).get("active"):
            self._json(
                {"error": "another managed task is already active for this job"},
                status=409,
            )
            return
        payload = self._read_json()
        if payload is None:
            return
        stage = str(payload.get("stage") or "").strip()
        if stage not in RERUN_STATUS:
            self._json({"error": f"unsupported stage: {stage}"}, status=400)
            return
        key = _held_transcript_key(job)
        with _transcript_apply_lock(key):
            # Decide again under the job's save lock: a transcript or cuts save being applied finishes
            # before the stage is queued, so the worker never renders files a save is still rewriting.
            job = load_job(job.job_dir / "job.json") or job
            if not job_is_terminal(job):
                self._json(
                    {"error": f"job is already {job.status}; wait for it to finish"},
                    status=409,
                )
                return
            if self._job_runtime(job).get("active"):
                self._json(
                    {"error": "another managed task is already active for this job"},
                    status=409,
                )
                return
            settled = _settle_earlier_saves(settings, job)  # the stage must not render over an unsettled save
            if settled == "pending":
                self._json(_save_not_settled_error(), status=503)
                return
            if settled == "settled":
                job = load_job(job.job_dir / "job.json") or job
            existing = queue_repository.get_by_job(job.job_dir.name)
            queued_payload = dict((existing or {}).get("payload") or {})
            queued_payload.update(payload)
            queued_payload["path"] = str(job.source_path)
            queued_payload["_runtime_settings_snapshot"] = snapshot_runtime_settings(settings)
            # job.json says "queued" before the worker can claim the item (as job creation does), and the
            # item becomes pending together with its stage, so a worker never starts on a finished-looking
            # job or on a plain item without the stage.
            previous = (job.status, job.error, job.error_advice)
            try:
                job.set_status("queued")
            except Exception:
                logging.getLogger(__name__).exception("Could not mark %s queued for a rerun", job.job_dir.name)
                self._json(_rerun_not_queued(restored=True), status=500)
                return
            try:
                queue_item = queue_repository.queue_stage_rerun(job.job_dir.name, stage, queued_payload)
            except Exception as exc:
                # Nothing was queued (the queue transaction rolled back, or another path made the item active
                # meanwhile): put the job back as it was.
                restored = _restore_job_fields(job, previous)
                if isinstance(exc, ValueError):
                    self._json(
                        {"error": "another managed task is already active for this job"},
                        status=409,
                    )
                else:
                    logging.getLogger(__name__).exception("Could not queue the rerun of %s", job.job_dir.name)
                    self._json(_rerun_not_queued(restored=restored), status=500)
                return
        response = self._job_payload(job, include_runtime=True)
        response["queue"] = queue_item
        self._json(response, status=202)

    def _route_cancel_job(self, matched: RouteMatch, _query: str) -> None:
        queue_repository = self.api_context.queue_repository
        job = self._load_job_for_mutation(matched.params.get("job_name", ""))
        if job is None:
            return
        if job_is_terminal(job):
            self._json({"error": f"job is already {job.status}"}, status=409)
            return
        runtime = self._job_runtime(job)
        queue_item = runtime.get("queue")
        if isinstance(queue_item, dict) and queue_item.get("status") in {
            "pending",
            "paused",
            "running",
        }:
            updated = queue_repository.cancel(str(queue_item.get("id") or ""))
            if updated and updated.get("status") == "canceled":
                job.cancel()
        elif runtime.get("stale"):
            job.cancel("Stopped stale job state because no active worker was found")
        else:
            self._json(
                {
                    "error": (
                        "job is active outside the managed queue and cannot be canceled safely"
                    )
                },
                status=409,
            )
            return
        self._json(self._job_payload(job, include_runtime=True))

    def _route_delete_job(self, matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        job_name = matched.params.get("job_name", "")
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return
        if not job_dir.exists():
            self._json({"error": "job not found"}, status=404)
            return
        job = load_job(job_dir / "job.json")
        if job is None:
            self._json({"error": "job not found"}, status=404)
            return
        runtime = self._job_runtime(job)
        if runtime.get("active"):
            self._json(
                {
                    "error": (
                        "job still has an active worker; wait for cancellation to finish "
                        "before deleting"
                    )
                },
                status=409,
            )
            return
        if not job_is_terminal(job) and not runtime.get("stale"):
            self._json(
                {"error": f"job is already {job.status}; wait for it to finish before deleting"},
                status=409,
            )
            return
        tombstone = job_dir.with_name(f".{job_dir.name}.deleting-{uuid.uuid4().hex}")
        try:
            job_dir.replace(tombstone)
        except OSError:
            self._json(
                {"error": "job files are still in use", "code": "job_files_in_use"},
                status=409,
            )
            return
        try:
            delete_job_records(settings, job_name)
        except Exception:
            try:
                tombstone.replace(job_dir)
            except OSError:
                schedule_tombstone_cleanup(tombstone)
            self._json(
                {
                    "error": "job metadata could not be deleted",
                    "code": "job_delete_failed",
                },
                status=500,
            )
            return
        try:
            shutil.rmtree(tombstone)
        except OSError:
            schedule_tombstone_cleanup(tombstone)
            self._json({"deleted": job_name, "cleanup_pending": True}, status=202)
            return
        self._json({"deleted": job_name, "cleanup_pending": False})

    def _load_job_for_mutation(self, job_name: str, *, settle_earlier_saves: bool = True) -> Job | None:
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return None
        job = load_job(job_dir / "job.json")
        if job is None:
            self._json({"error": "job not found"}, status=404)
            return None
        # No change to a job while an earlier save of it is unsettled: settling it later would put its backup
        # back over the change. Routes that save under the job's lock settle there again (_settle_earlier_saves).
        if not settle_earlier_saves:
            return job
        settled = _settle_earlier_saves_now(self.api_context.settings, job)
        if settled == "pending":
            self._json(_save_not_settled_error(), status=503)
            return None
        return (load_job(job_dir / "job.json") or job) if settled == "settled" else job

    # Queue actions that let a job's work start again (they run under the job's save lock, like /rerun).
    _QUEUE_START_ACTION = re.compile(r"/api/v1/queue/([^/]+)/(?:resume|retry-stage)")

    def _library_request_guard(self, method: str, path: str) -> Any:
        """A queue resume or stage retry starts work on a job, so it runs under the job's save lock once what an
        earlier save of the job left behind is settled; if that cannot be done yet, it is refused (503,
        save_not_settled, retryable) and the queue item is not touched."""
        match = self._QUEUE_START_ACTION.fullmatch("/" + path.strip("/"))
        if method != "POST" or match is None:
            return contextlib.nullcontext(None)
        settings = self.api_context.settings
        item = self.api_context.queue_repository.get(match.group(1))
        job_dir = safe_job_dir(Path(settings.jobs_dir), str((item or {}).get("job_name") or ""))
        job = load_job(job_dir / "job.json") if job_dir is not None else None
        if job is None:
            return contextlib.nullcontext(None)
        return _job_change_guard(settings, job)

    def _job_payload(
        self,
        job: Job,
        *,
        library_fields: dict[str, Any] | None = None,
        include_runtime: bool = False,
    ) -> dict[str, Any]:
        settings = self.api_context.settings
        payload = job.to_dict()
        payload["files"] = job_files(job.job_dir)
        payload["feedback"] = job_feedback(job.job_dir)
        payload.update(library_fields or job_library_fields(settings, job.job_dir.name))
        if include_runtime:
            payload["runtime"] = self._job_runtime(job)
        return payload

    def _job_runtime(self, job: Job) -> dict[str, Any]:
        return _job_runtime_for(self.api_context, job)

    def _allow_quick_mutation(self, job: Job) -> bool:
        if not job_is_terminal(job):
            self._json(
                {
                    "error": (
                        f"job is already {job.status}; wait for it to finish "
                        "before running enhancements"
                    )
                },
                status=409,
            )
            return False
        if self._job_runtime(job).get("active"):
            self._json(
                {"error": "another managed task is already active for this job"},
                status=409,
            )
            return False
        return True

    def _enqueue_job_command(
        self,
        job: Job,
        command: str,
        command_payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        settings = self.api_context.settings
        queue_repository = self.api_context.queue_repository
        if not job_is_terminal(job):
            self._json(
                {"error": f"job is already {job.status}; wait for it to finish"},
                status=409,
            )
            return None
        current = queue_repository.get_by_job(job.job_dir.name)
        if current and current.get("status") in {"pending", "running", "paused"}:
            self._json(
                {"error": "another managed task is already active for this job"},
                status=409,
            )
            return None
        payload = {
            "path": str(job.source_path),
            "_command": command,
            "_command_payload": command_payload,
            "_runtime_settings_snapshot": snapshot_runtime_settings(settings),
        }
        return queue_repository.enqueue(job.job_dir.name, payload)

    def _queue_job_enhancement(self, job_name: str, command: str) -> None:
        job = self._load_job_for_mutation(job_name)
        if job is None:
            return
        payload = self._read_json()
        if payload is None:
            return
        queue_item = self._enqueue_job_command(job, command, payload)
        if queue_item is None:
            return
        self._json(
            {
                "job": self._job_payload(job),
                "status": "queued",
                "command": command,
                "queue": queue_item,
            },
            status=202,
        )


def _restore_job_fields(job: Job, previous: tuple[Any, Any, Any]) -> bool:
    job.status, job.error, job.error_advice = previous
    try:
        job.save()
    except Exception:
        logging.getLogger(__name__).exception("Could not restore the status of %s", job.job_dir.name)
        return False
    return True


def _rerun_not_queued(*, restored: bool) -> dict[str, Any]:
    message = "The rerun could not be queued; nothing was changed. Try again."
    if not restored:
        message = ("The rerun could not be queued, and the job could not be put back: it shows as queued until "
                   "it is canceled. Try again after canceling it.")
    return structured_error("rerun_not_queued", message, retryable=True)


def _job_runtime_for(api_context: Any, job: Job) -> dict[str, Any]:
    settings = api_context.settings
    queue_item = api_context.queue_repository.get_by_job(job.job_dir.name)
    pipeline_runs = StageRunRepository(
        library_database_path(settings)
    ).list_for_job(job.job_dir.name, limit=1)
    return job_runtime_state(job.status, queue_item, pipeline_runs)


def apply_transcript_save(settings: Any, job: Job, segments: Any) -> tuple[dict[str, Any], Any]:
    """Write a transcript edit and everything derived from it (the 200 path of the transcript route).

    All or nothing up to the revision and the job status: until both are written, every file the save
    touched can be put back as it was, so a failure never leaves an edited transcript next to subtitles,
    a preview, a revision or a job status from before it. The revision is written before the status
    (job.json is then never rewritten for a failed save), in one transaction with it.
    Preference hints are recorded last and best-effort: by then the edit itself is saved. If the process
    ends mid-save (or the backup cannot be put back), the backup is settled at the next API start or before
    the job's next change (_settle_backup_folder). The caller holds the job's save lock and has settled
    earlier saves first (_settle_earlier_saves)."""
    previous_transcript = read_json_file(job.job_dir / "transcript.json") or {}
    revision_id = new_revision_id()
    backup = _TranscriptFilesBackup(job.job_dir, revision_id)
    try:
        transcript = update_transcript_from_editor(job.job_dir, segments)
        cuts_path = job.job_dir / "cuts.json"
        if cuts_path.exists():
            cuts = read_json_file(cuts_path) or {}
            cuts["transcript_segments"] = transcript_summary(transcript)
            write_json_atomic(cuts_path, cuts)
            update_cuts_from_editor(job.job_dir, cuts.get("clips", []))
        generate_ass_subtitles(settings, job.job_dir, force=True)
        generate_clipped_ass_subtitles(settings, job.job_dir, force=True)
        remove_render_outputs(job.job_dir)
        generate_render_preview(settings, job.job_dir, job.source_path, force=True)
        revision = _record_revision_and_status(
            settings, job, "transcript", transcript, "Saved transcript edits", revision_id
        )
    except BaseException:
        backup.restore()
        raise
    else:
        backup.discard()
    finally:
        backup.release()  # if the backup could not be put back, the folder stays for a later settle
    try:
        record_transcript_preferences(
            preference_repository_for(settings),
            job.job_dir.name,
            previous_transcript,
            transcript,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "Saved the transcript for %s but could not record its preference hints", job.job_dir.name,
            exc_info=True,
        )
    return transcript, revision


def apply_cuts_save(settings: Any, job: Job, clips: Any) -> tuple[dict[str, Any], Any]:
    """Write a clip edit and everything derived from it (the 200 path of the cuts route).

    All or nothing like apply_transcript_save: until the revision and the job status are written, every
    file the save touched can be put back as it was, and job.json is never rewritten for a failed save."""
    revision_id = new_revision_id()
    backup = _TranscriptFilesBackup(job.job_dir, revision_id)
    try:
        cuts = update_cuts_from_editor(job.job_dir, clips)
        generate_clipped_ass_subtitles(settings, job.job_dir, force=True)
        remove_render_outputs(job.job_dir)
        generate_render_preview(settings, job.job_dir, job.source_path, force=True)
        revision = _record_revision_and_status(settings, job, "cuts", cuts, "Saved clip decisions", revision_id)
    except BaseException:
        backup.restore()
        raise
    else:
        backup.discard()
    finally:
        backup.release()
    return cuts, revision


def _record_revision_and_status(
    settings: Any, job: Job, kind: str, payload: dict[str, Any], summary: str, revision_id: str
) -> dict[str, Any]:
    """The last step of a review save: its revision (named revision_id, as in the save's backup manifest) and
    the needs_review status, committed together.

    The revision is inserted and read back first (so job.json is never rewritten when that fails), then the
    status is written inside the same database transaction: a failed status write rolls the revision back, so
    no revision is ever left in the history for a save that failed, and nothing has to be cleaned up later. If
    the commit itself fails after the status was written, the caller's backup puts job.json back. The job
    event is published after the commit (the transaction holds the database the event store writes to)."""

    def mark_for_review(_revision: dict[str, Any]) -> None:
        job.set_status("needs_review")

    with deferred_events():
        return record_job_revision(
            settings, job.job_dir.name, kind, payload, summary=summary, before_commit=mark_for_review,
            revision_id=revision_id,
        )


# Every file a transcript or cuts save rewrites or removes, plus job.json (the save writes its status).
_TRANSCRIPT_SAVE_FILES = (
    "transcript.json", "transcript.txt", "transcript.srt", "cuts.json", "cuts.md",
    "clip_refinement.json", "subtitles.ass", "subtitles_clipped.ass",
    "render_preview.json", "render_review.ps1", "final_render_preview.json",
)
_SAVE_BACKUP_FILES = _TRANSCRIPT_SAVE_FILES + ("job.json",)
_TRANSCRIPT_SAVE_VIDEOS = ("review.mp4", "final.mp4")
_SAVE_BACKUP_MARK = ".transcript-save-"
_SAVE_BACKUP_MANIFEST = "save-manifest.json"
_SAVE_BACKUP_OWNER = "owner.lock"


class _TranscriptFilesBackup:
    """What a review save may change, kept in a hidden folder beside the job (same volume) until the save ends:
    copies of the small files and of job.json, the render videos moved there, and a manifest naming the job and
    the revision the save will commit.

    The saving process holds the folder's owner lock (an OS file lock, which the kernel drops if the process ends)
    while the save runs, and nothing else touches a folder whose lock is held. Every copy is written, then the
    manifest (atomically), then the videos are moved, all before the save touches the job: a folder without a
    manifest holds nothing the job needs, and every copy a manifest names is complete. If making the backup fails
    (a full disk part-way through a copy, say), the job was not changed and nothing is written back to it.
    If the API process ends mid-save, the folder stays behind and is settled (_settle_backup_folder) at the next
    API start, or before the job's next change: the save is kept if its revision was committed, and otherwise the
    job is put back from the folder, so an interrupted save is either complete or never happened."""

    def __init__(self, job_dir: Path, revision_id: str) -> None:
        self.job_dir = job_dir
        self.folder = job_dir.parent / f".{job_dir.name}{_SAVE_BACKUP_MARK}{uuid.uuid4().hex}"
        self.files: list[str] = []
        self.videos: list[str] = []
        self._owner: CrossProcessFileLock | None = None
        self.folder.mkdir()
        try:
            self._owner = _take_backup_folder(self.folder)
            if self._owner is None:  # another API process is settling the new folder (it finds it empty)
                raise RuntimeError("the save could not start; try again")
            self.files = [name for name in _SAVE_BACKUP_FILES if (job_dir / name).is_file()]
            for name in self.files:
                (self.folder / name).write_bytes((job_dir / name).read_bytes())
            self.videos = [name for name in _TRANSCRIPT_SAVE_VIDEOS if (job_dir / name).is_file()]
            write_json_atomic(self.folder / _SAVE_BACKUP_MANIFEST, {
                "job": job_dir.name, "revision_id": revision_id, "files": self.files, "videos": self.videos,
            })
            for name in self.videos:
                (job_dir / name).replace(self.folder / name)
        except BaseException:
            if self._owner is not None:
                self._abandon()
            raise

    @classmethod
    def _reopen(
        cls, job_dir: Path, folder: Path, manifest: dict[str, Any], owner: CrossProcessFileLock
    ) -> "_TranscriptFilesBackup":
        """A backup a save left behind, taken over with its owner lock (see _settle_backup_folder)."""
        backup = cls.__new__(cls)
        backup.job_dir, backup.folder, backup._owner = job_dir, folder, owner
        backup.files = [name for name in manifest.get("files") or [] if name in _SAVE_BACKUP_FILES]
        backup.videos = [name for name in manifest.get("videos") or [] if name in _TRANSCRIPT_SAVE_VIDEOS]
        return backup

    def _abandon(self) -> None:
        """Making the backup failed, so the save has not changed the job: put back a video already moved and drop
        the folder. The copies are not used (one may be cut short). If a video cannot be put back, the folder stays,
        manifest and all, and is settled later."""
        try:
            for name in self.videos:
                moved = self.folder / name
                if moved.is_file() and not (self.job_dir / name).exists():
                    moved.replace(self.job_dir / name)
        except OSError:
            logging.getLogger(__name__).warning(
                "Could not put a video back from %s; it is put back later", self.folder, exc_info=True
            )
            self.release()
            return
        self._remove_folder()

    def restore(self) -> None:
        """Put the job's files back as they were before the save (only files that differ are rewritten, each with an
        atomic replace, so a failure part-way never leaves a file cut short), then drop the folder. If this fails,
        the folder stays and is settled again later."""
        for name in _SAVE_BACKUP_FILES:
            path = self.job_dir / name
            if name not in self.files:
                if name != "job.json":
                    path.unlink(missing_ok=True)  # the save created it
                continue
            data = (self.folder / name).read_bytes()
            if not path.is_file() or path.read_bytes() != data:
                temporary = path.with_name(f".{name}.restore-{uuid.uuid4().hex}.tmp")
                try:
                    temporary.write_bytes(data)
                    os.replace(temporary, path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        temporary.unlink(missing_ok=True)
                    raise
        for name in self.videos:
            moved = self.folder / name
            if moved.is_file():
                moved.replace(self.job_dir / name)
        self._remove_folder()

    def discard(self) -> None:
        self._remove_folder()

    def release(self) -> None:
        """Give up the owner lock (a no-op once given up); a folder left behind is then settled later."""
        owner, self._owner = self._owner, None
        if owner is not None:
            owner.release()

    def _remove_folder(self) -> None:
        # Moved videos first, then the manifest: a folder left without its manifest holds no videos, so it is
        # dropped later (_settle_backup_folder) without putting an old video back. The owner lock is given up
        # before the folder is removed (the lock file cannot be deleted while it is held).
        try:
            for name in _TRANSCRIPT_SAVE_VIDEOS:
                (self.folder / name).unlink(missing_ok=True)
            (self.folder / _SAVE_BACKUP_MANIFEST).unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning(
                "Could not empty %s; it is settled later", self.folder, exc_info=True
            )
            self.release()
            return
        self.release()
        try:
            shutil.rmtree(self.folder)
        except OSError:
            logging.getLogger(__name__).warning(
                "Could not remove %s; it is removed later", self.folder, exc_info=True
            )


def _take_backup_folder(folder: Path) -> CrossProcessFileLock | None:
    """The folder's owner lock, or None while a save in this or another process holds it."""
    lock = CrossProcessFileLock(folder / _SAVE_BACKUP_OWNER)
    try:
        lock.acquire(max_wait_seconds=0)
    except ResourceWaitTimeout:
        return None
    return lock


def _backup_folders(jobs_dir: Path, job_name: str = "") -> list[Path]:
    """The save backup folders in jobs_dir (only job_name's, if given)."""
    prefix = f".{job_name}{_SAVE_BACKUP_MARK}" if job_name else "."
    try:
        entries = sorted(jobs_dir.iterdir())
    except FileNotFoundError:
        return []
    return [folder for folder in entries
            if folder.name.startswith(prefix) and _SAVE_BACKUP_MARK in folder.name and folder.is_dir()]


def _read_backup_manifest(folder: Path) -> dict[str, Any] | None:
    """The folder's manifest, or None if it has none. A manifest that exists but cannot be read raises: the folder
    is then kept, not dropped as if the save had not started."""
    path = folder / _SAVE_BACKUP_MANIFEST
    if not path.is_file():
        return None
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError(f"{path} is not a save manifest")
    return manifest


def _settle_backup_folder(settings: Any, jobs_dir: Path, folder: Path) -> bool:
    """Settle one backup folder a save left behind (see _TranscriptFilesBackup).

    Committed revision -> the save completed: keep it and drop the backup. Otherwise -> put the job's files and
    job.json back from the backup: the save adds no revision, and the client can send it again. A folder without a
    manifest means the save had not touched the job (or an older build left only moved videos): videos the job lacks
    are put back and the folder is dropped. A folder whose owner lock is held belongs to a save still running in
    this or another API process and is not touched. True when the folder no longer holds anything for the job; False
    when it has to stay for now (its save is still running, or the database or the files could not be read or
    written)."""
    log = logging.getLogger(__name__)
    try:
        owner = _take_backup_folder(folder)
    except OSError:
        log.warning("Could not open %s; it is settled later", folder, exc_info=True)
        return False
    if owner is None:
        log.info("Left %s alone: the save that made it is still running", folder)
        return False
    try:
        manifest = _read_backup_manifest(folder)
        job_dir = jobs_dir / str((manifest or {}).get("job") or folder.name[1:].split(_SAVE_BACKUP_MARK, 1)[0])
        backup = _TranscriptFilesBackup._reopen(job_dir, folder, manifest or {}, owner)
        if manifest is None:
            for name in _TRANSCRIPT_SAVE_VIDEOS:
                if (folder / name).is_file() and job_dir.is_dir() and not (job_dir / name).exists():
                    (folder / name).replace(job_dir / name)
            backup.discard()
        else:
            revision_id = str(manifest.get("revision_id") or "")
            if not job_dir.is_dir() or (revision_id and repository_for(settings).get_revision(revision_id) is not None):
                backup.discard()
            else:
                backup.restore()
                log.warning("Put %s back as it was before a save that did not finish", job_dir.name)
    except Exception:
        log.exception("Could not settle the unfinished save in %s; it is settled later", folder)
        owner.release()
        return False
    left = (_SAVE_BACKUP_MANIFEST, *_TRANSCRIPT_SAVE_VIDEOS)
    return not (folder.is_dir() and any((folder / name).exists() for name in left))


def recover_interrupted_saves(settings: Any) -> None:
    """At API start (once this process holds the API port), settle every review save an earlier API process did
    not finish (_settle_backup_folder). A folder that cannot be settled yet stays, and the job's next change
    settles it first or is refused with a retryable error (_settle_earlier_saves)."""
    jobs_dir = Path(settings.jobs_dir)
    for folder in _backup_folders(jobs_dir):
        if not _settle_backup_folder(settings, jobs_dir, folder):
            logging.getLogger(__name__).warning("The unfinished save in %s is not settled yet", folder)


SAVE_NOT_SETTLED = (
    "An earlier save of this job did not finish and could not be settled yet, so nothing was changed. Try again "
    "in a moment."
)


def _settle_earlier_saves(settings: Any, job: Job) -> str:
    """Before a save, a cuts save, a rerun or an approval changes the job (under its save lock): settle what an
    earlier save of the job left behind, so an old backup is never put back over a later change.
    "clean": nothing was left. "settled": something was, and is settled now (reload the job). "pending": it could
    not be settled (its save is still running in another API process, or the database cannot be read): refuse the
    change with _save_not_settled_error(); nothing was changed."""
    jobs_dir = job.job_dir.parent
    folders = _backup_folders(jobs_dir, job.job_dir.name)
    if not folders:
        return "clean"
    settled = [_settle_backup_folder(settings, jobs_dir, folder) for folder in folders]
    return "settled" if all(settled) else "pending"


def _save_not_settled_error() -> dict[str, Any]:
    return structured_error("save_not_settled", SAVE_NOT_SETTLED, retryable=True)


def _settle_earlier_saves_now(settings: Any, job: Job) -> str:
    """_settle_earlier_saves for a caller that does not hold the job's save lock: it takes the lock only when an
    earlier save left something behind."""
    if not _backup_folders(job.job_dir.parent, job.job_dir.name):
        return "clean"
    with _transcript_apply_lock(_held_transcript_key(job)):
        return _settle_earlier_saves(settings, job)


@contextlib.contextmanager
def _job_change_guard(settings: Any, job: Job) -> Iterator[tuple[int, dict[str, Any]] | None]:
    """Hold the job's save lock around a change made outside the job routes (a queue action): what an earlier save
    left behind is settled first, and the yielded refusal is not None if that could not be done."""
    with _transcript_apply_lock(_held_transcript_key(job)):
        if _settle_earlier_saves(settings, job) == "pending":
            yield 503, _save_not_settled_error()
        else:
            yield None


# Transcript edits sent while a managed task owns the job are held here (in memory, so nothing new
# appears in the job directory) and applied exactly once, by one applier thread per job, after the
# task ends. A held entry stays until its apply has finished ("pending", then "applying"), so Approve
# is refused for that whole time; the result ("applied" or "failed") is kept until the next save so
# the page can tell a confirmed apply from a failed one. Saves and applies for a job share its lock, which
# also excludes every other API process on the same jobs folder (_JobSaveLock): what a process holds in memory
# may be out of date, so each decision made under the lock reads the job files, the queue and the stored edit.
# Each accepted or applied save bumps the job's generation; Approve commits only if it did not change.
# A cuts save takes the same lock and bumps its own generation, so Approve can name the save it lost to.
HELD_TRANSCRIPT_POLL_SECONDS = 0.25
TRANSCRIPT_SAVE_BUSY = "a transcript save is still being applied; try again in a moment"
HELD_APPLY_INTERRUPTED = "the API stopped while this transcript edit was being applied; it was not saved, save it again"
CUTS_SAVE_BUSY = "a clips save is still being applied; try again in a moment"
_held_transcripts: dict[str, dict[str, Any]] = {}
_transcript_save_outcomes: dict[str, dict[str, Any]] = {}
_transcript_save_generations: dict[str, int] = {}
_cuts_save_generations: dict[str, int] = {}
_cuts_saves_applying: set[str] = set()
_held_transcripts_lock = threading.Lock()
_SAVE_LOCKS_FOLDER = "job-save-locks"  # beside the library database, outside the jobs folder


class _JobSaveLock:
    """A job's save lock: a thread lock within this API process, then an OS file lock (CrossProcessFileLock in
    job-save-locks/ beside the jobs folder, dropped by the kernel if the process ends) shared with every other API
    process on the same jobs folder. A change to the job and the decisions it rests on never interleave with another
    one, in this process or in another."""

    def __init__(self, job_dir: Path) -> None:
        self._thread_lock = threading.Lock()
        self._path = job_dir.parent.parent / _SAVE_LOCKS_FOLDER / f"{job_dir.name}.lock"
        self._file_lock: CrossProcessFileLock | None = None

    def acquire(self, blocking: bool = True) -> bool:
        if not self._thread_lock.acquire(blocking):
            return False
        file_lock = CrossProcessFileLock(self._path, poll_interval_seconds=0.05)
        try:
            file_lock.acquire(max_wait_seconds=None if blocking else 0)
        except ResourceWaitTimeout:
            self._thread_lock.release()
            return False
        except BaseException:
            self._thread_lock.release()
            raise
        self._file_lock = file_lock
        return True

    def release(self) -> None:
        file_lock, self._file_lock = self._file_lock, None
        try:
            if file_lock is not None:
                file_lock.release()
        finally:
            self._thread_lock.release()

    def locked(self) -> bool:
        """Held by a thread of this process (another process's hold shows only when acquiring)."""
        return self._thread_lock.locked()

    def __enter__(self) -> "_JobSaveLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


_transcript_apply_locks: dict[str, _JobSaveLock] = {}


def _held_transcript_key(job: Job) -> str:
    return str(job.job_dir.resolve())


def _transcript_apply_lock(key: str) -> _JobSaveLock:
    with _held_transcripts_lock:
        lock = _transcript_apply_locks.get(key)
        if lock is None:
            lock = _transcript_apply_locks[key] = _JobSaveLock(Path(key))
        return lock


def _clear_transcript_save_state(key: str) -> None:
    with _held_transcripts_lock:
        _held_transcripts.pop(key, None)
        _transcript_save_outcomes.pop(key, None)


def _record_transcript_save_outcome(key: str, outcome: dict[str, Any]) -> None:
    with _held_transcripts_lock:
        _held_transcripts.pop(key, None)
        _transcript_save_outcomes[key] = outcome


def _transcript_save_generation(key: str) -> int:
    with _held_transcripts_lock:
        return _transcript_save_generations.get(key, 0)


def _bump_transcript_save_generation(key: str) -> None:
    with _held_transcripts_lock:
        _transcript_save_generations[key] = _transcript_save_generations.get(key, 0) + 1


def _cuts_save_generation(key: str) -> int:
    with _held_transcripts_lock:
        return _cuts_save_generations.get(key, 0)


def _begin_cuts_save(key: str) -> None:
    with _held_transcripts_lock:
        _cuts_save_generations[key] = _cuts_save_generations.get(key, 0) + 1
        _cuts_saves_applying.add(key)


def _end_cuts_save(key: str) -> None:
    with _held_transcripts_lock:
        _cuts_saves_applying.discard(key)


def _save_busy_error(key: str) -> str:
    with _held_transcripts_lock:
        cuts_only = key in _cuts_saves_applying and key not in _held_transcripts
    return CUTS_SAVE_BUSY if cuts_only else TRANSCRIPT_SAVE_BUSY


def transcript_save_is_held(job: Job) -> bool:
    with _held_transcripts_lock:
        return _held_transcript_key(job) in _held_transcripts


def transcript_save_state(job: Job) -> dict[str, Any] | None:
    key = _held_transcript_key(job)
    with _held_transcripts_lock:
        held = _held_transcripts.get(key)
        if held is not None:
            return {"state": held["state"], "error": None}
        outcome = _transcript_save_outcomes.get(key)
        return dict(outcome) if outcome is not None else None


def hold_transcript_save(api_context: Any, job: Job, segments: list[Any]) -> None:
    """Hold an edit until the managed task ends. Its copy in the library database (which a restarted API
    resumes) is written first, in one transaction: if that write fails, it raises and nothing changes, so an
    edit held earlier stays held in memory and in the database, and the caller must not acknowledge this one."""
    hold_id = repository_for(api_context.settings).hold_transcript_save(job.job_dir.name, segments)
    _hold_transcript_in_memory(api_context, job, segments, hold_id)


def _forget_held_transcript(settings: Any, job_name: str, hold_id: str | None = None) -> None:
    """Remove the job's stored held edit (with hold_id: only while it is still that edit)."""
    try:
        repository_for(settings).drop_held_transcript_save(job_name, hold_id)
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not remove the stored held transcript save for %s", job_name, exc_info=True
        )


def resume_held_transcript_saves(api_context: Any) -> None:
    """At API start, hold again every transcript save that was held (202) and not yet tried when the API
    last stopped.

    A stored edit is dropped if its job is gone or a transcript revision was recorded for the job since it
    was held (it was applied, or a later save replaced it, before the API stopped). An edit whose apply had
    started (it failed, or the process ended while applying) is reported failed and not applied: the client
    keeps its draft until a save of its own succeeds. Every API process on the jobs folder holds a pending edit
    again; only the one whose claim succeeds applies it (_apply_held_transcript_when_idle). The edits are read
    first and dropped after, without the job's lock, so a drop names the edit it inspected (its hold_id): a newer
    edit another API process stored for the job meanwhile stays."""
    settings = api_context.settings
    try:
        stored = repository_for(settings).held_transcript_saves()
    except Exception:
        logging.getLogger(__name__).warning("Could not read the stored held transcript saves", exc_info=True)
        return
    for item in stored:
        job_dir = safe_job_dir(Path(settings.jobs_dir), item["job_name"])
        job = load_job(job_dir / "job.json") if job_dir is not None else None
        if job is None or item["superseded"] or not isinstance(item["segments"], list):
            _forget_held_transcript(settings, item["job_name"], item["hold_id"])
            continue
        if item.get("state", "pending") == "pending":
            _hold_transcript_in_memory(api_context, job, item["segments"], item["hold_id"])
        else:
            _record_transcript_save_outcome(
                _held_transcript_key(job), {"state": "failed", "error": item.get("error") or HELD_APPLY_INTERRUPTED}
            )


def _hold_transcript_in_memory(api_context: Any, job: Job, segments: list[Any], hold_id: str) -> None:
    key = _held_transcript_key(job)
    with _held_transcripts_lock:
        start_applier = key not in _held_transcripts
        # The client sends the full transcript, so the latest edit wins.
        _held_transcripts[key] = {"segments": segments, "state": "pending", "hold_id": hold_id}
        _transcript_save_outcomes.pop(key, None)
        _transcript_save_generations[key] = _transcript_save_generations.get(key, 0) + 1
    if start_applier:
        threading.Thread(
            target=_apply_held_transcript_when_idle,
            args=(api_context, job.job_dir, key),
            name=f"held-transcript-{job.job_dir.name}",
            daemon=True,
        ).start()


def _job_is_idle(api_context: Any, job: Job) -> bool:
    try:
        return job_is_terminal(job) and not _job_runtime_for(api_context, job)["active"]
    except Exception:
        return False


def _apply_held_transcript_when_idle(api_context: Any, job_dir: Any, key: str) -> None:
    waiting_logged = False
    while True:
        time.sleep(HELD_TRANSCRIPT_POLL_SECONDS)
        with _held_transcripts_lock:
            held = _held_transcripts.get(key)
            if held is None:
                return
        job = load_job(job_dir / "job.json")
        if job is None:
            _clear_transcript_save_state(key)
            _forget_held_transcript(api_context.settings, job_dir.name, held["hold_id"])
            return
        if not _job_is_idle(api_context, job):
            continue
        with _transcript_apply_lock(key):
            job = load_job(job_dir / "job.json")
            if job is None or not _job_is_idle(api_context, job):
                continue
            with _held_transcripts_lock:
                held = _held_transcripts.get(key)
                if held is None:
                    return
            # An earlier save of this job that did not finish is settled first; until it can be, the edit stays
            # pending (not tried, not failed) and this is tried again.
            settled = _settle_earlier_saves(api_context.settings, job)
            if settled == "pending":
                if not waiting_logged:
                    logging.getLogger(__name__).warning(
                        "The held transcript save for %s waits for an earlier save to be settled", job_dir.name
                    )
                    waiting_logged = True
                continue
            if settled == "settled":
                job = load_job(job_dir / "job.json") or job
            # Claim the stored edit for this apply, in one statement: it must still be the edit this process
            # holds, pending and not superseded. The claim is also the durable record that the apply starts:
            # after a restart, an edit whose apply started and did not commit (it failed, or the process ended)
            # is reported failed, not applied again on its own. If the claim cannot be written, the edit is not
            # applied yet; it stays pending and this is tried again.
            hold_id = held["hold_id"]
            try:
                claimed = repository_for(api_context.settings).claim_held_transcript_save(job_dir.name, hold_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Could not record the start of the held transcript save for %s; it stays pending",
                    job_dir.name, exc_info=True,
                )
                continue
            if not claimed:
                # The stored edit is no longer this one: a newer edit replaced it, or a save (in this or another
                # API process) applied or superseded it. This copy is dropped, not applied, and so is a stored
                # copy of it that a newer revision superseded.
                logging.getLogger(__name__).info(
                    "Dropped the held transcript save for %s: it was replaced, applied or superseded", job_dir.name
                )
                _forget_held_transcript(api_context.settings, job_dir.name, hold_id)
                _clear_transcript_save_state(key)
                return
            with _held_transcripts_lock:
                held["state"] = "applying"
                _transcript_save_generations[key] = _transcript_save_generations.get(key, 0) + 1
            try:
                apply_transcript_save(api_context.settings, job, held["segments"])
                outcome = {"state": "applied", "error": None}
                # The stored copy goes first: once "applied" is reported, a restart cannot resume this edit
                # (if this delete fails, the edit's new revision makes the copy superseded at the next start).
                _forget_held_transcript(api_context.settings, job_dir.name, hold_id)
            except Exception as exc:
                logging.getLogger(__name__).exception(
                    "Could not apply the held transcript save for %s", job_dir.name
                )
                outcome = {"state": "failed", "error": str(exc)}
                # Kept, marked failed (still "applying" if this write fails too): a restart reports it, the
                # client keeps its draft and saves it again.
                try:
                    repository_for(api_context.settings).mark_held_transcript_save_failed(
                        job_dir.name, hold_id, str(exc)
                    )
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Could not record the failure of the held transcript save for %s", job_dir.name,
                        exc_info=True,
                    )
            _record_transcript_save_outcome(key, outcome)
            return
