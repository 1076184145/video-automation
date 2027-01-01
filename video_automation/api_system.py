from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import threading
import time
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from .config import Settings
from .events import publish_event
from .health import clear_health_cache, health_payload
from .io_utils import read_json_file, write_json_atomic
from .jobs import list_jobs
from .path_security import checked_descendant, checked_local_directory, nofollow_stat, regular_file, source_may_reference_recording, walk_regular_files
from .library_api import outdated_video_error
from .media import MEDIA_EXTENSIONS
from .process_tree import (
    attach_process_tree,
    process_group_popen_kwargs,
    release_process_tree,
    terminate_process_tree,
)
from .publish import package_is_of_current_video
from .recording_upload_staging import cleanup_stale_recording_uploads


TOOLS_INSTALL_LOCK = threading.Lock()
TOOLS_INSTALL_STATE: dict[str, Any] = {"status": "idle", "message": "", "log_tail": []}


def health_response(settings: Settings) -> dict[str, Any]:
    payload = health_payload(settings)
    payload["tools_install"] = tools_install_snapshot()
    return payload


def publish_package_queue(settings: Settings) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for job in list_jobs(settings):
        package_path = job.job_dir / "publish_package.json"
        # A package of an earlier video stays in the folder, but is not offered.
        if not package_path.exists() or outdated_video_error(job.job_dir) is not None or not package_is_of_current_video(job.job_dir):
            continue
        package = read_json_file(package_path)
        if not isinstance(package, dict):
            continue
        extension_manifest = read_json_file(job.job_dir / "publish_extension_manifest.json") or {}
        items.append({
            "job": job.to_dict(),
            "status": package.get("status", "ready"),
            "generated_at": package.get("generated_at", ""),
            "source_video": package.get("source_video", {}),
            "covers": package.get("covers", []),
            "platforms": package.get("platforms", []),
            "publish_extension": package.get("publish_extension", {}),
            "extension_manifest": extension_manifest if isinstance(extension_manifest, dict) else {},
        })
    return {
        "status": "ready",
        "count": len(items),
        "items": items,
        "notes": [
            "This endpoint lists local publish handoff packages for trusted browser extensions.",
            "It does not contain platform credentials and does not upload automatically.",
        ],
    }


def tools_install_snapshot() -> dict[str, Any]:
    with TOOLS_INSTALL_LOCK:
        snapshot = dict(TOOLS_INSTALL_STATE)
        snapshot["log_tail"] = list(TOOLS_INSTALL_STATE.get("log_tail") or [])
        return snapshot


def schedule_tombstone_cleanup(
    path: Path,
    *,
    attempts: int = 60,
    delay_seconds: float = 1.0,
) -> None:
    def cleanup() -> None:
        for _ in range(max(1, attempts)):
            try:
                shutil.rmtree(path)
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(max(0.05, delay_seconds))

    threading.Thread(
        target=cleanup,
        name=f"job-cleanup-{path.name[-12:]}",
        daemon=True,
    ).start()


def resume_tombstone_cleanup(jobs_dir: Path) -> None:
    if not jobs_dir.exists():
        return
    for path in jobs_dir.glob(".*.deleting-*"):
        if path.is_dir():
            schedule_tombstone_cleanup(path)


def set_tools_install_state(**updates: Any) -> dict[str, Any]:
    with TOOLS_INSTALL_LOCK:
        if "log_append" in updates:
            line = str(updates.pop("log_append") or "").strip()
            if line:
                tail = list(TOOLS_INSTALL_STATE.get("log_tail") or [])
                tail.append(line)
                TOOLS_INSTALL_STATE["log_tail"] = tail[-80:]
                TOOLS_INSTALL_STATE["message"] = line
        for key, value in updates.items():
            if key == "log_tail":
                TOOLS_INSTALL_STATE[key] = list(value or [])[-80:]
            else:
                TOOLS_INSTALL_STATE[key] = value
        snapshot = dict(TOOLS_INSTALL_STATE)
        snapshot["log_tail"] = list(TOOLS_INSTALL_STATE.get("log_tail") or [])
    publish_event("tools_install", snapshot)
    return snapshot


def trusted_windows_powershell() -> str:
    """Resolve Windows PowerShell from the OS system directory, never PATH/cwd."""
    if os.name != "nt":
        raise OSError("automatic FFmpeg installation is available on Windows only")
    import ctypes

    directory = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if length <= 0 or length >= len(directory):
        raise OSError("could not locate the Windows system directory")
    executable = Path(directory.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not executable.is_absolute() or not executable.is_file():
        raise OSError("Windows PowerShell was not found in the system directory")
    return str(executable)


def run_tools_install(settings: Settings, command: list[str]) -> None:
    process: subprocess.Popen[str] | None = None
    try:
        process = subprocess.Popen(
            command,
            cwd=str(settings.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **process_group_popen_kwargs(),
        )
        attach_process_tree(process)
    except Exception as exc:
        if process is not None:
            terminate_process_tree(process)
        set_tools_install_state(
            status="failed",
            failed_at=datetime.now().isoformat(timespec="seconds"),
            message=str(exc),
        )
        return

    try:
        if process.stdout is not None:
            for line in process.stdout:
                set_tools_install_state(log_append=line)
        returncode = process.wait()
    except Exception as exc:
        terminate_process_tree(process)
        set_tools_install_state(
            status="failed",
            failed_at=datetime.now().isoformat(timespec="seconds"),
            message=f"Tool installation interrupted: {exc}",
        )
        return
    finally:
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        release_process_tree(process)
    if returncode == 0:
        clear_health_cache()
        set_tools_install_state(
            status="done",
            completed_at=datetime.now().isoformat(timespec="seconds"),
            returncode=returncode,
            message="Tool installation finished",
        )
        publish_event("health", health_response(Settings.load()))
        return
    set_tools_install_state(
        status="failed",
        failed_at=datetime.now().isoformat(timespec="seconds"),
        returncode=returncode,
        message=f"Tool installation failed with exit code {returncode}",
    )


def recording_files(settings: Settings) -> list[dict[str, Any]]:
    try:
        root = checked_local_directory(settings.input_recordings_dir)
    except (OSError, ValueError):
        return []
    files: list[dict[str, Any]] = []
    for path in walk_regular_files(root):
        if ".deleted_recordings" in path.relative_to(root).parts:
            continue
        if path.suffix.lower() not in MEDIA_EXTENSIONS:
            continue
        try:
            info = nofollow_stat(path)
            relative = str(path.relative_to(root))
        except (OSError, ValueError):
            continue
        files.append({
            "name": path.name,
            "relative_path": relative,
            "path": str(path),
            "size_bytes": info.st_size,
            "modified_at": int(info.st_mtime),
        })
    return sorted(files, key=lambda item: item["modified_at"], reverse=True)[:200]


def delete_recording(settings: Settings, relative_path: str) -> dict[str, Any]:
    """Move an unreferenced recording into a private, recoverable holding area."""
    # Legacy Windows clients return native separators; permit those as separators
    # only on Windows. Reject every other rooted/drive/UNC/device spelling before
    # touching the recording directory or any supplied component.
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("invalid recording path")
    windows = PureWindowsPath(relative_path)
    if windows.drive or windows.root or (os.name != "nt" and "\\" in relative_path):
        raise ValueError("invalid recording path")
    parts = tuple(relative_path.replace("\\", "/").split("/"))
    if any(not part or part in {".", "..", ".deleted_recordings"} or part.endswith((".", " "))
           or PureWindowsPath(part).is_reserved() or any(ch in ':<>"|?*' or ord(ch) < 32 or ord(ch) == 127 for ch in part) for part in parts):
        raise ValueError("invalid recording path")
    root = checked_local_directory(settings.input_recordings_dir)
    relative = Path(*parts)
    target = checked_descendant(root, parts)
    if not regular_file(target):
        raise FileNotFoundError("recording not found")
    if target.suffix.lower() not in MEDIA_EXTENSIONS:
        raise ValueError("not a supported recording")
    # No filesystem probes of historic source records (offline/network drives,
    # dangling paths). Only this selected recording and the trusted job root
    # are inspected. Refuse an existing possible reference conservatively.
    try:
        checked_local_directory(settings.jobs_dir, allow_missing=True)
    except (OSError, ValueError) as error:
        raise RuntimeError("JOBS_DIR is unavailable or unsafe; choose a real local folder in .env, migrate files explicitly and restart before deleting recordings") from error
    for job in list_jobs(settings):
        if source_may_reference_recording(job.source_path, target):
            raise RuntimeError("recording is referenced by a job or has an ambiguous historic reference; remove or correct that job first")
    trash = root / ".deleted_recordings"
    try:
        entry = nofollow_stat(trash)
    except FileNotFoundError:
        trash.mkdir()
        entry = nofollow_stat(trash)
    if not stat.S_ISDIR(entry.st_mode):
        raise ValueError("invalid recording recovery directory")
    recovery_dir = Path(tempfile.mkdtemp(prefix="recording-", dir=trash))
    # No media extension: recursive watchers must not treat deleted files as input.
    recovery_file = recovery_dir / "payload.deleted"
    write_json_atomic(recovery_dir / "restore.json", {"original_path": str(target), "relative_path": str(relative)})
    target.rename(recovery_file)
    return {"status": "deleted", "recovery_path": str(recovery_file), "original_path": str(target)}


# Requests can upload large media, but they cannot reserve unbounded disk or decoder slots at once.
RECORDING_UPLOAD_SLOTS = 2
RECORDING_UPLOAD_MIN_CAPTURE_BUDGET = 16 * 1024 * 1024
RECORDING_UPLOAD_CAPTURE_HEADROOM = 256 * 1024 * 1024
_UPLOAD_SLOTS = threading.BoundedSemaphore(RECORDING_UPLOAD_SLOTS)
_UPLOAD_DISK_LOCK = threading.Lock()
_UPLOAD_RESERVED_BYTES: dict[int, int] = {}


class RecordingUploadError(ValueError):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


@contextmanager
def reserve_recording_upload(settings: Settings, root: Path, length: int, screen_capture: bool) -> Iterator[int]:
    """Reserve upload and (for capture) both possible normalization files on the receiving volume.

    Outstanding reservations are deliberately conservative, including bytes already written
    by other uploads. Other applications/processing may independently consume disk; a write
    failure is handled by the caller and cannot overwrite an existing recording.
    """
    if not _UPLOAD_SLOTS.acquire(blocking=False):
        raise RecordingUploadError("too many simultaneous recording uploads; retry later", 429)
    device = None
    reserved = 0
    try:
        root.mkdir(parents=True, exist_ok=True)
        cleanup_stale_recording_uploads(root)
        device = root.stat().st_dev
        floor = max(0, int(settings.min_free_disk_bytes))
        with _UPLOAD_DISK_LOCK:
            available = shutil.disk_usage(root).free - floor - _UPLOAD_RESERVED_BYTES.get(device, 0)
            if length > available:
                raise RecordingUploadError("insufficient disk space for recording upload", 507)
            capture_limit = 0
            if screen_capture:
                # Screen recordings can expand when re-encoded; reserve enough for two capped
                # outputs without requiring twice the full configured 20 GiB for tiny captures.
                capture_limit = min(
                    max(RECORDING_UPLOAD_CAPTURE_HEADROOM, length * 4),
                    (available - length) // 2,
                )
                if settings.recording_upload_max_bytes:
                    capture_limit = min(capture_limit, settings.recording_upload_max_bytes)
                if capture_limit < min(RECORDING_UPLOAD_MIN_CAPTURE_BUDGET, length):
                    raise RecordingUploadError("insufficient disk space to normalize screen capture", 507)
            reserved = length + capture_limit * 2
            _UPLOAD_RESERVED_BYTES[device] = _UPLOAD_RESERVED_BYTES.get(device, 0) + reserved
        yield capture_limit
    finally:
        if device is not None and reserved:
            with _UPLOAD_DISK_LOCK:
                remaining = _UPLOAD_RESERVED_BYTES[device] - reserved
                if remaining:
                    _UPLOAD_RESERVED_BYTES[device] = remaining
                else:
                    del _UPLOAD_RESERVED_BYTES[device]
        _UPLOAD_SLOTS.release()


def _recording_upload_candidates(settings: Settings, filename: str) -> Iterator[Path]:
    # parse_qs already decoded the URL exactly once; preserve literal percent escapes.
    raw_name = Path(filename).name.strip()
    if not raw_name:
        raise ValueError("invalid filename")
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", raw_name).strip(" .")
    if not safe_name:
        raise ValueError("invalid filename")
    suffix = Path(safe_name).suffix.lower()
    if suffix not in MEDIA_EXTENSIONS:
        raise ValueError(f"unsupported media type: {suffix or 'none'}")
    # Reject Windows device filenames even with a media extension. Do not resolve
    # an untrusted filename through existing links; only the configured root is resolved.
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                    safe_name.split(".", 1)[0].rstrip(" ").upper()):
        raise ValueError("invalid filename")
    try:
        root = checked_local_directory(settings.input_recordings_dir, allow_missing=True)
    except (OSError, ValueError) as exc:
        raise ValueError("INPUT_RECORDINGS_DIR is unavailable or unsafe. In .env choose a real local folder (not a link or network drive), migrate files explicitly, and restart.") from exc
    extension = Path(safe_name).suffix
    stem = Path(safe_name).stem
    # Keep the filename component within both a conservative 180 UTF-8 byte
    # budget and filesystems reporting a smaller NAME_MAX. Reserve room for
    # the largest collision suffix (-999) so all candidates stay valid.
    name_limit = 180
    if hasattr(os, "pathconf"):
        try:
            actual = os.pathconf(root, "PC_NAME_MAX")
            if actual > 0:
                name_limit = min(name_limit, actual)
        except OSError:
            pass
    budget = name_limit - len(extension.encode("utf-8")) - 4
    if budget < 1:
        raise ValueError("recording filename is too long for this filesystem")
    stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip(" .")
    if not stem:
        raise ValueError("recording filename is too long for this filesystem")
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                    stem.split(".", 1)[0].rstrip(" ").upper()):
        raise ValueError("invalid filename")
    yield root / f"{stem}{extension}"
    for index in range(1, 1000):
        yield root / f"{stem}-{index}{extension}"


def recording_upload_path(settings: Settings, filename: str) -> Path:
    """Suggest an unused path. Publication must still perform an atomic no-replace operation."""
    for candidate in _recording_upload_candidates(settings, filename):
        if not os.path.lexists(candidate):
            return candidate
    raise ValueError("too many duplicate filenames")


def publish_recording_upload(settings: Settings, filename: str, staging_path: Path) -> Path:
    """Publish a completed staging file without ever replacing an existing recording."""
    for candidate in _recording_upload_candidates(settings, filename):
        try:
            if os.name == "nt":
                # Windows os.rename fails with FileExistsError instead of overwriting.
                staging_path.rename(candidate)
            else:
                # POSIX rename replaces, so atomically link the completed file instead.
                # A filesystem without hard links fails closed; no unsafe copy fallback.
                os.link(staging_path, candidate)
            return candidate
        except FileExistsError:
            continue
    raise RecordingUploadError("too many duplicate filenames", 409)
