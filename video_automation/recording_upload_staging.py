"""Cross-process ownership for completed/abandoned upload staging files."""
from __future__ import annotations

import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

STALE_UPLOAD_SECONDS = 48 * 60 * 60
MARKER_CONTENT = b"video-automation-recording-upload-v1\n"
_MARKER_NAME = re.compile(r"^\.recording-([a-f0-9]{32})\.upload\.lock$")


def _try_lock(handle: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _owned_paths(root: Path, token: str) -> list[Path]:
    stem = f".recording-{token}"
    # Only exactly this upload's main and mkstemp capture files, never a wildcard
    # chosen by the client. Old unmarked files are intentionally not guessed.
    pattern = re.compile(rf"^{re.escape(stem)}(?:\.capture-[a-z0-9_]{{8}})?\.uploading$")
    return [path for path in root.glob(f"{stem}*.uploading") if pattern.fullmatch(path.name)]


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


@contextmanager
def recording_staging(root: Path) -> Iterator[Path]:
    """Keep a marker locked until all input and decoder staging files are gone."""
    token = uuid.uuid4().hex
    marker = root / f".recording-{token}.upload.lock"
    path = root / f".recording-{token}.uploading"
    locked = False
    created = False
    owned_stage = False
    try:
        with marker.open("x+b") as handle:
            created = True
            handle.write(MARKER_CONTENT)
            handle.flush()
            try:
                locked = _try_lock(handle)
                if not locked:
                    raise OSError("could not lock upload staging")
                # Claim the file exclusively before handing it to the caller.
                # A name collision must not turn an unrelated existing file
                # into an owned orphan merely by creating a new marker.
                with path.open("xb"):
                    owned_stage = True
                yield path
            finally:
                if locked:
                    _unlock(handle)
    finally:
        # On error during cleanup, retain the marker so a later safe cleanup can
        # reclaim the associated staging files. Never remove a marker we did not create.
        if created and (not owned_stage or not _owned_paths(root, token)):
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                # A failed marker cleanup is not a failed recording publication.
                pass


def cleanup_stale_recording_uploads(root: Path, *, now: float | None = None) -> int:
    """Reclaim stale, explicitly marked uploads only if no process holds the lock."""
    cutoff = (time.time() if now is None else now) - STALE_UPLOAD_SECONDS
    removed = 0
    for marker in root.glob(".recording-*.upload.lock"):
        matched = _MARKER_NAME.fullmatch(marker.name)
        info = _regular_file(marker)
        if not matched or info is None or info.st_mtime >= cutoff or info.st_size != len(MARKER_CONTENT) or info.st_nlink != 1:
            continue
        token = matched.group(1)
        reclaim = False
        try:
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(marker, flags), "r+b") as handle:
                if not os.path.samestat(info, os.fstat(handle.fileno())) or handle.read(len(MARKER_CONTENT) + 1) != MARKER_CONTENT:
                    continue
                if not _try_lock(handle):
                    continue
                try:
                    # Recheck while holding the ownership lock. Never remove a
                    # fresh file, directory, symlink or hardlink to another file.
                    current = _regular_file(marker)
                    if current is None or not os.path.samestat(info, current) or current.st_mtime >= cutoff:
                        continue
                    paths = _owned_paths(root, token)
                    entries = [(path, _regular_file(path)) for path in paths]
                    if any(item is None or item.st_mtime >= cutoff or item.st_nlink != 1 for _, item in entries):
                        continue
                    for path, item in entries:
                        latest = _regular_file(path)
                        if latest is not None and item is not None and os.path.samestat(latest, item):
                            path.unlink()
                            removed += 1
                    reclaim = not _owned_paths(root, token)
                finally:
                    _unlock(handle)
            # Windows cannot remove an open marker; close before unlink and
            # verify it is still the same stale marker.
            latest_marker = _regular_file(marker)
            if reclaim and latest_marker is not None and os.path.samestat(info, latest_marker):
                marker.unlink(missing_ok=True)
        except OSError:
            # Another cleaner, unavailable filesystem locks, or a file in use:
            # leave the candidate alone and allow normal uploads to continue.
            continue
    return removed
