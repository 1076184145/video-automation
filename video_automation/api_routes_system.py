from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from .api_job_utils import bounded_text, safe_int
from .api_routes_base import CHUNK_SIZE
from .api_settings import (
    CredentialUpdateError,
    apply_settings_updates,
    migrate_legacy_secrets,
    normalize_env_updates,
)
from .api_system import (
    health_response,
    recording_upload_path,
    run_tools_install,
    set_tools_install_state,
    tools_install_snapshot,
)
from .config import Settings
from .crop import normalized_vertical_mode
from .events import publish_event
from .health import clear_health_cache, health_payload
from .jobs import (
    Job,
    create_job,
    flow_fields_from_payload,
    flow_job_payload,
    job_creation_lock,
    normalize_source_path,
)
from .job_options import RECIPE_SNAPSHOT, check_switches, makes_what_is_asked, options_of_payload, submitted
from .profiles import job_encoder_override, job_vertical_mode
from .library_api import apply_job_context, automation_repository_for, validate_job_context
from .media import run_command
from .render import planned_vertical_mode
from .routing import RouteMatch
from .runtime_config import snapshot_runtime_settings


TERMINAL_STATUSES = frozenset({"needs_review", "done", "failed", "canceled"})

# Both tools are invoked with fixed argument lists derived only from the uploaded temporary file.
SCREEN_CAPTURE_PROBE_TIMEOUT_SECONDS = 60
# Normalization decodes and re-encodes every frame (libvpx-vp9, realtime, cpu-used 6). On a 20-thread desktop a
# synthetic 1080p recording took about 0.41x its length and 2160p about 1.37x: roughly 0.2 s per megapixel per
# recorded second. The budget allows four times that for slower machines and busier screens, plus a fixed allowance
# for start-up and probes, and stays within the minimum and the hard limit.
SCREEN_CAPTURE_TIMEOUT_BASE_SECONDS = 60.0
SCREEN_CAPTURE_TIMEOUT_SECONDS_PER_MEGAPIXEL_SECOND = 0.8
SCREEN_CAPTURE_TIMEOUT_MIN_SECONDS = 120.0
SCREEN_CAPTURE_TIMEOUT_MAX_SECONDS = 3600.0
# Browser recordings often have no duration in their header. Without one, assume twice the in-app five-minute
# recording limit; the hard limit still applies.
SCREEN_CAPTURE_FALLBACK_DURATION_SECONDS = 600.0
SCREEN_CAPTURE_DETAIL_LIMIT = 200
# Windows releases a stopped process's files a moment after it ends: retry removing them this long.
SCREEN_CAPTURE_CLEANUP_RETRY_SECONDS = 5.0
_CAPTURE_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s\"']+|/[^\s\"']+)")


def _force_new(payload: dict[str, Any]) -> bool:
    """The optional force_new switch of a /process request (a JSON boolean)."""
    if "force_new" in payload and type(payload["force_new"]) is not bool:
        raise ValueError("force_new must be a JSON boolean")
    return payload.get("force_new") is True


class ScreenCaptureError(ValueError):
    """A safe, user-facing rejection of an opted-in browser screen capture."""


def screen_capture_timeout_seconds(width: int, height: int, duration: float | None) -> float:
    """The time one ffmpeg pass over a capture of this size and length may take before it is stopped."""
    if duration is None or not math.isfinite(duration) or duration <= 0:
        duration = SCREEN_CAPTURE_FALLBACK_DURATION_SECONDS
    megapixels = max(int(width), 2) * max(int(height), 2) / 1_000_000
    budget = SCREEN_CAPTURE_TIMEOUT_BASE_SECONDS + (
        SCREEN_CAPTURE_TIMEOUT_SECONDS_PER_MEGAPIXEL_SECOND * megapixels * duration
    )
    return min(SCREEN_CAPTURE_TIMEOUT_MAX_SECONDS, max(SCREEN_CAPTURE_TIMEOUT_MIN_SECONDS, budget))


def _capture_error_detail(stderr: str) -> str:
    for line in reversed((stderr or "").splitlines()):
        candidate = line.strip()
        if candidate:
            return _CAPTURE_PATH_RE.sub("<file>", candidate)[:SCREEN_CAPTURE_DETAIL_LIMIT]
    return ""


def _parse_capture_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value).strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 3:
            return None
        try:
            number = sum(float(part) * multiplier for part, multiplier in zip(parts, (3600, 60, 1), strict=True))
        except ValueError:
            return None
    else:
        try:
            number = float(text)
        except ValueError:
            return None
    return number if math.isfinite(number) else None


def _capture_duration_seconds(info: dict[str, Any]) -> float | None:
    candidates: list[Any] = []
    format_info = info.get("format")
    if isinstance(format_info, dict):
        candidates.append(format_info.get("duration"))
    streams = info.get("streams")
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("codec_type") != "video":
                continue
            candidates.append(stream.get("duration"))
            tags = stream.get("tags")
            if isinstance(tags, dict):
                candidates.append(tags.get("DURATION"))
    for value in candidates:
        seconds = _parse_capture_seconds(value)
        if seconds is not None and seconds > 0:
            return seconds
    return None


def _capture_streams(info: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    streams = info.get("streams")
    if not isinstance(streams, list):
        return []
    matches = []
    for stream in streams:
        if not isinstance(stream, dict) or stream.get("codec_type") != kind:
            continue
        if kind == "video" and bool((stream.get("disposition") or {}).get("attached_pic")):
            continue
        matches.append(stream)
    return matches


@dataclass(frozen=True)
class _PreparedProcess:
    payload: dict[str, Any]
    source: Path
    flow: dict[str, Any]
    force: bool
    priority: int
    context: dict[str, str | None]
    recipe: dict[str, Any] | None


class SystemRoutes:
    """Settings, health tooling, uploads, and new-job submission routes."""

    def _route_update_settings(self, _matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        payload = self._read_json()
        if payload is None:
            return
        raw_updates = payload.get("env")
        if not isinstance(raw_updates, dict):
            self._json({"error": "env must be an object"}, status=400)
            return
        try:
            updates = normalize_env_updates(raw_updates)
            changed = apply_settings_updates(settings.root, updates)
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
            return
        except CredentialUpdateError as exc:
            self._json(
                {
                    "error": {
                        "code": "credential_store_unavailable",
                        "message": f"Unable to update secure credentials: {exc}",
                    }
                },
                status=503,
            )
            return
        except OSError as exc:
            self._json({"error": f"Unable to update .env: {exc}"}, status=500)
            return
        updated_settings = Settings.load()
        self.api_context.replace_settings(updated_settings)
        clear_health_cache()
        publish_event("settings", {"changed": sorted(changed)})
        response = health_payload(updated_settings)
        response["changed"] = sorted(changed)
        self._json(response)

    def _route_migrate_settings_secrets(self, _matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        try:
            migrated = migrate_legacy_secrets(settings.root)
        except CredentialUpdateError as exc:
            self._json(
                {
                    "error": {
                        "code": "credential_migration_failed",
                        "message": (
                            "The operating-system credential store could not complete the migration. "
                            "Plaintext values were kept in .env. Verify that the current OS user can "
                            "access the credential manager, then retry."
                        ),
                        "key": exc.key,
                        "reason": exc.reason,
                        "plaintext_preserved": True,
                    }
                },
                status=500 if exc.key == ".env" else 503,
            )
            return
        updated_settings = Settings.load()
        self.api_context.replace_settings(updated_settings)
        clear_health_cache()
        response = health_response(updated_settings)
        response["migrated_secret_keys"] = sorted(migrated)
        publish_event("settings", {"migrated_secret_keys": sorted(migrated)})
        self._json(response)

    def _route_install_tools(self, _matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        payload = self._read_json()
        if payload is None:
            return
        state = tools_install_snapshot()
        if state.get("status") == "running":
            self._json(
                {"error": "tool installation is already running", "tools_install": state},
                status=409,
            )
            return
        script = settings.root / "tools" / "install_desktop_tools.ps1"
        if not script.is_file():
            self._json({"error": "install_desktop_tools.ps1 was not found"}, status=400)
            return
        try:
            check_switches(payload, ("install_ffmpeg", "force"))
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
            return
        install_ffmpeg = bool(payload.get("install_ffmpeg", True))
        if not install_ffmpeg:
            self._json({"error": "nothing selected to install"}, status=400)
            return
        command = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ]
        if bool(payload.get("force", False)):
            command.append("-Force")
        set_tools_install_state(
            status="running",
            started_at=datetime.now().isoformat(timespec="seconds"),
            completed_at="",
            failed_at="",
            message="Starting tool installation",
            returncode=None,
            log_tail=[],
        )
        try:
            thread = threading.Thread(
                target=run_tools_install,
                args=(settings, command),
                daemon=True,
            )
            thread.start()
        except Exception as exc:
            set_tools_install_state(
                status="failed",
                failed_at=datetime.now().isoformat(timespec="seconds"),
                message=str(exc),
            )
            self._json(
                {"error": str(exc), "tools_install": tools_install_snapshot()},
                status=500,
            )
            return
        self._json({"tools_install": tools_install_snapshot()}, status=202)

    def _route_process_one(self, _matched: RouteMatch, _query: str) -> None:
        payload = self._read_json()
        if payload is None:
            return
        try:
            job, status, queue_item = self._submit_prepared_process(self._prepare_process_payload(payload))
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
            return
        response = self._job_payload(job)
        if queue_item:
            response["queue"] = queue_item
        self._json(response, status=status)

    def _route_process_batch(self, _matched: RouteMatch, _query: str) -> None:
        settings = self.api_context.settings
        payload = self._read_json()
        if payload is None:
            return
        raw_items = payload.get("items")
        if raw_items is None:
            raw_paths = payload.get("paths") or []
            raw_items = [{"path": path} for path in raw_paths] if isinstance(raw_paths, list) else []
        if not isinstance(raw_items, list) or not raw_items:
            self._json({"error": "items must be a non-empty list"}, status=400)
            return
        if len(raw_items) > settings.api_batch_limit:
            self._json(
                {"error": f"batch is limited to {settings.api_batch_limit} items"},
                status=400,
            )
            return
        batch_id = f"batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        batch_size = len(raw_items)
        prepared_items: list[_PreparedProcess] = []
        flow_keys: set[tuple[str, int]] = set()
        for batch_index, raw_item in enumerate(raw_items, start=1):
            if isinstance(raw_item, str):
                item_payload = dict(payload)
                item_payload["path"] = raw_item
            elif isinstance(raw_item, dict):
                item_payload = {**payload, **raw_item}
            else:
                self._json(
                    {"error": "each batch item must be an object or path string"},
                    status=400,
                )
                return
            item_payload.pop("items", None)
            item_payload.pop("paths", None)
            item_payload["batch_id"] = batch_id
            item_payload["batch_index"] = batch_index
            item_payload["batch_size"] = batch_size
            # Complete validation of the entire batch before the first write.
            try:
                prepared = self._prepare_process_payload(item_payload)
                flow = prepared.flow
            except ValueError as exc:
                self._json({"error": f"item {batch_index}: {exc}"}, status=400)
                return
            if flow:
                key = (flow["flow_id"], flow["flow_stage"])
                if key in flow_keys:
                    self._json({"error": f"item {batch_index}: flow_id repeats another item's flow stage"}, status=400)
                    return
                flow_keys.add(key)
            prepared_items.append(prepared)
        jobs: list[dict[str, Any]] = []
        for prepared in prepared_items:
            try:
                job, status, queue_item = self._submit_prepared_process(prepared)
            except ValueError as exc:
                self._json({"error": str(exc)}, status=400)
                return
            jobs.append(
                {
                    **self._job_payload(job),
                    "http_status": status,
                    "queue": queue_item,
                }
            )
        self._json(
            {
                "batch_id": batch_id,
                "jobs": jobs,
                "count": len(jobs),
                "parallel_jobs": settings.api_parallel_jobs,
            },
            status=202,
        )

    def _prepare_process_payload(self, payload: dict[str, Any]) -> _PreparedProcess:
        settings = self.api_context.settings
        payload = submitted(payload)  # before anything fills in a default: what the request names, and nothing internal
        check_switches(payload, ("force",))
        source = payload.get("path") or payload.get("source_path")
        if not isinstance(source, str) or not source.strip().strip("\"'").strip():
            raise ValueError("missing path")
        if "\x00" in source:
            raise ValueError("invalid path")
        try:
            source_path = normalize_source_path(source).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(str(exc)) from exc
        if "unattended_highlights" in payload and type(payload["unattended_highlights"]) is not bool:
            raise ValueError("unattended_highlights must be a JSON boolean")
        flow = flow_fields_from_payload(settings.jobs_dir, payload)
        if flow:
            # The global highlights default is for Full Auto runs: a flow job's queued options pin it off.
            payload = flow_job_payload(payload)
        if payload.get("unattended_highlights", getattr(settings, "unattended_highlights_enabled", False)) and payload.get("skip_transcribe"):
            raise ValueError("Unattended highlights require transcription")
        job_encoder_override(payload.get("render_video_encoder"))
        job_vertical_mode(payload.get("vertical_mode"))
        new_job = _force_new(payload) or bool(payload.get("force", False))
        raw_priority = payload.get("priority")
        if raw_priority is None or raw_priority == "":
            raw_priority = 0
        priority = safe_int(raw_priority) if type(raw_priority) in (int, str) else None
        if priority is None or not -(2**63) <= priority < 2**63:
            raise ValueError("priority must be a signed 64-bit integer")
        context = validate_job_context(settings, payload)
        recipe_id = context.get("recipe_id")
        recipe = None
        if recipe_id:
            recipe = automation_repository_for(settings).get_recipe(recipe_id)
            if recipe is None:
                raise ValueError(f"recipe not found: {recipe_id}")
        return _PreparedProcess(payload, source_path, flow, new_job, priority, context, recipe)

    def _submit_prepared_process(self, prepared: _PreparedProcess) -> tuple[Job, int, dict[str, Any] | None]:
        # Serialize reuse and enqueue so identical requests find the same queue entry.
        with job_creation_lock(self.api_context.settings.jobs_dir):
            return self._create_and_queue_job(prepared)

    def _create_and_queue_job(self, prepared: _PreparedProcess) -> tuple[Job, int, dict[str, Any] | None]:
        settings = self.api_context.settings
        queue_repository = self.api_context.queue_repository
        payload = prepared.payload
        try:
            job_args = {
                "batch_id": bounded_text(payload.get("batch_id"), 80) or None,
                "batch_index": safe_int(payload.get("batch_index")),
                "batch_size": safe_int(payload.get("batch_size")),
                **prepared.flow,
            }
            # Reuse matches the file and its mode: the same stage of the same flow (and, for a finish, the same rough
            # cut), or an unlinked (Full Auto) job. A video with another picture than the request says is no answer.
            asked = options_of_payload({**payload, RECIPE_SNAPSHOT: prepared.recipe})
            job = create_job(
                settings, prepared.source, force=prepared.force, **job_args,
                accept=lambda found: makes_what_is_asked(
                    queue_repository.process_options(found.job_dir.name), asked, found,
                    planned_vertical_mode(found.job_dir), normalized_vertical_mode(settings.vertical_mode),
                ),
            )
        except OSError as exc:
            raise ValueError(str(exc)) from exc
        apply_job_context(settings, job, prepared.context)
        if job.status != "pending" and not prepared.force:
            existing = queue_repository.get_by_job(job.job_dir.name)
            if job.status in TERMINAL_STATUSES:
                return job, 200, existing
            # Older versions could mark a job queued before rejecting its recipe.
            if job.status != "queued" or existing is not None:
                return job, 202, existing
        if job.status != "queued":
            job.set_status("queued")
        queued_payload = dict(payload)
        queued_payload.pop("force_new", None)
        queued_payload["path"] = str(job.source_path)
        queued_payload["_runtime_settings_snapshot"] = snapshot_runtime_settings(settings)
        queued_payload.pop("_recipe_snapshot", None)
        if prepared.recipe is not None:
            queued_payload["_recipe_snapshot"] = prepared.recipe
        queue_item = queue_repository.enqueue(
            job.job_dir.name,
            queued_payload,
            priority=prepared.priority,
        )
        return job, 202, queue_item

    # Opt-in normalization of local browser screen captures. Every command below is built from
    # fixed arguments plus the temporary upload path; no client input reaches ffmpeg or ffprobe.
    def _probe_capture_file(self, path: Path) -> dict[str, Any]:
        settings = self.api_context.settings
        command = [
            str(settings.ffprobe_path),
            "-v", "error",
            "-f", "webm",
            "-show_format", "-show_streams",
            "-of", "json",
            str(path),
        ]
        try:
            result = run_command(command, timeout=SCREEN_CAPTURE_PROBE_TIMEOUT_SECONDS, stop_process_tree=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ScreenCaptureError("browser screen capture could not be inspected") from exc
        if result.returncode != 0:
            detail = _capture_error_detail(result.stderr)
            message = "browser screen capture is not a valid WebM"
            raise ScreenCaptureError(f"{message}: {detail}" if detail else message)
        try:
            info = json.loads(result.stdout)
        except (TypeError, ValueError) as exc:
            raise ScreenCaptureError("browser screen capture probe returned invalid data") from exc
        if not isinstance(info, dict) or not isinstance(info.get("streams"), list):
            raise ScreenCaptureError("browser screen capture probe returned invalid data")
        return info

    def _run_capture_ffmpeg(self, command: list[str], stage: str, timeout: float) -> None:
        try:
            result = run_command(command, timeout=timeout, stop_process_tree=True)
        except subprocess.TimeoutExpired as exc:
            raise ScreenCaptureError(
                f"browser screen capture {stage} timed out after {math.ceil(timeout)} s"
            ) from exc
        except OSError as exc:
            raise ScreenCaptureError(f"browser screen capture {stage} could not be completed") from exc
        if result.returncode != 0:
            detail = _capture_error_detail(result.stderr)
            message = f"browser screen capture {stage} failed"
            raise ScreenCaptureError(f"{message}: {detail}" if detail else message)

    @staticmethod
    def _new_capture_temp(source: Path, cleanup_paths: list[Path]) -> Path:
        handle, name = tempfile.mkstemp(
            prefix=f".{source.name}.capture-", suffix=".webm", dir=str(source.parent)
        )
        os.close(handle)
        path = Path(name)
        cleanup_paths.append(path)
        return path

    @staticmethod
    def _remove_capture_files(paths: list[Path]) -> None:
        pending = list(paths)
        deadline = time.monotonic() + SCREEN_CAPTURE_CLEANUP_RETRY_SECONDS
        while pending:
            locked: list[Path] = []
            for path in pending:
                try:
                    path.unlink(missing_ok=True)
                except PermissionError:
                    locked.append(path)
                except OSError:
                    logging.getLogger(__name__).warning("Could not remove the capture file %s", path.name)
            if not locked:
                return
            if time.monotonic() >= deadline:
                for path in locked:
                    logging.getLogger(__name__).warning("The capture file %s is still in use; not removed", path.name)
                return
            pending = locked
            time.sleep(0.1)

    def _normalize_screen_capture(self, source: Path, cleanup_paths: list[Path]) -> Path:
        settings = self.api_context.settings
        source_info = self._probe_capture_file(source)
        video_streams = _capture_streams(source_info, "video")
        if not video_streams:
            raise ScreenCaptureError("browser screen capture has no video track")
        width = video_streams[0].get("width")
        height = video_streams[0].get("height")
        if type(width) is not int or type(height) is not int or not (2 <= width <= 7680 and 2 <= height <= 4320):
            raise ScreenCaptureError("browser screen capture dimensions are unsupported")
        width += width % 2
        height += height % 2
        has_audio = bool(_capture_streams(source_info, "audio"))
        timeout = screen_capture_timeout_seconds(width, height, _capture_duration_seconds(source_info))

        # A browser tab can resize while recording. Use one canvas for all decoded frames
        # so later trim and concat filters see a single size and aspect ratio.
        canvas = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )
        remuxed = self._new_capture_temp(source, cleanup_paths)
        command = [
            str(settings.ffmpeg_path), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "webm", "-i", str(source),
            "-map", "0:v:0", "-vf", canvas, "-c:v", "libvpx-vp9",
            "-deadline", "realtime", "-cpu-used", "6", "-crf", "20", "-b:v", "0", "-row-mt", "1",
        ]
        if has_audio:
            command.extend(["-map", "0:a:0", "-c:a", "copy"])
        command.extend(["-f", "webm", str(remuxed)])
        self._run_capture_ffmpeg(command, "normalization", timeout)

        duration = _capture_duration_seconds(self._probe_capture_file(remuxed))
        if duration is None:
            raise ScreenCaptureError("browser screen capture has no finite duration")

        if has_audio:
            final = remuxed
        else:
            # anullsrc is unbounded on its own: -t pins it to the video duration.
            final = self._new_capture_temp(source, cleanup_paths)
            command = [
                str(settings.ffmpeg_path), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "webm", "-i", str(remuxed),
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "libopus", "-b:a", "64k",
                "-t", f"{duration:.6f}",
                "-f", "webm", str(final),
            ]
            self._run_capture_ffmpeg(
                command, "silent audio insertion", screen_capture_timeout_seconds(width, height, duration)
            )

        final_info = self._probe_capture_file(final)
        if not _capture_streams(final_info, "video"):
            raise ScreenCaptureError("browser screen capture has no video track")
        if not _capture_streams(final_info, "audio"):
            if has_audio:
                raise ScreenCaptureError("browser screen capture audio track could not be preserved")
            raise ScreenCaptureError("browser screen capture has no audio track")
        if _capture_duration_seconds(final_info) is None:
            raise ScreenCaptureError("browser screen capture has no finite duration")
        return final

    def _route_upload_recording(self, _matched: RouteMatch, query: str) -> None:
        settings = self.api_context.settings
        params = parse_qs(query)
        filename = (params.get("filename") or [""])[0]
        screen_capture = (params.get("screen_capture") or [""])[0] == "1"
        if not filename:
            self._json({"error": "missing filename"}, status=400)
            return
        try:
            target = recording_upload_path(settings, filename)
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
            return
        if screen_capture and target.suffix.lower() != ".webm":
            self._json({"error": "browser screen capture uploads require a .webm filename"}, status=400)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._json({"error": "invalid Content-Length"}, status=400)
            return
        if length <= 0:
            self._json({"error": "empty upload"}, status=400)
            return
        if settings.recording_upload_max_bytes > 0 and length > settings.recording_upload_max_bytes:
            self._json(
                {
                    "error": (
                        "upload exceeds RECORDING_UPLOAD_MAX_BYTES "
                        f"({settings.recording_upload_max_bytes})"
                    ),
                    "max_bytes": settings.recording_upload_max_bytes,
                },
                status=413,
            )
            return
        settings.input_recordings_dir.mkdir(parents=True, exist_ok=True)
        temp_path = target.with_name(f".{target.name}.uploading")
        remaining = length
        cleanup_paths: list[Path] = []
        try:
            with temp_path.open("wb") as handle:
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise OSError("upload interrupted")
                    handle.write(chunk)
                    remaining -= len(chunk)
            if screen_capture:
                normalized = self._normalize_screen_capture(temp_path, cleanup_paths)
                normalized.replace(temp_path)
            temp_path.replace(target)
            self._remove_capture_files(cleanup_paths)
        except ScreenCaptureError as exc:
            self._remove_capture_files([temp_path, *cleanup_paths])
            self._json({"error": str(exc)}, status=400)
            return
        except OSError as exc:
            self._remove_capture_files([temp_path, *cleanup_paths])
            self._json({"error": str(exc)}, status=500)
            return
        stat = target.stat()
        self._json(
            {
                "name": target.name,
                "path": str(target.resolve()),
                "relative_path": str(
                    target.relative_to(settings.input_recordings_dir.resolve())
                ),
                "size_bytes": stat.st_size,
                "modified_at": int(stat.st_mtime),
            },
            status=201,
        )
