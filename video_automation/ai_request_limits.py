"""Local cross-process request limits for remote text and image AI providers only."""
from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import stat
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .provider_errors import ProviderRequestError
from .path_security import local_absolute_path, nofollow_stat
from .url_security import is_loopback_host, require_http_url

MAX_TEXT_REQUEST_BYTES = 2 * 1024 * 1024
MAX_IMAGE_REQUEST_BYTES = 30 * 1024 * 1024


if TYPE_CHECKING:
    from .config import Settings


def _utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _check_directory_chain(path: Path, *, create: bool = False):
    """Walk lexical local components before creating; never follow links/junctions."""
    anchor = Path(path.anchor)
    candidate = anchor
    info = nofollow_stat(candidate)
    for part in path.relative_to(anchor).parts:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory in AI request state path")
        if os.name != "nt" and (
            info.st_uid not in {0, os.geteuid()} or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise ValueError("AI request state parent is writable by other users")
        candidate = candidate / part
        try:
            info = nofollow_stat(candidate)
        except FileNotFoundError:
            if not create:
                return None
            try:
                candidate.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = nofollow_stat(candidate)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("invalid AI request state directory")
    return info


class QuotaStateProblem(RuntimeError):
    """A safe local diagnostic, separate from provider HTTP errors."""

    def __init__(self, status: str, message: str):
        self.status = status
        super().__init__(message)


def _migration_required() -> QuotaStateProblem:
    return QuotaStateProblem(
        "migration_required",
        "AI_LIMIT_STATE_DIR differs from the existing quota state. Stop all app and worker processes, "
        "retain the complete previous quota directory, and have the OS owner migrate and verify the "
        "existing ledger before changing the path. Do not create a new empty ledger. Request was not sent.",
    )


def _prior_state_unknown() -> QuotaStateProblem:
    return QuotaStateProblem(
        "prior_state_unknown",
        "Local remote AI request-limit state is unavailable: the previous default quota location cannot "
        "be safely inspected. A different AI_LIMIT_STATE_DIR cannot be used until the OS owner stops "
        "all app and worker processes, restores safe local access and verifies whether a ledger exists. "
        "Preserve and migrate any existing state; do not assume a link, junction or access error means "
        "the ledger is absent. Request was not sent.",
    )


def _selected_state_unavailable() -> QuotaStateProblem:
    return QuotaStateProblem(
        "unavailable",
        "Local remote AI request-limit state is unavailable. Request was not sent. "
        "The OS owner should check local directory permissions and the existing ledger, or choose an "
        "owner-only absolute local AI_LIMIT_STATE_DIR in .env if previous quota state is verifiably absent. "
        "Stop all app and worker processes before moving any existing ledger; restart after correction.",
    )


def _is_quota_file(name: str) -> bool:
    return name == "daily.sqlite" or name.startswith("daily.sqlite-") or name.startswith("slot-")


def _selected_directory(root: Path, configured: Path | None) -> Path:
    # Keep the original directory by default so upgrading does not reset usage.
    try:
        default = local_absolute_path(root) / "processing" / ".ai-request-limits"
    except (OSError, ValueError):
        if configured is not None:
            raise _prior_state_unknown() from None
        raise _selected_state_unavailable() from None
    if configured is None:
        return default
    try:
        explicit = Path(configured).expanduser()
        if not explicit.is_absolute():
            raise ValueError("AI_LIMIT_STATE_DIR must be an absolute local directory")
        directory = local_absolute_path(explicit)
    except (OSError, ValueError, RuntimeError):
        raise _selected_state_unavailable() from None
    if directory == default:
        return default
    # Only a genuine FileNotFoundError reached along a checked local chain
    # establishes absence. Permission errors and links/reparse points are
    # unknown state, never permission to initialize an empty alternate ledger.
    try:
        previous = _check_directory_chain(default)
        if previous is not None:
            if os.name != "nt" and (previous.st_uid != os.geteuid() or previous.st_mode & 0o022):
                raise ValueError("previous quota directory is not owner-controlled")
            names = [child.name for child in default.iterdir()]
        else:
            names = []
    except (OSError, ValueError):
        raise _prior_state_unknown() from None
    if previous is not None and any(_is_quota_file(name) for name in names):
        try:
            selected = _check_directory_chain(directory)
            same = selected is not None and os.path.samestat(previous, selected)
        except (OSError, ValueError):
            raise _selected_state_unavailable() from None
        if not same:
            raise _migration_required()
    return directory


def _validate_owner_directory(info: os.stat_result) -> None:
    if os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
        raise ValueError("AI request state directory must be owner-only")


def _writable_directory(path: Path, info: os.stat_result) -> bool:
    # os.access alone may accept a mode-restricted path for root; do not use
    # that privilege to silently initialize quota state in an owner-read-only dir.
    if os.name != "nt" and info.st_uid == os.geteuid() and not info.st_mode & stat.S_IWUSR:
        return False
    return os.access(path, os.W_OK | os.X_OK)


def _validate_state_files(directory: Path) -> None:
    for child in directory.iterdir():
        if not _is_quota_file(child.name):
            continue
        try:
            info = nofollow_stat(child)
        except FileNotFoundError:
            # SQLite may remove a transient journal/WAL after it was listed.
            # Never treat the disappearance of a main ledger as benign.
            if child.name.endswith(("-journal", "-wal", "-shm")):
                continue
            raise
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid AI request state file")
        if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077 or not info.st_mode & stat.S_IWUSR):
            raise ValueError("AI request state file must be owner-only and writable")
        if not os.access(child, os.W_OK):
            if child.name.endswith(("-journal", "-wal", "-shm")):
                try:
                    nofollow_stat(child)
                except FileNotFoundError:
                    continue
            raise ValueError("AI request state file is not writable")


def _state_directory(root: Path, configured: Path | None = None, *, create: bool = True) -> Path:
    directory = _selected_directory(root, configured)
    try:
        info = _check_directory_chain(directory)
        if info is not None:
            _validate_owner_directory(info)
            if not _writable_directory(directory, info):
                raise ValueError("AI request state directory is not writable")
            _validate_state_files(directory)
        else:
            # Health and real dispatch use the same read-only path checks.
            # For an absent target inspect the nearest safe existing ancestor
            # without creating anything before admission.
            parent = directory.parent
            parent_info = _check_directory_chain(parent)
            while parent_info is None and parent != parent.parent:
                parent = parent.parent
                parent_info = _check_directory_chain(parent)
            if parent_info is None or not _writable_directory(parent, parent_info):
                raise ValueError("AI request state parent is not writable")
            if create:
                info = _check_directory_chain(directory, create=True)
                _validate_owner_directory(info)
                _validate_state_files(directory)
    except (OSError, ValueError):
        raise _selected_state_unavailable() from None
    return directory


def quota_state_health(settings: Settings) -> dict[str, str | bool]:
    """Inspect location safety without creating files or resetting/reading quota counts."""
    explicit = getattr(settings, "ai_limit_state_dir", None)
    try:
        directory = _state_directory(settings.root, explicit, create=False)
        present = _check_directory_chain(directory) is not None
    except QuotaStateProblem as exc:
        return {"available": False, "status": exc.status, "explicit": explicit is not None, "message": str(exc)}
    except (OSError, ValueError):
        exc = _selected_state_unavailable()
        return {"available": False, "status": exc.status, "explicit": explicit is not None, "message": str(exc)}
    return {
        "available": True, "status": "location_checked" if present else "not_initialized",
        "explicit": explicit is not None,
        "message": "Quota location passed local path checks; actual database availability is checked before each remote request.",
    }


def _private_database(path: Path, timeout: float) -> sqlite3.Connection:
    # Create owner-only where POSIX modes apply; on Windows the user-selected
    # application directory's ACL governs access. Never truncate existing state.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        info = nofollow_stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("invalid AI request state file") from None
        if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise OSError("AI request state file must be owner-only") from None
    else:
        os.close(fd)
    return sqlite3.connect(path, timeout=timeout, isolation_level=None)


def _busy(error: sqlite3.Error) -> bool:
    return getattr(error, "sqlite_errorcode", 0) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def _acquire_slot(directory: Path, max_concurrent: int) -> sqlite3.Connection:
    # Each independent slot DB is only a lock; a live connection holds BEGIN
    # IMMEDIATE until the entire response context closes. There is no timeout
    # lease to expire while a provider is still working. OS/SQLite close the
    # lock even when a worker exits unexpectedly.
    for index in range(max_concurrent):
        connection = _private_database(directory / f"slot-{index}.sqlite", timeout=0)
        try:
            connection.execute("BEGIN IMMEDIATE")
            return connection
        except sqlite3.OperationalError as exc:
            connection.close()
            if not _busy(exc):
                raise
        except BaseException:
            connection.close()
            raise
    raise ProviderRequestError(
        "Remote AI", "local request limit", "rate_limited",
        f"Local concurrent remote AI request limit reached ({max_concurrent}). "
        "Retry after another request completes, or adjust AI_REMOTE_MAX_CONCURRENT in .env and restart.",
    )


def _reserve_daily_attempt(directory: Path, max_daily: int) -> None:
    connection = _private_database(directory / "daily.sqlite", timeout=5)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, attempts INTEGER NOT NULL)")
        day = _utc_day()
        connection.execute("INSERT OR IGNORE INTO daily(day, attempts) VALUES (?, 0)", (day,))
        updated = connection.execute(
            "UPDATE daily SET attempts = attempts + 1 WHERE day = ? AND attempts < ?", (day, max_daily)
        )
        if updated.rowcount != 1:
            raise ProviderRequestError(
                "Remote AI", "local request limit", "quota_exhausted",
                f"Local daily remote AI request limit reached ({max_daily} attempts per UTC day). "
                "Wait until the next UTC day, or adjust AI_REMOTE_MAX_REQUESTS_PER_DAY in .env and restart. "
                "This limit counts requests, not monetary charges.",
            )
        # Reserve before dispatch; failed connections and retries are counted
        # conservatively, so failure cannot be exploited to bypass the limit.
        connection.commit()
    finally:
        connection.close()


@contextmanager
def open_limited_ai_url(
    settings: Settings, request, *, timeout: float, opener, max_request_bytes: int = MAX_TEXT_REQUEST_BYTES,
):
    """Reject oversized bodies, count remote attempts, and hold a slot through response read."""
    body = request.data
    if body is not None and (not isinstance(body, bytes) or len(body) > max_request_bytes):
        raise ProviderRequestError(
            "AI", "local request limit", "provider_error",
            f"AI request body exceeds the allowed size of {max_request_bytes} bytes or is not bounded. "
            "Shorten the input or reduce the reference image; request was not sent.",
        )
    target = urlsplit(require_http_url(request.full_url))
    if is_loopback_host(target.hostname or ""):
        with opener(request, timeout=timeout) as response:
            yield response
        return

    slot = None
    try:
        directory = _state_directory(settings.root, getattr(settings, "ai_limit_state_dir", None))
        slot = _acquire_slot(directory, settings.ai_remote_max_concurrent)
        _reserve_daily_attempt(directory, settings.ai_remote_max_requests_per_day)
    except QuotaStateProblem as exc:
        if slot is not None:
            slot.close()
        raise ProviderRequestError("Remote AI", "local request limit", "provider_error", str(exc)) from None
    except (OSError, sqlite3.Error, ValueError):
        if slot is not None:
            slot.close()
        raise ProviderRequestError(
            "Remote AI", "local request limit", "provider_error", str(_selected_state_unavailable()),
        ) from None
    except BaseException:
        if slot is not None:
            slot.close()
        raise
    try:
        with opener(request, timeout=timeout) as response:
            yield response
    finally:
        slot.close()
