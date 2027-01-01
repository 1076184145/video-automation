"""Independent, version-bound review notes for the three existing video previews.

Callers hold job_save_lock for a complete read/mutation/export transaction.
No job state, cuts, transcription, render or queue state is modified.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .media import run_command
from .io_utils import replace_file
from .path_security import checked_local_directory, nofollow_stat

VIDEO_NAMES = frozenset({"final.mp4", "review.mp4", "web_preview.mp4"})
CATEGORIES = frozenset({"subtitle", "visual", "voiceover", "music", "pacing", "other"})
STATUSES = frozenset({"pending", "fixed", "keep"})
MAX_MARKERS = 300
MAX_COMMENT = 2000
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
MAX_FRAME_FILES = 1000
MAX_SAFE_INT = 2**53 - 1
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_VERSION = re.compile(r"[0-9a-f]{64}\Z")
_SAMPLE = 64 * 1024


class ReviewError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def _conflict(code: str, message: str) -> ReviewError:
    return ReviewError(code, message, 409)


def _video_name(name: Any) -> str:
    if not isinstance(name, str) or name not in VIDEO_NAMES:
        raise ReviewError("invalid_review_video", "Choose an existing supported video preview.")
    return name


def _plain_file(path: Path) -> os.stat_result:
    info = nofollow_stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected an ordinary unaliased file")
    return info


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _fingerprint(path: Path) -> tuple[os.stat_result, str]:
    """Bounded fingerprint: file identity + size/nanosecond times + head/middle/tail bytes.

    File replacement, ordinary writes and changed sampled contents invalidate notes.
    Not a full-file cryptographic integrity scan of multi-GB videos.
    """
    before = _plain_file(path)
    if not 0 < before.st_size <= MAX_SAFE_INT:
        raise ReviewError("review_video_unavailable", "The video is empty or incomplete.", 409)
    digest = hashlib.sha256(repr((path.name, _stamp(before))).encode("utf-8"))
    with path.open("rb") as source:
        if _stamp(os.fstat(source.fileno()))[:4] != _stamp(before)[:4]:
            raise _conflict("review_video_changed", "The video changed while it was read.")
        # Windows fstat and lstat expose different ctime semantics; compare matching views.
        opened_stamp = _stamp(os.fstat(source.fileno()))
        size = before.st_size
        for offset in sorted({0, max(0, size // 2 - _SAMPLE // 2), max(0, size - _SAMPLE)}):
            source.seek(offset)
            digest.update(source.read(_SAMPLE))
        if _stamp(os.fstat(source.fileno())) != opened_stamp:
            raise _conflict("review_video_changed", "The video changed while it was read.")
    if _stamp(_plain_file(path)) != _stamp(before):
        raise _conflict("review_video_changed", "The video changed while it was read.")
    return before, digest.hexdigest()


def _duration_probe(settings: Any, video: Path) -> tuple[int, int]:
    """Measure the selected local MP4's actual picture, not source/cut duration."""
    try:
        result = run_command([
            str(settings.ffprobe_path), "-v", "error", "-protocol_whitelist", "file",
            "-f", "mov", "-enable_drefs", "0", "-select_streams", "v:0", "-show_entries",
            "stream=duration,avg_frame_rate:format=duration", "-of", "json", str(video),
        ], timeout=15, stop_process_tree=True)
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        if result.returncode or not streams:
            raise ValueError("no video stream")
        video_stream = streams[0]
        duration = video_stream.get("duration")
        if duration in (None, "N/A"):
            duration = data.get("format", {}).get("duration")
        seconds = float(duration)
        if not math.isfinite(seconds) or not 0 < seconds <= MAX_SAFE_INT / 1000:
            raise ValueError("invalid duration")
        milliseconds = max(1, round(seconds * 1000))
        try:
            numerator, denominator = (float(x) for x in video_stream.get("avg_frame_rate", "").split("/"))
            frame_ms = max(1, min(milliseconds, math.ceil(1000 * denominator / numerator)))
        except (ValueError, TypeError, ZeroDivisionError, OverflowError):
            frame_ms = min(milliseconds, 40)
        return milliseconds, frame_ms
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, subprocess.SubprocessError):
        raise ReviewError("review_video_unavailable", "Unable to measure the selected video; check FFprobe and the video.", 409) from None


def _video_details(settings: Any, job_dir: Path, name: Any) -> tuple[Path, dict, str, int]:
    name = _video_name(name)  # Lexical validation before any path lookup.
    try:
        root = checked_local_directory(job_dir)
        video = root / name
        info, version = _fingerprint(video)
        duration, frame_ms = _duration_probe(settings, video)
        if _fingerprint(video)[1] != version:
            raise _conflict("review_video_changed", "The video changed while it was read.")
    except FileNotFoundError:
        raise ReviewError("review_video_missing", "The selected video does not exist.", 404) from None
    except ReviewError:
        raise
    except (OSError, ValueError):
        raise _conflict("review_video_unavailable", "The selected video is not an available ordinary local file.") from None
    return video, {"name": name, "size_bytes": info.st_size, "modified_at_ns": str(info.st_mtime_ns),
                   "duration_ms": duration}, version, frame_ms


def review_video_identity(settings: Any, job_dir: Path, video_name: Any) -> tuple[Path, dict, str]:
    video, identity, version, _ = _video_details(settings, job_dir, video_name)
    return video, identity, version


def require_review_video_version(job_dir: Path, video_name: Any, identity: dict, version: str) -> Path:
    """Revalidate a previously probed identity without another FFprobe process."""
    name = _video_name(video_name)
    try:
        video = checked_local_directory(job_dir) / name
        info, current = _fingerprint(video)
        if (current != version or identity.get("name") != name
                or identity.get("size_bytes") != info.st_size
                or identity.get("modified_at_ns") != str(info.st_mtime_ns)):
            raise ValueError("changed video")
        return video
    except (OSError, ValueError, TypeError, AttributeError):
        raise _conflict("review_video_changed", "The video changed. Reload the review.") from None


def _empty(identity: dict, version: str) -> dict:
    return {"schema_version": 1, "revision": 0, "video": identity, "video_version": version,
            "time_basis": "output", "markers": []}


def _review_path(job_dir: Path, video_name: str) -> Path:
    return job_dir / f"{Path(video_name).stem}.review.json"


def _safe_int(value: Any, lower: int, upper: int) -> bool:
    return type(value) is int and lower <= value <= upper


def _marker_fields(raw: dict, duration: int) -> dict:
    start, end = raw.get("start_ms"), raw.get("end_ms")
    if not _safe_int(start, 0, duration) or (end is not None and not _safe_int(end, start, duration)):
        raise ReviewError("invalid_review_time", "Marker times must be integer milliseconds within the selected video.")
    # A zero-length range is a point. Older clients could save equality.
    if end == start:
        end = None
    category, status = raw.get("category", "other"), raw.get("status", "pending")
    if not isinstance(category, str) or category not in CATEGORIES or not isinstance(status, str) or status not in STATUSES:
        raise ReviewError("invalid_review_marker", "Choose a supported category and status.")
    comment = raw.get("comment")
    if not isinstance(comment, str) or not comment.strip() or len(comment) > MAX_COMMENT or "\x00" in comment:
        raise ReviewError("invalid_review_comment", "Enter a nonempty note of at most 2000 characters.")
    try:
        comment.encode("utf-8")
    except UnicodeError:
        raise ReviewError("invalid_review_comment", "The note contains invalid text.") from None
    return {"start_ms": start, "end_ms": end, "category": category, "comment": comment, "status": status}


def _valid_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _valid_version(value: Any) -> bool:
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def _valid_frame_path(name: str, marker_id: str, value: Any) -> bool:
    prefix = f"{Path(name).stem}.review.frames/{marker_id}-"
    return isinstance(value, str) and value.startswith(prefix) and value.endswith(".jpg") and _valid_uuid(value[len(prefix):-4])


def _validate_saved(raw: Any, video_name: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "revision", "video", "video_version", "time_basis", "markers"}:
        raise ValueError("invalid review document")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1 or raw["time_basis"] != "output":
        raise ValueError("unknown review document version")
    if not _safe_int(raw["revision"], 0, MAX_SAFE_INT) or not _valid_version(raw["video_version"]):
        raise ValueError("invalid review version")
    video = raw["video"]
    if not isinstance(video, dict) or set(video) != {"name","size_bytes","modified_at_ns","duration_ms"} or video["name"] != video_name:
        raise ValueError("invalid video identity")
    if not _safe_int(video["size_bytes"], 1, MAX_SAFE_INT) or not _safe_int(video["duration_ms"], 1, MAX_SAFE_INT):
        raise ValueError("invalid video metadata")
    if not isinstance(video["modified_at_ns"], str) or not re.fullmatch(r"-?[0-9]{1,25}", video["modified_at_ns"]):
        raise ValueError("invalid timestamp")
    markers = raw["markers"]
    if not isinstance(markers, list) or len(markers) > MAX_MARKERS:
        raise ValueError("invalid markers")
    ids = set()
    for marker in markers:
        if not isinstance(marker, dict) or set(marker) != {"id","start_ms","end_ms","category","comment","status","screenshot"}:
            raise ValueError("invalid marker")
        marker_id = marker["id"]
        if not _valid_uuid(marker_id) or marker_id in ids:
            raise ValueError("invalid marker ID")
        ids.add(marker_id)
        marker.update(_marker_fields(marker, video["duration_ms"]))
        shot = marker["screenshot"]
        if not isinstance(shot, dict) or not _safe_int(shot.get("capture_ms"), 0, video["duration_ms"]):
            raise ValueError("invalid screenshot")
        if shot.get("status") == "ready":
            if set(shot) != {"path","capture_ms","status"} or not _valid_frame_path(video_name, marker_id, shot.get("path")):
                raise ValueError("invalid screenshot path")
        elif shot.get("status") == "failed":
            if set(shot) != {"path","capture_ms","status","error"} or shot["path"] is not None or shot["error"] not in ("capture_failed", "frame_limit"):
                raise ValueError("invalid failed screenshot")
        else:
            raise ValueError("invalid screenshot status")
    return raw


def _load(path: Path, video_name: str) -> dict | None:
    try:
        info = _plain_file(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise _conflict("review_document_invalid", "The saved review is damaged or unavailable. Nothing was overwritten.") from None
    try:
        if info.st_size > MAX_JSON_BYTES:
            raise ValueError("review document too large")
        with path.open("rb") as handle:
            opened = _stamp(os.fstat(handle.fileno()))
            if opened[:4] != _stamp(info)[:4]:
                raise ValueError("review document changed during opening")
            raw = handle.read(MAX_JSON_BYTES + 1)
            if _stamp(os.fstat(handle.fileno())) != opened:
                raise ValueError("review document changed during reading")
        if _stamp(_plain_file(path)) != _stamp(info):
            raise ValueError("review document changed during reading")
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("review document too large")
        return _validate_saved(json.loads(raw.decode("utf-8")), video_name)
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise _conflict("review_document_invalid", "The saved review is damaged or unavailable. Nothing was overwritten.") from None


def _snapshot(job_dir: Path, identity: dict, version: str) -> dict:
    existing = _load(_review_path(job_dir, identity["name"]), identity["name"])
    snapshot = existing if existing is not None else _empty(identity, version)
    changed = snapshot["video_version"] != version or snapshot["video"] != identity
    result = {**snapshot, "video_changed": changed}
    if changed:
        result.update(current_video=identity, current_video_version=version)
    return result


def read_review_snapshot(settings: Any, job_dir: Path, video_name: Any) -> dict:
    _, identity, version = review_video_identity(settings, job_dir, video_name)
    return _snapshot(job_dir, identity, version)


def require_snapshot_current(snapshot: dict, expected_revision: Any, video_version: Any) -> None:
    if not _safe_int(expected_revision, 0, MAX_SAFE_INT) or not _valid_version(video_version):
        raise ReviewError("review_version_required", "Load the review's revision and video version first.")
    if snapshot["video_changed"]:
        raise _conflict("review_video_changed", "The video changed. Archive the old review explicitly before reviewing the new video.")
    if video_version != snapshot["video_version"] or expected_revision != snapshot["revision"]:
        raise _conflict("review_revision_conflict", "The review changed since you opened it. Reload before saving.")


def _persisted(snapshot: dict) -> dict:
    return {k: v for k, v in snapshot.items() if k not in {"video_changed", "current_video", "current_video_version"}}


def _write_json(path: Path, data: dict, *, new: bool = False) -> None:
    """Exclusive random staging, flush/fsync and atomic replacement; no predictable temp path."""
    parent = checked_local_directory(path.parent)
    try:
        _plain_file(path)
        if new:
            raise FileExistsError(path.name)
    except FileNotFoundError:
        pass
    encoded = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_JSON_BYTES:
        raise ReviewError("review_limit", "The review is too large.")
    fd, temp_name = tempfile.mkstemp(prefix=".review-", suffix=".tmp", dir=parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if new:
            # The archive caller creates a fresh exclusive private directory. No
            # other legitimate writer can publish here; never overwrite a file.
            try:
                nofollow_stat(path)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(path.name)
            temp_path.rename(path)
        else:
            replace_file(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _local_subdir(root: Path, name: str) -> Path:
    directory = checked_local_directory(root / name, allow_missing=True)
    directory.mkdir(exist_ok=True)
    return checked_local_directory(directory)


def _archive_snapshot(root: Path, video: Path, snapshot: dict) -> Path:
    history = _local_subdir(root, f"{video.stem}.review.history")
    if sum(1 for _ in history.iterdir()) >= MAX_FRAME_FILES:
        raise _conflict("review_limit", "The archive has reached its limit. Old data was retained.")
    # Exclusive mkdir works even on FAT/exFAT and restricted Windows. A unique
    # namespace avoids POSIX rename's overwrite semantics: a second writer cannot
    # acquire this directory. Archive content itself is published atomically.
    slot = history / f"{snapshot['revision']}-{uuid.uuid4()}"
    slot.mkdir(mode=0o700, exist_ok=False)
    archive = slot / "review.json"
    try:
        _write_json(archive, _persisted(snapshot), new=True)
    except BaseException:
        try:
            slot.rmdir()  # only our own empty, uncommitted directory
        except OSError:
            pass
        raise
    return archive


def _frame_path(root: Path, video_name: str, marker_id: str, shot: dict) -> Path | None:
    value = shot.get("path")
    if not _valid_frame_path(video_name, marker_id, value):
        return None
    folder, filename = value.split("/")
    try:
        directory = checked_local_directory(root / folder)
        path = directory / filename
        _plain_file(path)
        return path
    except (OSError, ValueError):
        return None


def _capture(settings: Any, video: Path, marker: dict, duration: int, frame_ms: int) -> dict:
    start = marker["start_ms"]
    capture_ms = min(start, max(0, duration - frame_ms))
    failure = {"path": None, "capture_ms": capture_ms, "status": "failed", "error": "capture_failed"}
    temp_path = None
    try:
        directory = _local_subdir(video.parent, f"{video.stem}.review.frames")
        # Archived frames are immutable too. A bounded number of outputs protects disk use.
        if sum(1 for _ in directory.iterdir()) >= MAX_FRAME_FILES:
            return {**failure, "error": "frame_limit"}
        filename = f"{marker['id']}-{uuid.uuid4()}.jpg"
        target = directory / filename
        fd, temporary = tempfile.mkstemp(prefix=".review-frame-", suffix=".jpg", dir=directory)
        os.close(fd)
        temp_path = Path(temporary)
        result = run_command([
            str(settings.ffmpeg_path), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-ss", f"{capture_ms / 1000:.3f}", "-i", str(video),
            "-map", "0:v:0", "-frames:v", "1", "-vf",
            "scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease", "-threads", "1",
            "-q:v", "3", "-fs", str(MAX_SCREENSHOT_BYTES), "-f", "image2", "-update", "1", str(temp_path),
        ], timeout=25, stop_process_tree=True)
        info = _plain_file(temp_path)
        if result.returncode or not 4 <= info.st_size <= MAX_SCREENSHOT_BYTES:
            return failure
        with temp_path.open("r+b") as frame:
            if frame.read(2) != b"\xff\xd8":
                return failure
            frame.seek(-2, os.SEEK_END)
            if frame.read(2) != b"\xff\xd9":
                return failure
            os.fsync(frame.fileno())
        # Refuse collision even though both IDs are backend-generated.
        try:
            nofollow_stat(target)
            return failure
        except FileNotFoundError:
            pass
        temp_path.rename(target)
        return {"path": f"{directory.name}/{filename}", "capture_ms": capture_ms, "status": "ready"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return failure
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _remove_frame(root: Path, name: str, marker: dict) -> None:
    path = _frame_path(root, name, marker["id"], marker["screenshot"])
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass  # Never jeopardize committed notes merely to remove a retired frame.


def mutate_review(settings: Any, job_dir: Path, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ReviewError("invalid_review_request", "Invalid review request.")
    name = _video_name(payload.get("video"))
    video, identity, version, frame_ms = _video_details(settings, job_dir, name)
    snapshot = _snapshot(job_dir, identity, version)
    expected, client_version = payload.get("expected_revision"), payload.get("video_version")
    action = payload.get("action")
    path = _review_path(job_dir, name)
    if action == "archive":
        if not snapshot["video_changed"] or not _safe_int(expected, 0, MAX_SAFE_INT) or expected != snapshot["revision"] or client_version != snapshot["video_version"] or payload.get("current_video_version") != version:
            raise _conflict("review_revision_conflict", "The versions changed. Reload before archiving the old review.")
        require_review_video_version(job_dir, name, identity, version)
        archive_path = _archive_snapshot(job_dir, video, snapshot)
        require_review_video_version(job_dir, name, identity, version)
        updated = _empty(identity, version)
        _write_json(path, updated)
        return {**updated, "video_changed": False, "archive_path": archive_path.relative_to(job_dir).as_posix()}

    require_snapshot_current(snapshot, expected, client_version)
    if not isinstance(action, str) or action not in ("create", "update", "delete"):
        raise ReviewError("invalid_review_action", "Unsupported review action.")
    raw = payload.get("marker")
    if not isinstance(raw, dict):
        raise ReviewError("invalid_review_marker", "Provide a marker.")
    markers = list(snapshot["markers"])
    previous = None
    marker = None
    capture = False
    if action == "create":
        if len(markers) >= MAX_MARKERS:
            raise ReviewError("review_limit", "A video can have up to 300 active review markers.")
        if "id" in raw:
            raise ReviewError("invalid_review_marker", "Marker IDs are assigned by the server.")
        marker = {"id": str(uuid.uuid4()), **_marker_fields(raw, identity["duration_ms"])}
        capture = True
    else:
        marker_id = raw.get("id")
        if not _valid_uuid(marker_id):
            raise ReviewError("invalid_review_marker", "Invalid marker ID.")
        index = next((i for i, m in enumerate(markers) if m["id"] == marker_id), None)
        if index is None:
            raise ReviewError("review_marker_missing", "The marker no longer exists.", 404)
        previous = markers[index]
        if action == "delete":
            del markers[index]
        else:
            marker = {"id": marker_id, **_marker_fields({**previous, **raw}, identity["duration_ms"]),
                      "screenshot": previous["screenshot"]}
            retry = raw.get("retry_screenshot", False)
            if type(retry) is not bool:
                raise ReviewError("invalid_review_marker", "Invalid screenshot retry option.")
            capture = marker["start_ms"] != previous["start_ms"] or retry
            markers[index] = marker
    if snapshot["revision"] >= MAX_SAFE_INT:
        raise _conflict("review_limit", "The review revision is exhausted.")
    if marker is not None:
        if capture:
            require_review_video_version(job_dir, name, identity, version)
            marker["screenshot"] = _capture(settings, video, marker, identity["duration_ms"], frame_ms)
        if action == "create":
            markers.append(marker)
    updated = {**_persisted(snapshot), "revision": snapshot["revision"] + 1,
               "markers": sorted(markers, key=lambda item: item["start_ms"])}
    try:
        require_review_video_version(job_dir, name, identity, version)
        _write_json(path, updated)
    except BaseException:
        if capture and marker is not None:
            _remove_frame(job_dir, name, marker)
        raise
    # Previously committed frames are immutable: historical exports and archives
    # can still refer to them even after update/delete. Only remove failed new captures.
    return {**updated, "video_changed": False}
