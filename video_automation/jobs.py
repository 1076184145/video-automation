from __future__ import annotations

import json
import logging
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from .config import Settings
from .error_advisor import advise_error
from .events import publish_event
from .io_utils import write_json_atomic
from .pipeline_spec import PIPELINE_STAGE_SPECS
from .path_security import checked_local_directory, checked_local_source, local_absolute_path, nofollow_stat, regular_file
from .resources import CrossProcessFileLock


TERMINAL_STATUSES = {"needs_review", "done", "failed", "canceled"}
READY_STATUSES = {"needs_review", "done", "canceled"}
PIPELINE_STATUSES = {spec.status for spec in PIPELINE_STAGE_SPECS.values()}
_ALLOWED_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"queued", "failed", "canceled"},
    "queued": {"paused", "failed", "canceled", "needs_review", "done"},
    "paused": {"queued", "failed", "canceled"},
    "needs_review": {"queued", "done", "failed", "canceled"},
    "done": {"queued", "needs_review", "failed", "canceled"},
    "failed": {"queued", "needs_review", "canceled"},
    "canceled": {"queued", "needs_review"},
    "canceling": {"canceled", "failed"},
}


class InvalidJobTransition(RuntimeError):
    pass

WINDOWS_ABSOLUTE_IN_QUOTES_RE = re.compile(r"""["']([A-Za-z]:[\\/][^"']+)["']""")
MAX_PERSISTED_ERROR_BYTES = 16 * 1024
ERROR_TRUNCATION_MARKER = "\n...[error truncated]"
# A 3-stage video ("flow") links its stage jobs: the stage-1 rough cut and the stage-3 vertical finish made from
# the creator's own edit share a flow_id, and the stage-3 job names its stage-1 job in parent_job.
FLOW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
FLOW_STAGES = frozenset({1, 2, 3})


def utc_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def safe_stem(path: Path) -> str:
    allowed = []
    for char in path.stem:
        if char.isalnum() or char in ("-", "_"):
            allowed.append(char)
        elif char.isspace():
            allowed.append("-")
    value = "".join(allowed).strip("-_")
    return value[:80] or "recording"


@dataclass
class Job:
    source_path: Path
    job_dir: Path
    batch_id: str | None = None
    batch_index: int | None = None
    batch_size: int | None = None
    flow_id: str | None = None
    flow_stage: int | None = None
    parent_job: str | None = None
    status: str = "pending"
    error: str | None = None
    error_advice: dict[str, Any] | None = None
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    current_stage: str | None = None
    stage_progress: float | None = None
    stage_message: str | None = None
    stage_started_at: str | None = None
    stage_estimate_seconds: float | None = None
    state_version: int = 0
    _save_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    @property
    def state_path(self) -> Path:
        return self.job_dir / "job.json"

    @property
    def log_path(self) -> Path:
        return self.job_dir / "job.log"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path),
            "job_dir": str(self.job_dir),
            "batch_id": self.batch_id,
            "batch_index": self.batch_index,
            "batch_size": self.batch_size,
            "flow_id": self.flow_id,
            "flow_stage": self.flow_stage,
            "parent_job": self.parent_job,
            "status": self.status,
            "error": self.error,
            "error_advice": self.error_advice,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "current_stage": self.current_stage,
            "stage_progress": self.stage_progress,
            "stage_message": self.stage_message,
            "stage_started_at": self.stage_started_at,
            "stage_estimate_seconds": self.stage_estimate_seconds,
            "state_version": self.state_version,
        }

    def save(self) -> None:
        with self._save_lock:
            self.updated_at = datetime.now().isoformat(timespec="seconds")
            self.state_version = max(0, int(self.state_version)) + 1
            self.job_dir.mkdir(parents=True, exist_ok=True)
            payload = self.to_dict()
            write_json_atomic(self.state_path, payload)
        try:
            publish_event("job", payload)
        except Exception:
            logging.getLogger(__name__).debug("failed to publish job event", exc_info=True)

    def set_status(self, status: str) -> None:
        self._validate_transition(status)
        self.status = status
        self.error = None
        self.error_advice = None
        self.save()

    def _validate_transition(self, status: str) -> None:
        target = str(status)
        if target == self.status:
            return
        if self.status in PIPELINE_STATUSES:
            if target in PIPELINE_STATUSES | {"paused", "failed", "canceled", "needs_review", "done"}:
                return
            raise InvalidJobTransition(f"invalid job transition: {self.status} -> {target}")
        allowed = _ALLOWED_STATUS_TRANSITIONS.get(self.status)
        if allowed is not None and target not in allowed:
            raise InvalidJobTransition(f"invalid job transition: {self.status} -> {target}")

    def start_stage(self, status: str, stage: str, *, message: str | None = None) -> None:
        if status not in PIPELINE_STATUSES:
            raise InvalidJobTransition(f"unknown pipeline status: {status}")
        if self.status not in {"pending", "queued", "paused"} | PIPELINE_STATUSES:
            raise InvalidJobTransition(f"cannot start stage {stage} while job is {self.status}")
        self.status = status
        self.error = None
        self.error_advice = None
        self.current_stage = stage
        self.stage_progress = 0.0
        self.stage_message = message
        self.stage_started_at = datetime.now().isoformat(timespec="seconds")
        self.save()

    def update_stage_progress(self, percent: float | None, *, message: str | None = None) -> None:
        self.stage_progress = None if percent is None else round(max(0.0, min(100.0, percent)), 2)
        if message is not None:
            self.stage_message = message
        self.save()

    def complete_stage(self) -> None:
        self.stage_progress = 100.0
        self.save()

    def request_cancel(self) -> None:
        """Project a cooperative cancellation request without claiming completion."""
        if self.status not in {"queued", "paused"} | PIPELINE_STATUSES:
            raise InvalidJobTransition(f"cannot request cancellation while job is {self.status}")
        self.status = "canceling"
        self.error = None
        self.error_advice = None
        self.stage_message = "Cancellation requested; waiting for the worker to stop."
        self.save()

    def cancel(self, message: str = "Canceled by user") -> None:
        """Mark cancellation complete after no worker owns the job anymore."""
        if self.status != "canceling":
            self._validate_transition("canceled")
        self.status = "canceled"
        self.error = None
        self.error_advice = None
        self.stage_progress = None
        self.stage_message = message
        self.save()

    def fail(self, error: str) -> None:
        self._validate_transition("failed")
        self.status = "failed"
        bounded_error = _bounded_error(error)
        self.error = bounded_error
        self.error_advice = advise_error(bounded_error, stage=self.current_stage)
        self.save()


def _bounded_error(error: str) -> str:
    encoded = str(error).encode("utf-8", errors="replace")
    if len(encoded) <= MAX_PERSISTED_ERROR_BYTES:
        return encoded.decode("utf-8", errors="replace")
    marker = ERROR_TRUNCATION_MARKER.encode("utf-8")
    prefix = encoded[: MAX_PERSISTED_ERROR_BYTES - len(marker)].decode("utf-8", errors="ignore")
    return prefix + ERROR_TRUNCATION_MARKER


def configure_job_logger(job: Job) -> logging.Logger:
    logger = logging.getLogger(f"video_automation.job.{job.job_dir.name}")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except OSError:
            pass
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    file_handler = RotatingFileHandler(job.log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(stream)
    logger.addHandler(file_handler)
    logger.propagate = False
    return logger


def close_job_logger(logger: logging.Logger) -> None:
    """Release per-job file handles so completed jobs can be deleted on Windows."""
    handlers = list(getattr(logger, "handlers", ()) or ())
    for handler in handlers:
        remove_handler = getattr(logger, "removeHandler", None)
        if callable(remove_handler):
            remove_handler(handler)
        try:
            handler.flush()
            handler.close()
        except OSError:
            pass


def find_existing_job(
    settings: Settings,
    source_path: Path,
    *,
    flow_id: str | None = None,
    flow_stage: int | None = None,
    parent_job: str | None = None,
    accept: Callable[[Job], bool] | None = None,
) -> Job | None:
    """The newest job for this source file in the same mode that ``accept`` takes.

    A 3-stage flow job matches only the same stage of the same flow with the same parent (a finish of the rough cut
    it came from); a request without a flow link (Full Auto, the CLI, older clients) matches only jobs without one.
    So a rough cut, a vertical finish and a Full Auto run of one file never stand in for each other, a retry finds
    its own job even when another flow used the file since, and an edit brought back for a regenerated rough cut
    never gets the earlier rough cut's finish.
    """
    try:
        root = checked_local_directory(settings.jobs_dir)
    except (OSError, ValueError):
        return None
    source_text = str(checked_local_source(source_path))
    wanted = (flow_id, flow_stage, parent_job) if flow_id else (None, None, None)
    for entry in sorted(root.iterdir(), reverse=True):
        directory = safe_job_dir(root, entry.name)
        job = load_job(directory / "job.json") if directory is not None else None
        if job is None or str(job.source_path) != source_text:
            continue
        if (job.flow_id, job.flow_stage, job.parent_job) == wanted:
            if accept is None or accept(job):
                return job
    return None


def stored_flow_fields(data: dict[str, Any]) -> dict[str, Any]:
    """The flow link of a saved job.json; a malformed value reads as no link."""
    flow_id = data.get("flow_id")
    flow_stage = data.get("flow_stage")
    parent_job = data.get("parent_job")
    if not isinstance(flow_id, str) or not FLOW_ID_RE.match(flow_id):
        return {"flow_id": None, "flow_stage": None, "parent_job": None}
    return {
        "flow_id": flow_id,
        "flow_stage": flow_stage if type(flow_stage) is int and flow_stage in FLOW_STAGES else None,
        "parent_job": parent_job if isinstance(parent_job, str) and 0 < len(parent_job) <= 200 else None,
    }


def flow_fields_from_payload(jobs_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate the optional flow link of a /process request.

    Returns {} when the request carries none, else flow_id, flow_stage and parent_job. parent_job must name an
    existing job of the same flow. Raises ValueError for anything malformed.
    """
    flow_id = payload.get("flow_id")
    flow_stage = payload.get("flow_stage")
    parent_job = payload.get("parent_job")
    if flow_id in (None, "") and flow_stage is None and parent_job in (None, ""):
        return {}
    if not isinstance(flow_id, str) or not FLOW_ID_RE.match(flow_id):
        raise ValueError("flow_id must be 1-80 letters, digits, '.', '_' or '-'")
    if type(flow_stage) is not int or flow_stage not in FLOW_STAGES:
        raise ValueError("flow_stage must be 1, 2 or 3")
    if parent_job in (None, ""):
        return {"flow_id": flow_id, "flow_stage": flow_stage, "parent_job": None}
    if not isinstance(parent_job, str) or parent_job.startswith(".") or any(sep in parent_job for sep in "/\\"):
        raise ValueError("parent_job must be a job name")
    parent_dir = safe_job_dir(jobs_dir, parent_job)
    if parent_dir is None or parent_dir == Path(jobs_dir).resolve():
        raise ValueError("parent_job must be a job name")
    parent = load_job(parent_dir / "job.json")
    if parent is None:
        raise ValueError(f"parent job not found: {parent_job}")
    if parent.flow_id != flow_id:
        raise ValueError("parent_job belongs to another flow")
    return {"flow_id": flow_id, "flow_stage": flow_stage, "parent_job": parent_dir.name}


def flow_job_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The options of a 3-stage flow job, with unattended highlights pinned off.

    A flow's stages are a plain rough cut and a plain vertical finish, so UNATTENDED_HIGHLIGHTS_ENABLED (a default
    for Full Auto runs) must neither reject them nor turn them into highlight runs. Asking for highlights on a flow
    job is an error.
    """
    if payload.get("unattended_highlights") is True:
        raise ValueError("unattended_highlights cannot be used with a 3-stage flow job")
    return {**payload, "unattended_highlights": False}


def _valid_path_component(name: str) -> bool:
    """Accept one portable filename component, not path syntax from any OS."""
    return (
        bool(name)
        and name not in {".", ".."}
        and not name.endswith((".", " "))
        and not any(char in '/\\:<>"|?*%' or ord(char) < 32 or ord(char) == 127 for char in name)
        and not PureWindowsPath(name).is_reserved()
    )


def valid_job_name(job_name: str) -> bool:
    """Validate an opaque directory name before any filesystem access.

    Generated names can contain Unicode letters, digits, hyphens and underscores.
    Preserve portable names from earlier jobs too, but never aliases, hidden jobs,
    Windows drive/device paths, separators or encoded path syntax.
    """
    return (
        isinstance(job_name, str)
        and 0 < len(job_name) <= 255
        and not job_name.lstrip().startswith(".")
        and not job_name.startswith(" ")
        and _valid_path_component(job_name)
    )


def valid_relative_file_path(filename: str) -> bool:
    """Validate slash-separated relative file paths before any resolve/stat.

    Nested export files are legitimate. Empty, dot and dot-dot components,
    Windows separators/drive qualifiers and device names are not.
    """
    return isinstance(filename, str) and all(_valid_path_component(part) for part in filename.split("/"))


def safe_job_dir(jobs_dir: Path, job_name: str) -> Path | None:
    """Resolve one opaque job name underneath jobs_dir; never resolve a bad input.

    Route parameters arrive percent-decoded after path matching. Lexical validation
    precedes filesystem access, so neither UNC paths nor traversal are probed.
    The resolved job directory must be the intended direct child, not a link to
    a different directory. Callers must not fall back to an unvalidated name.
    """
    if not valid_job_name(job_name):
        return None
    try:
        base = local_absolute_path(Path(jobs_dir))
        try:
            base = checked_local_directory(base)
        except FileNotFoundError:
            # Not-yet-created jobs root: callers will report a missing job.
            pass
        candidate = base / job_name
        # lstat inspects the directory entry rather than its target. Do not follow
        # a job alias (including a Windows junction/reparse point) to another path.
        try:
            entry = nofollow_stat(candidate)
            if not stat.S_ISDIR(entry.st_mode):
                return None
        except FileNotFoundError:
            pass
        job_dir = candidate
    except (OSError, ValueError, RuntimeError):
        return None
    return job_dir


def load_job(state_path: Path) -> Job | None:
    try:
        if not stat.S_ISDIR(nofollow_stat(state_path.parent).st_mode) or not regular_file(state_path):
            return None
        data = json.loads(_read_state(state_path))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("source_path"), str):
        return None
    return _job_from_state(state_path, data, stored_flow_fields(data))


def _read_state(state_path: Path) -> str:
    """The text of a job.json. On Windows a save that replaces it makes it unreadable for a moment, which the page took for a
    job that is gone (see io_utils.replace_file for the other side)."""
    for attempt in range(3):
        try:
            return state_path.read_text(encoding="utf-8")
        except PermissionError:
            time.sleep(0.01 * (attempt + 1))
    return state_path.read_text(encoding="utf-8")


def _job_from_state(state_path: Path, data: dict[str, Any], flow: dict[str, Any]) -> Job:
    """Use the same metadata fallbacks for listing and reusing a saved job."""
    try:
        version = int(data.get("state_version") or 0)
    except (TypeError, ValueError, OverflowError):
        version = 0

    # Unknown dates sort last instead of making an old job look newly created.
    created = data.get("created_at")
    updated = data.get("updated_at")
    created = created if isinstance(created, str) else ""
    updated = updated if isinstance(updated, str) and updated else created
    return Job(
        source_path=Path(data["source_path"]),
        # The caller selected this state file; keep the job rooted beside
        # it even if a stale or tampered payload contains another job_dir.
        job_dir=state_path.parent,
        batch_id=data.get("batch_id"),
        batch_index=data.get("batch_index"),
        batch_size=data.get("batch_size"),
        **flow,
        status=data.get("status", "pending"),
        error=data.get("error"),
        error_advice=data.get("error_advice") if isinstance(data.get("error_advice"), dict) else None,
        created_at=created,
        updated_at=updated,
        current_stage=data.get("current_stage"),
        stage_progress=data.get("stage_progress"),
        stage_message=data.get("stage_message"),
        stage_started_at=data.get("stage_started_at"),
        stage_estimate_seconds=data.get("stage_estimate_seconds"),
        state_version=version,
    )


def list_jobs(settings: Settings) -> list[Job]:
    try:
        root = checked_local_directory(settings.jobs_dir)
    except (OSError, ValueError):
        return []
    jobs = [
        job
        for path in root.iterdir()
        if (directory := safe_job_dir(root, path.name)) is not None
        and (job := load_job(directory / "job.json")) is not None
    ]
    return sorted(jobs, key=lambda job: job.updated_at, reverse=True)


def find_resume_jobs(settings: Settings) -> list[Job]:
    return [job for job in list_jobs(settings) if job.status not in READY_STATUSES]


# "Find this file's job in this mode, else create one" runs one at a time, so identical requests sent at the same
# moment resolve to one job: a re-entrant lock for this process's threads (the API holds it on through queueing the
# job), then an OS file lock beside the jobs folder for other processes on it (the CLI, a second API process). The
# kernel drops the file lock if its process ends. It sits in job-save-locks/, whose job locks never start with ".".
_CREATION_LOCK = threading.RLock()
_creation_depth = 0
_creation_file_lock: CrossProcessFileLock | None = None


def job_creation_lock_path(jobs_dir: Path) -> Path:
    return Path(jobs_dir).resolve().parent / "job-save-locks" / ".create-job.lock"


@contextmanager
def job_creation_lock(jobs_dir: Path) -> Iterator[None]:
    global _creation_depth, _creation_file_lock
    with _CREATION_LOCK:
        if _creation_depth == 0:
            file_lock = CrossProcessFileLock(job_creation_lock_path(jobs_dir), poll_interval_seconds=0.05)
            file_lock.acquire()
            _creation_file_lock = file_lock
        _creation_depth += 1
        try:
            yield
        finally:
            _creation_depth -= 1
            if _creation_depth == 0:
                file_lock, _creation_file_lock = _creation_file_lock, None
                if file_lock is not None:
                    file_lock.release()


def create_job(
    settings: Settings,
    source_path: Path | str,
    *,
    force: bool = False,
    batch_id: str | None = None,
    batch_index: int | None = None,
    batch_size: int | None = None,
    flow_id: str | None = None,
    flow_stage: int | None = None,
    parent_job: str | None = None,
    accept: Callable[[Job], bool] | None = None,
) -> Job:
    resolved = checked_local_source(normalize_source_path(source_path))
    with job_creation_lock(settings.jobs_dir):
        if not force:
            existing = find_existing_job(
                settings, resolved, flow_id=flow_id, flow_stage=flow_stage, parent_job=parent_job, accept=accept,
            )
            if existing:
                return existing
        job_dir = settings.jobs_dir / f"{utc_stamp()}-{safe_stem(resolved)}-{uuid.uuid4().hex}"
        job = Job(
            source_path=resolved,
            job_dir=job_dir,
            batch_id=batch_id,
            batch_index=batch_index,
            batch_size=batch_size,
            flow_id=flow_id,
            flow_stage=flow_stage,
            parent_job=parent_job,
        )
        job.save()
    return job


def normalize_source_path(source_path: Path | str) -> Path:
    text = str(source_path).strip()
    quoted_windows_path = WINDOWS_ABSOLUTE_IN_QUOTES_RE.search(text)
    if quoted_windows_path:
        return Path(quoted_windows_path.group(1).strip())
    while len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    return Path(text)
