"""Lexical and no-follow checks for paths selected by the local HTTP API.

The configured roots are OS-owner configuration, not HTTP data. Never resolve or
stat an untrusted absolute/UNC/drive-relative spelling or follow reparse points
beneath a trusted root merely to find out whether a request should be allowed.
"""
from __future__ import annotations

import os
import json
import re
import stat
from pathlib import Path, PureWindowsPath
from typing import Iterator


def linklike(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def nofollow_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if linklike(info):
        raise ValueError("links or reparse points are not allowed")
    return info


def regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(nofollow_stat(path).st_mode)
    except (OSError, ValueError):
        return False


def checked_descendant(root: Path, parts: tuple[str, ...], *, allow_missing: bool = False) -> Path:
    """Walk one relative component at a time without following a child link.

    Caller supplies a trusted, canonical root and prevalidated relative parts.
    Check intermediate directories before any descendant lookup. Missing paths
    remain lexical when requested, so ordinary not-found responses still work.
    """
    if not parts:
        raise ValueError("empty relative path")
    candidate = root
    for index, part in enumerate(parts):
        candidate = candidate / part
        try:
            info = nofollow_stat(candidate)
        except FileNotFoundError:
            if allow_missing:
                return root.joinpath(*parts)
            raise
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory in path")
    return candidate


def walk_regular_files(root: Path, *, exclude_root_dirs: frozenset[str] = frozenset()) -> Iterator[Path]:
    """Do not recurse through symlinks or junction/reparse directories on any OS."""
    try:
        if not stat.S_ISDIR(nofollow_stat(root).st_mode):
            return
    except (OSError, ValueError):
        return
    for folder, dirs, files in os.walk(root, followlinks=False):
        base = Path(folder)
        safe_dirs = []
        for name in dirs:
            if base == root and name.casefold() in exclude_root_dirs:
                continue
            try:
                if stat.S_ISDIR(nofollow_stat(base / name).st_mode):
                    safe_dirs.append(name)
            except (OSError, ValueError):
                continue
        dirs[:] = safe_dirs
        for name in files:
            path = base / name
            if regular_file(path):
                yield path


def lexical_local_path(path: Path) -> Path:
    """Return a lexical local path; reject UNC, device and drive-relative forms.

    Accept ordinary absolute local paths and existing relative filename/cwd
    workflows. This performs no filesystem lookup on caller-supplied paths.
    """
    raw = str(path)
    windows = PureWindowsPath(raw)
    if not raw or raw.startswith(("//", "\\\\")) or windows.drive.startswith("\\\\"):
        raise ValueError("network and device paths are not allowed")
    if os.name == "nt":
        if (windows.root and not windows.drive) or (windows.drive and not windows.root):
            raise ValueError("drive-relative and root-relative paths are not allowed")
        if windows.drive and not re.fullmatch(r"[A-Za-z]:", windows.drive):
            raise ValueError("invalid drive")
    elif windows.drive or "\\" in raw:
        raise ValueError("Windows and network path syntax is not allowed on this system")
    absolute = path.absolute()
    for part in absolute.parts[1:]:
        if (part in {".", ".."} or part.endswith((".", " "))
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
                or any(ch in ':<>"|?*' for ch in part) or PureWindowsPath(part).is_reserved()):
            raise ValueError("invalid local path component")
    return absolute


def require_local_drive(absolute: Path) -> None:
    """Check a selected local Windows drive only after lexical authorization."""
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(absolute.anchor)) in {0, 1, 4}:
            raise ValueError("network or unavailable drives are not allowed")


def local_absolute_path(path: Path) -> Path:
    absolute = lexical_local_path(path)
    require_local_drive(absolute)
    return absolute


def source_may_reference_recording(source: Path, target: Path) -> bool:
    """Compare persisted source names without probing unrelated drives or aliases.

    Current jobs have validated lexical absolute paths. Older malformed relative
    or drive-relative spellings with the same leaf may still name this recording;
    fail closed for that narrow ambiguity, not for every unrelated historic path.
    """
    try:
        candidate = lexical_local_path(source)
    except (OSError, ValueError):
        raw = str(source)
        native = Path(raw)
        windows = PureWindowsPath(raw)
        # A fully-qualified other drive/share is not a local target on this
        # drive. Unknown relative/root-relative locations can be ambiguous.
        if windows.drive and windows.root and windows.drive.casefold() != PureWindowsPath(str(target)).drive.casefold():
            return False
        leaf = windows.name if "\\" in raw or windows.drive else native.name
        if os.name == "nt":
            return leaf.rstrip(" .").casefold() == target.name.casefold()
        return leaf.rstrip(" .") == target.name
    if candidate == target:
        return True
    # Different drives and different leaf names are unrelated by construction;
    # do not touch old/offline storage for those. A same-leaf same-drive record
    # might instead be a legacy alias, so inspect only that narrow ambiguity
    # without following any links. If unavailable, leave the selected file safe.
    if candidate.anchor.casefold() != target.anchor.casefold():
        return False
    same_leaf = candidate.name.casefold() == target.name.casefold() if os.name == "nt" else candidate.name == target.name
    if not same_leaf:
        return False
    try:
        checked = checked_local_source(candidate, require_existing=True)
        source_info, target_info = nofollow_stat(checked), nofollow_stat(target)
        return bool(source_info.st_ino and target_info.st_ino and (source_info.st_dev, source_info.st_ino) == (target_info.st_dev, target_info.st_ino))
    except (OSError, ValueError):
        return True


def checked_local_source(path: Path, *, approved_root: Path | None = None, require_existing: bool = False) -> Path:
    candidate = lexical_local_path(path)
    if approved_root is not None:
        # Compare lexical paths before probing even the first caller-controlled
        # directory. The owner-selected approved root itself is trusted.
        root = lexical_local_path(approved_root)
        try:
            relative = candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("remote input must be inside the configured recordings directory") from exc
        if not relative.parts:
            raise ValueError("invalid recording path")
    else:
        root = Path(candidate.anchor)
        relative = candidate.relative_to(root)
    require_local_drive(candidate)
    # Even the approved root's child/ancestor junctions must not be followed.
    # No attacker-controlled component is probed before the lexical root check.
    anchor = Path(candidate.anchor)
    checked = checked_descendant(anchor, candidate.relative_to(anchor).parts, allow_missing=not require_existing)
    try:
        if not stat.S_ISREG(nofollow_stat(checked).st_mode):
            raise ValueError("source must be a regular file")
    except FileNotFoundError:
        if require_existing:
            raise ValueError("recording does not exist") from None
    return checked


def has_linklike_entries(root: Path, *, recursive: bool = False) -> bool:
    """Check first, before inspecting artifact files that might point elsewhere."""
    try:
        if not stat.S_ISDIR(nofollow_stat(root).st_mode):
            return True
        for child in root.iterdir():
            info = child.lstat()
            if linklike(info):
                return True
            if recursive and stat.S_ISDIR(info.st_mode) and has_linklike_entries(child, recursive=True):
                return True
    except (OSError, ValueError):
        return True
    return False


def public_webhook_plan(path: Path) -> bool:
    """Recognize only the fixed, credential-free plan; never expose a legacy URL."""
    try:
        if nofollow_stat(path).st_size > 64 * 1024:
            return False
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(plan, dict) or type(plan.get("webhook_configured")) is not bool:
        return False
    return plan == {
        "status": "ready" if plan["webhook_configured"] else "not_configured",
        "webhook_configured": plan["webhook_configured"],
        "redacted": True,
        "events": ["job.done", "job.failed", "job.needs_review"],
        "payload_fields": ["job_dir", "source_path", "status", "files"],
        "notes": ["Set WEBHOOK_URL in .env to enable outbound notification in a later execution step."],
    }


def checked_local_directory(path: Path, *, allow_missing: bool = False) -> Path:
    path = local_absolute_path(path)
    root = Path(path.anchor)
    if path != root:
        path = checked_descendant(root, path.relative_to(root).parts, allow_missing=allow_missing)
    try:
        info = nofollow_stat(path)
    except FileNotFoundError:
        if allow_missing:
            return path
        raise
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected a local directory")
    return path


def require_regular_artifacts(root: Path, names: tuple[str, ...]) -> None:
    """Refuse linklike or special fixed files before a related read/write."""
    for name in names:
        try:
            info = nofollow_stat(root / name)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("job artifact is not a regular file")


def configured_root_health(path: Path, env_key: str) -> dict[str, str | bool]:
    """Owner configuration status; never resolve or probe an unsafe root target."""
    try:
        checked_local_directory(path)
    except (OSError, ValueError):
        return {"ok": False, "code": "configured_root_unavailable", "setting": env_key,
                "message": f"{env_key} is not an available local directory. In .env, choose a real local folder (not a network drive, symlink, or junction), migrate files explicitly, then restart the app."}
    return {"ok": True, "code": "", "setting": env_key, "message": ""}
