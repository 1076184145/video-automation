from __future__ import annotations

import os
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from .automation import AutomationRepository
from .credentials import SystemCredentialStore
from .current_video import (
    RENDER_INVALID_MESSAGE,
    RENDER_OUTDATED_MESSAGE,
    readable_plan,
    source_spans,
    video_is_damaged,
    video_is_outdated,
)
from .cuts_version import EMPTY_CUT_PLAN_MESSAGE, has_empty_cut_plan
from .library import LibraryRepository
from .job_options import is_command, with_records
from .jobs import load_job, safe_job_dir, valid_job_name
from .path_security import has_linklike_entries, regular_file
from .providers.bilibili import BilibiliHttpTransport, BilibiliProvider
from .preferences import PreferenceRepository
from .pipeline_spec import pipeline_stage_contract
from .publish_center import PublishRepository, PublishService
from .quality_gate import evaluate_quality_gate
from .task_queue import QueueRepository


_REPOSITORIES: dict[Path, LibraryRepository] = {}
_INDEXED_DATABASES: set[Path] = set()
_REPOSITORY_LOCK = threading.Lock()
_AUTOMATION_REPOSITORIES: dict[Path, AutomationRepository] = {}
_QUEUE_REPOSITORIES: dict[Path, QueueRepository] = {}
_PUBLISH_REPOSITORIES: dict[Path, PublishRepository] = {}
_PUBLISH_SERVICES: dict[Path, PublishService] = {}
_PREFERENCE_REPOSITORIES: dict[Path, PreferenceRepository] = {}


def library_database_path(settings: Any) -> Path:
    jobs_dir = Path(settings.jobs_dir)
    return jobs_dir.parent / "library.sqlite3"


def repository_for(settings: Any) -> LibraryRepository:
    database_path = library_database_path(settings).resolve()
    with _REPOSITORY_LOCK:
        repository = _REPOSITORIES.get(database_path)
        if repository is None:
            repository = LibraryRepository(database_path)
            _REPOSITORIES[database_path] = repository
        if database_path not in _INDEXED_DATABASES:
            repository.index_existing_jobs(Path(settings.jobs_dir))
            _INDEXED_DATABASES.add(database_path)
    return repository


def automation_repository_for(settings: Any) -> AutomationRepository:
    database_path = library_database_path(settings).resolve()
    with _REPOSITORY_LOCK:
        repository = _AUTOMATION_REPOSITORIES.get(database_path)
        if repository is None:
            repository = AutomationRepository(database_path)
            _AUTOMATION_REPOSITORIES[database_path] = repository
    return repository


def queue_repository_for(settings: Any) -> QueueRepository:
    database_path = library_database_path(settings).resolve()
    with _REPOSITORY_LOCK:
        repository = _QUEUE_REPOSITORIES.get(database_path)
        if repository is None:
            repository = QueueRepository(database_path)
            _QUEUE_REPOSITORIES[database_path] = repository
    return repository


def delete_job_records(settings: Any, job_name: str) -> None:
    """Delete every database projection for a job in one transaction."""
    database_path = library_database_path(settings)
    if not database_path.exists():
        return
    connection = sqlite3.connect(database_path, timeout=10)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        existing = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        statements = (
            ("stage_runs", "DELETE FROM stage_runs WHERE job_name = ?"),
            ("pipeline_runs", "DELETE FROM pipeline_runs WHERE job_name = ?"),
            ("task_queue", "DELETE FROM task_queue WHERE job_name = ?"),
            ("revisions", "DELETE FROM revisions WHERE job_name = ?"),
            ("publish_attempts", "DELETE FROM publish_attempts WHERE job_name = ?"),
            ("preference_events", "DELETE FROM preference_events WHERE job_name = ?"),
            ("job_index", "DELETE FROM job_index WHERE job_name = ?"),
        )
        with connection:
            for table, statement in statements:
                if table in existing:
                    connection.execute(statement, (str(job_name),))
    finally:
        connection.close()


class _UnavailableBilibiliTransport:
    def validate(self, _token: str, _client_id: str) -> dict[str, Any]:
        return {"can_publish": False}


def _bilibili_transport_for(settings: Any):
    base_url = str(
        getattr(settings, "bilibili_api_base_url", "")
        or os.environ.get("BILIBILI_API_BASE_URL", "")
    ).strip()
    endpoints = getattr(settings, "bilibili_api_endpoints", None)
    if not isinstance(endpoints, dict):
        endpoints = {
            "validate": os.environ.get("BILIBILI_VALIDATE_PATH", ""),
            "create_upload": os.environ.get("BILIBILI_CREATE_UPLOAD_PATH", ""),
            "complete_upload": os.environ.get("BILIBILI_COMPLETE_UPLOAD_PATH", ""),
            "publish": os.environ.get("BILIBILI_PUBLISH_PATH", ""),
            "query": os.environ.get("BILIBILI_QUERY_PATH", ""),
        }
    try:
        return BilibiliHttpTransport(base_url, endpoints)
    except ValueError:
        return _UnavailableBilibiliTransport()


def publish_repository_for(settings: Any) -> PublishRepository:
    database_path = library_database_path(settings).resolve()
    with _REPOSITORY_LOCK:
        repository = _PUBLISH_REPOSITORIES.get(database_path)
        if repository is None:
            repository = PublishRepository(database_path)
            _PUBLISH_REPOSITORIES[database_path] = repository
    return repository


def credential_store_for(settings: Any):
    store = getattr(settings, "credential_store", None)
    if store is not None and all(hasattr(store, method) for method in ("get", "set", "delete")):
        return store
    return SystemCredentialStore()


def preference_repository_for(settings: Any) -> PreferenceRepository:
    database_path = library_database_path(settings).resolve()
    with _REPOSITORY_LOCK:
        repository = _PREFERENCE_REPOSITORIES.get(database_path)
        if repository is None:
            repository = PreferenceRepository(database_path)
            _PREFERENCE_REPOSITORIES[database_path] = repository
    return repository


def publish_service_for(settings: Any) -> PublishService:
    database_path = library_database_path(settings).resolve()
    repository = publish_repository_for(settings)
    with _REPOSITORY_LOCK:
        service = _PUBLISH_SERVICES.get(database_path)
        if service is None:
            provider = BilibiliProvider(credential_store_for(settings), _bilibili_transport_for(settings))
            service = PublishService(repository, {"bilibili": provider})
            _PUBLISH_SERVICES[database_path] = service
    return service


def structured_error(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    action: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "retryable": retryable,
    }
    if action:
        error["action"] = action
    if details is not None:
        error["details"] = details
    return {"error": error}


def empty_cut_plan_error() -> dict[str, Any]:
    return structured_error("cut_plan_empty", EMPTY_CUT_PLAN_MESSAGE, action="open_review_cuts")


def outdated_video_error(job_dir: Path) -> dict[str, Any] | None:
    """Why the job's video cannot be delivered as the result of its cut plan; None if nothing is known against it."""
    if has_linklike_entries(job_dir):
        return structured_error("unsafe_job_artifact", "Links or reparse points in job artifacts are not permitted")
    if has_empty_cut_plan(job_dir):
        return empty_cut_plan_error()
    damaged = video_is_damaged(job_dir)
    if not damaged and not video_is_outdated(job_dir):
        return None
    plan = readable_plan(job_dir)
    if plan is not None and not source_spans(plan):  # every clip is dropped: rendering again would fail
        return empty_cut_plan_error()
    if damaged:
        return structured_error("render_invalid", RENDER_INVALID_MESSAGE, action="rerun_render")
    return structured_error("render_outdated", RENDER_OUTDATED_MESSAGE, action="rerun_render")


def _publish_connector_policy_error(
    settings: Any, provider: str
) -> dict[str, Any] | None:
    if not bool(getattr(settings, "publish_enabled", False)):
        return structured_error(
            "publish_disabled",
            "Publishing connectors are disabled",
            action="open_settings",
        )

    configured = getattr(settings, "publish_providers", ())
    if isinstance(configured, str):
        configured = configured.replace("\n", ",").replace("，", ",").split(",")
    allowed = {
        str(item).strip().casefold()
        for item in configured
        if str(item).strip()
    }
    provider_id = str(provider or "").strip().casefold()
    if provider_id not in allowed:
        return structured_error(
            "publish_provider_not_allowed",
            "Publish provider is not enabled",
            action="open_settings",
            details={"provider": str(provider or "").strip()},
        )
    return None


def validate_job_context(settings: Any, payload: dict[str, Any]) -> dict[str, str | None]:
    """Resolve explicit changes and project defaults without indexing a job or creating snapshots."""
    context = {
        key: str(payload[key] or "").strip() or None
        for key in ("project_id", "creator_kit_id", "recipe_id") if key in payload
    }
    project_id = context.get("project_id")
    if project_id:
        project = repository_for(settings).get_project(project_id)
        if project is None:
            raise ValueError("project not found")
        if not context.get("creator_kit_id") and project.get("default_kit_id"):
            context["creator_kit_id"] = project["default_kit_id"]
    kit_id = context.get("creator_kit_id")
    if kit_id and repository_for(settings).get_creator_kit(kit_id) is None:
        raise ValueError("creator kit not found")
    return context


def attach_job_context(settings: Any, job: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return apply_job_context(settings, job, validate_job_context(settings, payload))


def apply_job_context(settings: Any, job: Any, context: dict[str, str | None]) -> dict[str, Any]:
    repository = repository_for(settings)
    job_name = Path(job.job_dir).name
    repository.index_job(
        job_name,
        job_dir=job.job_dir,
        source_path=job.source_path,
        status=str(job.status),
        created_at=str(job.created_at),
        updated_at=str(job.updated_at),
    )
    current = repository.get_indexed_job(job_name) or {}
    if not context:
        return current
    snapshot_id = current.get("creator_kit_snapshot_id")
    if "creator_kit_id" in context:
        kit_id = context["creator_kit_id"]
        snapshot_id = repository.snapshot_creator_kit(kit_id)["id"] if kit_id else None
    return repository.assign_job(
        job_name,
        project_id=context.get("project_id", current.get("project_id")),
        creator_kit_snapshot_id=snapshot_id,
        recipe_id=context.get("recipe_id", current.get("recipe_id")),
    ) or {}


def job_library_fields(settings: Any, job_name: str) -> dict[str, Any]:
    repository = repository_for(settings)
    indexed = repository.get_indexed_job(job_name) or {}
    return {
        "id": job_name,
        "project_id": indexed.get("project_id"),
        "recipe_id": indexed.get("recipe_id"),
        "creator_kit_snapshot_id": indexed.get("creator_kit_snapshot_id"),
        "revision": repository.latest_revision_number(job_name),
        "capabilities": ["review", "enhance", "export", "advanced"],
    }


def job_library_fields_map(settings: Any, job_names: list[str]) -> dict[str, dict[str, Any]]:
    contexts = repository_for(settings).get_job_contexts(job_names)
    return {
        job_name: _job_library_payload(job_name, contexts.get(job_name, {}))
        for job_name in job_names
    }


def _job_library_payload(job_name: str, indexed: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job_name,
        "project_id": indexed.get("project_id"),
        "recipe_id": indexed.get("recipe_id"),
        "creator_kit_snapshot_id": indexed.get("creator_kit_snapshot_id"),
        "revision": int(indexed.get("revision") or 0),
        "capabilities": ["review", "enhance", "export", "advanced"],
    }


def dispatch_library_request(
    settings: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]] | None:
    normalized = "/" + path.strip("/")
    if not normalized.startswith("/api/v1/"):
        return None
    # Decode individual path components, never the complete route. An encoded
    # slash belongs to the supplied ID, not to our route syntax.
    parts = [unquote(part) for part in normalized.strip("/").split("/")]
    resource = parts[2] if len(parts) >= 3 else ""
    resource_id = parts[3] if len(parts) >= 4 else ""
    if resource == "jobs" and len(parts) >= 5 and parts[4] in {"quality", "revisions"}:
        if not valid_job_name(resource_id):
            return 400, structured_error("validation_error", "Invalid job ID")
    repository = repository_for(settings)
    payload = payload or {}

    if normalized == "/api/v1/capabilities" and method == "GET":
        return 200, {
            "version": 1,
            "local_first": True,
            "pipeline_stages": pipeline_stage_contract(),
            "features": {
                "projects": True,
                "creator_kits": True,
                "revisions": True,
                "recipes": True,
                "smart_queue": True,
                "quality_gate": True,
                "preference_learning": True,
                "publish_connectors": True,
                # A job can be given its own framing (vertical_mode); a server without this ignores it.
                "job_vertical_mode": True,
            },
        }

    try:
        if resource == "projects":
            return _dispatch_projects(repository, method, resource_id, payload)
        if resource == "creator-kits":
            return _dispatch_creator_kits(repository, method, resource_id, payload)
        if resource == "recipes":
            return _dispatch_recipes(automation_repository_for(settings), method, resource_id, payload)
        if resource == "queue":
            action = parts[4] if len(parts) >= 5 else ""
            return _dispatch_queue(settings, queue_repository_for(settings), method, resource_id, action, payload)
        if resource == "publish-targets":
            return _dispatch_publish_targets(settings, method, resource_id, parts, payload)
        if resource == "publish-attempts":
            action = parts[4] if len(parts) >= 5 else ""
            return _dispatch_publish_attempts(settings, method, resource_id, action, payload)
        if resource == "jobs" and len(parts) in {5, 6} and parts[4] == "revisions":
            revision_id = parts[5] if len(parts) >= 6 else ""
            return _dispatch_revisions(repository, method, resource_id, revision_id)
        if resource == "jobs" and len(parts) == 5 and parts[4] == "quality":
            if method != "GET":
                return 405, structured_error("method_not_allowed", "Method not allowed")
            job_dir = safe_job_dir(Path(settings.jobs_dir), resource_id)
            if job_dir is None:
                raise ValueError("invalid job_id")
            if load_job(job_dir / "job.json") is None:
                return 404, structured_error("not_found", "Job not found")
            return 200, evaluate_job_quality(settings, resource_id)
        if resource == "preferences":
            return _dispatch_preferences(preference_repository_for(settings), method, resource_id)
    except ValueError as exc:
        return 400, structured_error("validation_error", str(exc))

    return 404, structured_error("not_found", "API resource not found")


def evaluate_job_quality(settings: Any, job_name: str, *, confirm_short_clips: str = "") -> dict[str, Any]:
    job_dir = safe_job_dir(Path(settings.jobs_dir), job_name)
    if job_dir is None or load_job(job_dir / "job.json") is None:
        raise ValueError("invalid job_id")
    if has_linklike_entries(job_dir):
        return {"status": "blocked", "blocking": [{"code": "unsafe_job_artifact", "message": "Links or reparse points in job artifacts are not permitted"}], "advisory": [], "passed": []}
    repository = repository_for(settings)
    indexed = repository.get_indexed_job(job_name) or {}
    snapshot_id = indexed.get("creator_kit_snapshot_id")
    snapshot = repository.get_creator_kit_snapshot(snapshot_id) if snapshot_id else None
    kit = snapshot.get("payload", {}) if snapshot else {}
    subtitle_style = kit.get("subtitle_style") if isinstance(kit.get("subtitle_style"), dict) else {}
    cover_style = kit.get("cover_style") if isinstance(kit.get("cover_style"), dict) else {}
    metadata_style = kit.get("metadata_style") if isinstance(kit.get("metadata_style"), dict) else {}
    policy = metadata_style.get("quality_gate") if isinstance(metadata_style.get("quality_gate"), dict) else {}
    policy = dict(policy)
    if kit.get("aspect"):
        policy.setdefault("aspect", kit["aspect"])
    policy.setdefault("subtitle_max_chars_per_line", subtitle_style.get("max_chars_per_line", 18))
    policy.setdefault("subtitle_max_lines", subtitle_style.get("max_lines", 2))
    policy.setdefault("cover_required", bool(cover_style.get("required", False)))
    return evaluate_quality_gate(job_dir, policy, confirm_short_clips=confirm_short_clips)


def _dispatch_preferences(
    repository: PreferenceRepository,
    method: str,
    action: str,
) -> tuple[int, dict[str, Any]]:
    if action == "export":
        if method != "GET":
            return 405, structured_error("method_not_allowed", "Method not allowed")
        return 200, repository.export()
    if action:
        return 404, structured_error("not_found", "Preference resource not found")
    if method == "GET":
        return 200, repository.summary()
    if method == "DELETE":
        return 200, {"cleared": repository.clear()}
    return 405, structured_error("method_not_allowed", "Method not allowed")


def _dispatch_publish_targets(
    settings: Any,
    method: str,
    target_id: str,
    parts: list[str],
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    targets = [{
        "id": "bilibili",
        "name": "Bilibili",
        "authorization": "operating_system_credential_store",
        "requires_platform_approval": True,
        "manual_fallback": True,
        "sandbox_supported": True,
    }]
    action = parts[4] if len(parts) >= 5 else ""
    account_id = parts[5] if len(parts) >= 6 else ""
    if target_id == "bilibili" and action == "credentials":
        store = credential_store_for(settings)
        if method == "POST" and not account_id:
            account = str(payload.get("account_id") or "").strip()
            client_id = str(payload.get("client_id") or "").strip()
            access_token = str(payload.get("access_token") or "").strip()
            if not account or not client_id or not access_token:
                raise ValueError("account_id, client_id, and access_token are required")
            reference = f"bilibili:{account[:120]}"
            secret = {
                "client_id": client_id,
                "access_token": access_token,
            }
            refresh_token = str(payload.get("refresh_token") or "").strip()
            if refresh_token:
                secret["refresh_token"] = refresh_token
            store.set(reference, json.dumps(secret, ensure_ascii=False, separators=(",", ":")))
            return 200, {
                "provider": "bilibili",
                "account_id": account,
                "credential_ref": reference,
                "configured": True,
            }
        if method == "DELETE" and account_id:
            reference = f"bilibili:{account_id[:120]}"
            store.delete(reference)
            return 200, {"deleted": True, "credential_ref": reference}
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if method != "GET":
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if target_id:
        target = next((item for item in targets if item["id"] == target_id), None)
        if target is None:
            return 404, structured_error("not_found", "Publish target not found")
        return 200, target
    return 200, {"items": targets, "count": len(targets)}


def _dispatch_publish_attempts(
    settings: Any,
    method: str,
    attempt_id: str,
    action: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    repository = publish_repository_for(settings)
    if not attempt_id:
        if method == "GET":
            items = repository.list_attempts(job_name=str(payload.get("job_id") or "").strip() or None)
            return 200, {"items": items, "count": len(items)}
        if method == "POST":
            job_id = payload.get("job_id")
            provider = str(payload.get("provider") or "bilibili").strip()
            job_dir = safe_job_dir(Path(settings.jobs_dir), job_id)
            if job_dir is None or load_job(job_dir / "job.json") is None:
                raise ValueError("invalid job_id")
            refusal = outdated_video_error(job_dir)
            if refusal is not None:
                return 409, refusal
            video_path = job_dir / "final.mp4"
            if not regular_file(video_path):
                video_path = job_dir / "review.mp4"
            if not regular_file(video_path):
                raise ValueError("final.mp4 or review.mp4 is required before publishing")
            package_path = job_dir / "publish_package.json"
            publish_payload = {
                key: value
                for key, value in payload.items()
                if key not in {"credential_ref", "access_token", "refresh_token", "client_secret"}
            }
            publish_payload["video_path"] = str(video_path)
            attempt = repository.create_attempt(
                job_id,
                provider,
                credential_ref=str(payload.get("credential_ref") or "").strip() or None,
                payload=publish_payload,
                total_bytes=video_path.stat().st_size,
                manual_package_path=str(package_path) if regular_file(package_path) else None,
            )
            preference_repository_for(settings).record(
                "publish_selection", {"platform": provider}, job_name=job_id
            )
            return 201, attempt
        return 405, structured_error("method_not_allowed", "Method not allowed")
    attempt = repository.get(attempt_id)
    if attempt is None:
        return 404, structured_error("not_found", "Publish attempt not found")
    if method == "GET" and not action:
        return 200, attempt
    if method != "POST":
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if action in {"start", "retry"}:
        job_dir = safe_job_dir(Path(settings.jobs_dir), attempt["job_name"])
        if job_dir is None or load_job(job_dir / "job.json") is None:
            raise ValueError("invalid job_id")
        stored_file = Path(str((attempt.get("payload") or {}).get("video_path") or ""))
        if stored_file not in {job_dir / "final.mp4", job_dir / "review.mp4"} or not regular_file(stored_file):
            raise ValueError("invalid publish artifact")
        refusal = outdated_video_error(job_dir)
        if refusal is not None:
            return 409, refusal
    if action in {"start", "retry", "sync"}:
        policy_error = _publish_connector_policy_error(settings, attempt["provider"])
        if policy_error is not None:
            return 403, policy_error
    service = publish_service_for(settings)
    if action in {"start", "retry"}:
        return 200, service.run_attempt(attempt_id)
    if action == "sync":
        return 200, service.sync_attempt(attempt_id)
    return 404, structured_error("not_found", "Publish action not found")


def _dispatch_queue(
    settings: Any,
    repository: QueueRepository,
    method: str,
    queue_id: str,
    action: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    if not queue_id:
        if method == "GET":
            items = repository.list_items()
            return 200, {**repository.control_state(), "items": items, "count": len(items)}
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if queue_id == "pause" and method == "POST":
        return 200, repository.set_global_paused(True)
    if queue_id == "resume" and method == "POST":
        return 200, repository.set_global_paused(False)
    if queue_id == "reorder" and method == "POST":
        ids = payload.get("ids")
        if not isinstance(ids, list):
            raise ValueError("ids must be a list")
        items = repository.reorder([str(value) for value in ids])
        return 200, {"items": items, "count": len(items)}

    item = repository.get(queue_id)
    if item is None:
        return 404, structured_error("not_found", "Queue item not found")
    if method == "GET" and not action:
        return 200, item
    if method == "DELETE" and not action:
        updated = repository.cancel(queue_id) or item
        _project_queue_control(settings, updated)
        return 200, updated
    if method != "POST":
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if action == "pause":
        updated = repository.pause(queue_id) or item
        _project_queue_control(settings, updated)
        return 200, updated
    if action == "resume":
        updated = repository.resume(queue_id) or item
        _project_queue_control(settings, updated)
        return 200, updated
    if action == "cancel":
        updated = repository.cancel(queue_id) or item
        _project_queue_control(settings, updated)
        return 200, updated
    if action == "retry-stage":
        if item.get("status") not in {"failed", "completed", "canceled"}:
            raise ValueError("stage retry requires a terminal queue item")
        retried = repository.retry_stage(queue_id, str(payload.get("stage") or ""), payload=_stage_payload(settings, repository, item))
        if retried:
            _project_queue_control(settings, retried)
        return 200, retried or item
    return 404, structured_error("not_found", "Queue action not found")


def _stage_payload(settings: Any, repository: QueueRepository, item: dict[str, Any]) -> dict[str, Any] | None:
    """What to queue for a stage of an item whose last work was a command; None keeps the payload of a run."""
    payload = item.get("payload")
    if not is_command(payload):
        return None
    job_name = str(item.get("job_name") or "")
    options = repository.process_options(job_name)
    job_dir = safe_job_dir(Path(settings.jobs_dir), job_name)
    job = load_job(job_dir / "job.json") if job_dir is not None else None
    if job is not None:
        options = with_records(options, job)
    return {**options, **{name: payload[name] for name in ("path", "_runtime_settings_snapshot") if name in payload}}


def _project_queue_control(settings: Any, item: dict[str, Any]) -> None:
    """Update job.json only when queue ownership has reached a stable boundary."""
    job_name = str(item.get("job_name") or "")
    job_dir = safe_job_dir(Path(settings.jobs_dir), job_name)
    if job_dir is None:
        return
    job = load_job(job_dir / "job.json")
    if job is None:
        return
    status = str(item.get("status") or "")
    if status == "canceled":
        job.cancel()
    elif status == "paused":
        job.set_status("paused")
    elif status == "pending" and job.status in {"paused", "failed", "canceled", "needs_review", "done"}:
        job.set_status("queued")


def _dispatch_recipes(
    repository: AutomationRepository,
    method: str,
    recipe_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    if recipe_id == "import":
        if method != "POST":
            return 405, structured_error("method_not_allowed", "Method not allowed")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ValueError("items must be a list")
        imported = []
        created = 0
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("each recipe must be an object")
            recipe, was_created = repository.import_client_recipe(item.get("client_id"), item)
            imported.append(recipe)
            created += 1 if was_created else 0
        return 200, {
            "items": imported,
            "created": created,
            "existing": len(imported) - created,
        }
    if not recipe_id:
        if method == "GET":
            items = repository.list_recipes()
            return 200, {"items": items, "count": len(items)}
        if method == "POST":
            return 201, repository.create_recipe(payload)
    else:
        if method == "GET":
            recipe = repository.get_recipe(recipe_id)
            if recipe is None:
                return 404, structured_error("not_found", "Recipe not found")
            return 200, recipe
        if method == "POST":
            recipe = repository.update_recipe(recipe_id, payload)
            if recipe is None:
                return 404, structured_error("not_found", "Recipe not found")
            return 200, recipe
        if method == "DELETE":
            if not repository.delete_recipe(recipe_id):
                return 404, structured_error("not_found", "Recipe not found")
            return 200, {"deleted": True, "id": recipe_id}
    return 405, structured_error("method_not_allowed", "Method not allowed")


def record_job_revision(
    settings: Any,
    job_name: str,
    kind: str,
    payload: dict[str, Any],
    *,
    summary: str = "",
    before_commit: Callable[[dict[str, Any]], None] | None = None,
    revision_id: str | None = None,
) -> dict[str, Any]:
    return repository_for(settings).create_revision(
        job_name,
        kind,
        payload,
        summary=summary,
        before_commit=before_commit,
        revision_id=revision_id,
    )


def _dispatch_revisions(
    repository: LibraryRepository,
    method: str,
    job_name: str,
    revision_id: str,
) -> tuple[int, dict[str, Any]]:
    if method != "GET":
        return 405, structured_error("method_not_allowed", "Method not allowed")
    if not revision_id:
        items = repository.list_revisions(job_name)
        return 200, {"items": items, "count": len(items)}
    revision = repository.get_revision(revision_id)
    if revision is None or revision["job_name"] != job_name:
        return 404, structured_error("not_found", "Revision not found")
    return 200, revision


def _dispatch_projects(
    repository: LibraryRepository,
    method: str,
    project_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    if not project_id:
        if method == "GET":
            items = repository.list_projects(include_archived=bool(payload.get("include_archived")))
            return 200, {"items": items, "count": len(items)}
        if method == "POST":
            return 201, repository.create_project(payload)
    else:
        if method == "GET":
            project = repository.get_project(project_id)
            if project is None:
                return 404, structured_error("not_found", "Project not found")
            jobs = repository.list_indexed_jobs(project_id=project_id)
            return 200, {**project, "jobs": jobs, "job_count": len(jobs)}
        if method == "POST":
            project = repository.update_project(project_id, payload)
            if project is None:
                return 404, structured_error("not_found", "Project not found")
            return 200, project
        if method == "DELETE":
            deleted = repository.delete_project(project_id)
            if not deleted:
                return 404, structured_error("not_found", "Project not found")
            return 200, {"deleted": True, "id": project_id}
    return 405, structured_error("method_not_allowed", "Method not allowed")


def _dispatch_creator_kits(
    repository: LibraryRepository,
    method: str,
    kit_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    if not kit_id:
        if method == "GET":
            items = repository.list_creator_kits()
            return 200, {"items": items, "count": len(items)}
        if method == "POST":
            return 201, repository.create_creator_kit(payload)
    else:
        if method == "GET":
            kit = repository.get_creator_kit(kit_id)
            if kit is None:
                return 404, structured_error("not_found", "Creator kit not found")
            return 200, kit
        if method == "POST":
            kit = repository.update_creator_kit(kit_id, payload)
            if kit is None:
                return 404, structured_error("not_found", "Creator kit not found")
            return 200, kit
        if method == "DELETE":
            deleted = repository.delete_creator_kit(kit_id)
            if not deleted:
                return 404, structured_error("not_found", "Creator kit not found")
            return 200, {"deleted": True, "id": kit_id}
    return 405, structured_error("method_not_allowed", "Method not allowed")
