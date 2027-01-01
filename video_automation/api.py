from __future__ import annotations

import secrets
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .api_context import (
    APIContext,
    allowed_api_origins as _allowed_api_origins,
    default_api_origins as _default_api_origins,
    normalize_origin as _normalize_origin,
)
from .api_http_utils import (
    event_last_id as _event_last_id,
    format_sse as _format_sse,
    parse_range as _parse_range,
)
from .api_job_utils import (
    bounded_text as _bounded_text,
    job_feedback as _job_feedback,
    job_files as _job_files,
    job_is_terminal as _job_is_terminal,
    job_runtime_state as _job_runtime_state,
    pid_is_alive as _pid_is_alive,
    publish_job_dir_event as _publish_job_dir_event,
    record_transcript_preferences as _record_transcript_preferences,
    remove_render_outputs as _remove_render_outputs,
    safe_float as _safe_float,
    safe_int as _safe_int,
    save_clip_feedback as _save_clip_feedback,
    segments_to_srt as _segments_to_srt,
    srt_time as _srt_time,
    string_list as _string_list,
    transcript_summary as _transcript_summary,
    update_transcript_from_editor as _update_transcript_from_editor,
    validate_transcript_segments as _validate_transcript_segments,
)
from .api_routes_base import CoreHTTPRoutes
from .api_routes_enhancements import EnhancementRoutes
from .api_routes_jobs import JobRoutes, recover_interrupted_saves, resume_held_transcript_saves
from .api_routes_system import SystemRoutes
from .api_security import browser_launch_url, is_loopback_api_host, new_session_token, require_safe_api_binding
from .api_settings import (
    normalize_env_updates as _normalize_env_updates,
    update_env_file as _update_env_file,
)
from .api_system import (
    TOOLS_INSTALL_LOCK,
    TOOLS_INSTALL_STATE,
    health_response as _health_response,
    publish_package_queue as _publish_package_queue,
    recording_files as _recording_files,
    recording_upload_path as _recording_upload_path,
    resume_tombstone_cleanup as _resume_tombstone_cleanup,
    run_tools_install as _run_tools_install,
    schedule_tombstone_cleanup as _schedule_tombstone_cleanup,
    set_tools_install_state as _set_tools_install_state,
    tools_install_snapshot as _tools_install_snapshot,
)
from .config import Settings
from .covers import generate_cover_candidates
from .events import configure_event_store
from .hooks import generate_uvr_plan
from .io_utils import read_json_file, write_json_atomic
from .job_options import flags
from .jobs import Job, load_job, safe_job_dir
from .library_api import (
    automation_repository_for,
    library_database_path,
    queue_repository_for,
)
from .llm_tools import generate_highlights, generate_metadata
from .pipeline_spec import PIPELINE_STAGE_SPECS
from .publish import generate_publish_package
from .profiles import (
    PIPELINE_FLAG_NAMES,
    apply_profile_flags,
    apply_profile_settings,
    job_encoder_override,
    job_vertical_mode,
)
from .project_exports import generate_project_exports
from .render import render_final_video, render_highlight_video
from .render_timeline_map import final_video_is_vertical
from .segments import generate_platform_segments
from .subtitle_translation import translate_subtitles, translated_clipped_ass_name, translated_final_video_name
from .queue_worker import QueueWorkerProcess
from .runtime_config import apply_runtime_settings_snapshot
from .task_queue import QueueControlRequested
from .recovery import backup_database, ensure_database_ready, ensure_job_capacity
from .transcribe import warm_transcription_backend
from .pipeline_executor import process_job

# Keep the historical composition-root imports available to existing callers.
__all__ = [
    "AutomationHTTPServer", "RERUN_STATUS", "create_server", "serve",
    "_allowed_api_origins", "_default_api_origins", "_normalize_origin",
    "_event_last_id", "_format_sse", "_parse_range",
    "_bounded_text", "_job_feedback", "_job_files", "_job_is_terminal",
    "_job_runtime_state", "_pid_is_alive", "_publish_job_dir_event",
    "_record_transcript_preferences", "_remove_render_outputs", "_safe_float",
    "_safe_int", "_save_clip_feedback", "_segments_to_srt", "_srt_time",
    "_string_list", "_transcript_summary", "_update_transcript_from_editor",
    "_validate_transcript_segments", "_normalize_env_updates", "_update_env_file",
    "TOOLS_INSTALL_LOCK", "TOOLS_INSTALL_STATE", "_health_response",
    "_publish_package_queue", "_recording_files", "_recording_upload_path",
    "_resume_tombstone_cleanup", "_run_tools_install", "_schedule_tombstone_cleanup",
    "_set_tools_install_state", "_tools_install_snapshot", "generate_uvr_plan",
    "APIContext", "Any", "BaseHTTPRequestHandler", "Callable", "CoreHTTPRoutes",
    "EnhancementRoutes", "Iterator", "Job", "JobRoutes", "PIPELINE_FLAG_NAMES",
    "PIPELINE_STAGE_SPECS", "Path", "QueueControlRequested", "QueueWorkerProcess",
    "Settings", "SystemRoutes", "ThreadingHTTPServer", "annotations",
    "apply_profile_flags", "apply_profile_settings", "apply_runtime_settings_snapshot",
    "automation_repository_for", "backup_database", "configure_event_store",
    "contextmanager", "datetime", "ensure_database_ready", "ensure_job_capacity",
    "generate_cover_candidates", "generate_highlights", "generate_metadata",
    "generate_platform_segments", "generate_project_exports", "generate_publish_package",
    "library_database_path", "load_job", "process_job", "queue_repository_for",
    "read_json_file", "render_final_video", "render_highlight_video", "replace",
    "require_safe_api_binding", "threading", "translate_subtitles",
    "translated_clipped_ass_name", "translated_final_video_name",
    "warm_transcription_backend", "write_json_atomic",
]

RERUN_STATUS = {name: spec.status for name, spec in PIPELINE_STAGE_SPECS.items()}


class AutomationHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR can allow multiple live processes to bind the
    # same port and split incoming requests between different code versions.
    allow_reuse_address = False
    # Connections that wait to be accepted (the default is 5). A job page asks for more at once, and on a busy computer
    # Windows refuses those that find no place: a script that is refused leaves the page empty.
    request_queue_size = 128

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        queue_worker: QueueWorkerProcess | None,
    ):
        self.queue_worker = queue_worker
        self.session_token = new_session_token()
        # A separate read-only media capability for browser elements that cannot send custom headers.
        self.stream_capability_key = secrets.token_bytes(32)
        self._launch_lock = threading.Lock()
        self._launch_ticket: tuple[str, float] | None = None
        super().__init__(server_address, handler)

    def new_launch_ticket(self) -> str:
        # A browser command line must never carry the long-lived administrator secret.
        with self._launch_lock:
            ticket = secrets.token_urlsafe(32)
            self._launch_ticket = (ticket, time.monotonic() + 60)
            return ticket

    def redeem_launch_ticket(self, candidate: str) -> bool:
        with self._launch_lock:
            ticket = self._launch_ticket
            if ticket is None or ticket[1] <= time.monotonic() or not secrets.compare_digest(ticket[0], candidate):
                return False
            self._launch_ticket = None
            return True

    def get_request(self):
        connection, address = super().get_request()
        # Bound idle request headers/body and stalled clients; SSE heartbeats arrive every 15 seconds.
        connection.settimeout(60)
        return connection, address

    def server_close(self) -> None:
        if self.queue_worker is not None:
            self.queue_worker.stop()
        super().server_close()


def create_server(settings: Settings, *, start_queue_worker: bool = True) -> ThreadingHTTPServer:
    require_safe_api_binding(settings)
    database_path = library_database_path(settings)
    ensure_database_ready(database_path)
    configure_event_store(database_path)
    handler = _handler_class(settings)
    if database_path.is_file():
        backup_database(database_path, keep=5)
    _resume_tombstone_cleanup(settings.jobs_dir)
    queue_worker = QueueWorkerProcess(settings) if start_queue_worker else None
    server = AutomationHTTPServer((settings.api_host, settings.api_port), handler, queue_worker)
    try:
        handler.api_context.set_bound_port(server.server_port)
        # Only once this process holds the API port: a process that fails to bind (another API serves these
        # jobs) leaves their saves alone. Both run before the first request is served and the worker starts.
        recover_interrupted_saves(settings)  # before held edits resume, so they start from settled job files
        resume_held_transcript_saves(handler.api_context)
        if queue_worker is not None:
            queue_worker.start()
    except Exception:
        server.server_close()
        raise
    return server


def serve(settings: Settings) -> None:
    server = create_server(settings)
    host = settings.api_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    base = f"http://{host}:{server.server_port}"
    print(f"Video Automation API listening on {base}", flush=True)
    if sys.stdout.isatty():
        if is_loopback_api_host(settings.api_host):
            print("Open this private session link (do not share):", flush=True)
            print(browser_launch_url(base, server.session_token), flush=True)
        else:
            print("Use your configured HTTPS reverse proxy; private session token (do not share):", flush=True)
            print(server.session_token, flush=True)
    else:
        print("For headless API access, set VIDEO_AUTOMATION_API_TOKEN securely before startup.", flush=True)
    server.serve_forever()


def _start_transcription_warmup(settings: Settings) -> None:
    if settings.whisper_backend not in {"funasr", "funasr-whisper", "funasr-faster-whisper"}:
        return
    if not settings.funasr_persistent_worker:
        return
    threading.Thread(target=warm_transcription_backend, args=(settings,), daemon=True).start()


def _handler_class(settings: Settings) -> type[BaseHTTPRequestHandler]:
    context = APIContext(settings)

    class Handler(
        EnhancementRoutes,
        JobRoutes,
        SystemRoutes,
        CoreHTTPRoutes,
        BaseHTTPRequestHandler,
    ):
        api_context = context

    return Handler

def _execute_queue_item(settings: Settings, item: dict[str, Any]) -> None:
    job_name = str(item.get("job_name") or "")
    job_dir = safe_job_dir(Path(settings.jobs_dir), job_name)
    if job_dir is None:
        raise RuntimeError(f"queued job not found: {job_name}")
    job = load_job(job_dir / "job.json")
    if job is None:
        raise RuntimeError(f"queued job not found: {job_name}")
    ensure_job_capacity(settings, job.source_path)
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    write_json_atomic(job.job_dir / "run_config.json", {
        "queue_id": item.get("id"),
        "attempt": item.get("attempt"),
        "retry_stage": item.get("retry_stage"),
        "runtime_settings": payload.get("_runtime_settings_snapshot"),
        "recipe": payload.get("_recipe_snapshot"),
        # A per-job override set by "retry on the CPU": it applies to this job only, never to .env.
        "render_video_encoder_override": payload.get("render_video_encoder") or None,
        "vertical_mode_override": payload.get("vertical_mode") or None,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
    })
    job_settings, options = _queued_process_config(settings, payload)
    retry_stage = str(item.get("retry_stage") or "").strip()
    def control_callback() -> str | None:
        return _queue_control_action(settings, str(item.get("id") or ""))
    command = str(payload.get("_command") or "").strip()
    if command:
        _execute_managed_job_command(
            job_settings,
            job,
            command,
            payload.get("_command_payload") if isinstance(payload.get("_command_payload"), dict) else {},
            control_callback=control_callback,
        )
        return
    if retry_stage:
        if retry_stage not in RERUN_STATUS:
            raise RuntimeError(f"unsupported retry stage: {retry_stage}")
        options.update({
            "force": True,
            "selected_stages": [retry_stage],
            "expand_selected_dependencies": False,
            "completion_status": "needs_review",
        })
    options["control_callback"] = control_callback
    process_job(job_settings, job, **options)
    if job.status == "failed":
        raise RuntimeError(job.error or "job failed")


def _execute_managed_job_command(
    settings: Settings,
    job: Job,
    command: str,
    payload: dict[str, Any],
    *,
    control_callback: Callable[[], str | None],
) -> None:
    def check_control() -> None:
        action = control_callback()
        if action in {"paused", "canceled"}:
            raise QueueControlRequested(action)

    check_control()
    if command == "generate_covers":
        if payload.get("frame_only") is True:
            # Credentials can change while a job waits. A frame-only request must stay local.
            settings = replace(settings, cover_api_key="", openai_api_key="", google_api_key="")
        try:
            generate_cover_candidates(
                settings,
                job.job_dir,
                title=str(payload.get("title") or "").strip(),
                style=str(payload.get("style") or "short_video").strip(),
                count=int(payload.get("count") or settings.cover_count),
                aspects=[str(value) for value in payload.get("aspects", [])]
                if isinstance(payload.get("aspects"), list)
                else None,
            )
        finally:
            _publish_job_dir_event(job.job_dir)
        check_control()
        return
    if command == "generate_segments":
        generate_platform_segments(
            settings,
            job.job_dir,
            platforms=_string_list(payload.get("platforms")),
            force=bool(payload.get("force", False)),
        )
    elif command == "generate_metadata":
        generate_metadata(
            settings,
            job.job_dir,
            platform=str(payload.get("platform") or "douyin"),
            force=bool(payload.get("force", False)),
        )
    elif command == "generate_highlights":
        generate_highlights(settings, job.job_dir, force=bool(payload.get("force", False)))
    elif command == "generate_publish_package":
        generate_publish_package(
            settings,
            job.job_dir,
            platforms=_string_list(payload.get("platforms")),
            force=bool(payload.get("force", False)),
        )
    elif command == "generate_project_export":
        generate_project_exports(
            settings,
            job.job_dir,
            targets=_string_list(payload.get("targets")),
            include_clips=bool(payload.get("include_clips", False)),
            force=bool(payload.get("force", False)),
        )
    elif command == "translate_subtitles":
        target_language = str(payload.get("target_language") or "zh").strip() or "zh"
        translate_subtitles(
            settings,
            job.job_dir,
            target_language=target_language,
            force=bool(payload.get("force", False)),
        )
    elif command == "render_highlight":
        highlight_cut = payload.get("highlight_cut") if isinstance(payload.get("highlight_cut"), dict) else {}
        status_path = job.job_dir / "highlight_render_status.json"
        status_base = {
            "output": "highlight.mp4",
            "duration_seconds": highlight_cut.get("duration_seconds", 0),
            "selected_clip_count": highlight_cut.get("selected_clip_count", 0),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        with _managed_render_status(job, status_path, status_base, "highlight video") as (on_wait, on_acquired):
            render_highlight_video(
                settings,
                job.job_dir,
                job.source_path,
                force=True,
                resource_wait_callback=on_wait,
                resource_acquired_callback=on_acquired,
                control_callback=control_callback,
            )
        return
    elif command == "render_translated_subtitles":
        target_language = str(payload.get("target_language") or "zh").strip() or "zh"
        output_filename = str(payload.get("output_filename") or translated_final_video_name(target_language))
        status_path = job.job_dir / f"subtitle_translation_render_{target_language}.json"
        status_base = {
            "target_language": target_language,
            "output": output_filename,
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        preview = read_json_file(job.job_dir / "final_render_preview.json") or {}
        # Saved edits remove the preview, and a video for another platform replaces it.
        vertical = final_video_is_vertical(job.job_dir)
        with _managed_render_status(job, status_path, status_base, "translated subtitles") as (on_wait, on_acquired):
            render_final_video(
                settings,
                job.job_dir,
                job.source_path,
                force=True,
                vertical=bool(preview.get("vertical", False)) if vertical is None else vertical,
                burn_subtitles=True,
                subtitle_filename=translated_clipped_ass_name(target_language),
                output_filename=output_filename,
                refresh_web_preview=False,  # web_preview.mp4 stays the preview of final.mp4, as for a video for another platform
                resource_wait_callback=on_wait,
                resource_acquired_callback=on_acquired,
                control_callback=control_callback,
            )
        return
    else:
        raise RuntimeError(f"unsupported managed job command: {command}")
    check_control()
    _publish_job_dir_event(job.job_dir)


@contextmanager
def _managed_render_status(
    job: Job,
    status_path: Path,
    status_base: dict[str, Any],
    description: str,
) -> Iterator[tuple[Callable[[], None], Callable[[], None]]]:
    """Persist render transitions and notify clients even on failure or cancellation."""
    try:
        write_json_atomic(status_path, {
            **status_base, "status": "rendering", "message": f"Rendering {description}.",
        })
        yield (
            lambda: write_json_atomic(status_path, {
                **status_base, "status": "waiting_for_gpu", "message": f"Waiting for GPU to render {description}.",
            }),
            lambda: write_json_atomic(status_path, {
                **status_base, "status": "rendering", "message": f"GPU available. Rendering {description}.",
            }),
        )
        write_json_atomic(status_path, {
            **status_base,
            "status": "done",
            "completed_at": datetime.now().isoformat(timespec="seconds"),
        })
    except QueueControlRequested:
        write_json_atomic(status_path, {**status_base, "status": "canceled"})
        raise
    except Exception as exc:
        write_json_atomic(status_path, {**status_base, "status": "failed", "error": str(exc)})
        raise
    finally:
        _publish_job_dir_event(job.job_dir)


def _queue_control_action(settings: Settings, queue_id: str) -> str | None:
    current = queue_repository_for(settings).get(queue_id)
    if not current:
        return "canceled"
    if current.get("cancel_requested"):
        return "canceled"
    if current.get("pause_requested"):
        return "paused"
    return None


def _queued_process_config(settings: Settings, payload: dict[str, Any]) -> tuple[Settings, dict[str, Any]]:
    settings = apply_runtime_settings_snapshot(settings, payload.get("_runtime_settings_snapshot"))
    effective, recipe = dict(payload), None
    recipe_id = str(payload.get("recipe_id") or "").strip()
    if recipe_id:
        recipe = payload.get("_recipe_snapshot")
        if not isinstance(recipe, dict):
            recipe = automation_repository_for(settings).get_recipe(recipe_id)
        if recipe is None:
            raise RuntimeError(f"recipe not found: {recipe_id}")
        effective = {**recipe.get("options", {}), **effective}
        effective["recipe_stages"] = recipe.get("stages", [])
    profile = str(effective.get("profile") or "").strip()
    job_settings = apply_profile_settings(settings, profile)
    if "unattended_highlights" in effective:
        if type(effective["unattended_highlights"]) is not bool:
            raise ValueError("unattended_highlights must be a JSON boolean")
        job_settings = replace(job_settings, unattended_highlights_enabled=effective["unattended_highlights"])
    if "source_integrity_scan" in effective:
        job_settings = replace(
            job_settings,
            source_integrity_scan_enabled=bool(effective.get("source_integrity_scan", False)),
        )
    # The job's own payload may pin its encoder ("retry on the CPU"); the global RENDER_VIDEO_ENCODER is untouched.
    encoder_override = job_encoder_override(payload.get("render_video_encoder"))
    if encoder_override:
        job_settings = replace(job_settings, render_video_encoder=encoder_override)
    vertical_mode = job_vertical_mode(payload.get("vertical_mode"))
    if vertical_mode:
        job_settings = replace(job_settings, vertical_mode=vertical_mode)
    options = {
        "force": bool(effective.get("force", False)),
        # A request that names a flag means it, also where the job's profile switches it on.
        **{PIPELINE_FLAG_NAMES[flag]: on for flag, on in flags(payload, recipe).items()},
        "skip_transcribe": bool(effective.get("skip_transcribe", False)),
        "progress_enabled": False,
        "whisper_language": str(effective.get("whisper_language") or "").strip() or None,
        "selected_stages": effective.get("recipe_stages") if isinstance(effective.get("recipe_stages"), list) else None,
    }
    return job_settings, options


def _run_single_stage(
    settings: Settings,
    job: Job,
    stage: str,
    options: dict[str, Any],
    *,
    control_callback: Callable[[], str | None] | None = None,
) -> None:
    """Compatibility entry point backed by the canonical pipeline implementation."""
    if stage not in RERUN_STATUS:
        raise ValueError(f"unsupported stage: {stage}")
    job_settings, process_options = _queued_process_config(
        settings,
        {"path": str(job.source_path), **dict(options)},
    )
    process_options.update({
        "force": True,
        "selected_stages": [stage],
        "expand_selected_dependencies": False,
        "completion_status": "needs_review",
        "control_callback": control_callback,
    })
    process_job(job_settings, job, **process_options)
