"""Optimistic version tokens for cuts.json."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .job_save_lock import job_save_lock

_MISSING_DESCRIPTOR = b"cuts.json is absent"
MISSING_CUTS_VERSION = hashlib.sha256(_MISSING_DESCRIPTOR).hexdigest()
_VERSION_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class CutsSnapshot:
    """An immutable read of cuts.json plus the sha256 of the exact bytes read."""

    cuts: dict | None
    version: str


class CutsVersionConflict(RuntimeError):
    """Raised when the on-disk cuts version no longer matches the caller's token."""

    def __init__(self, expected_version: str, current_version: str) -> None:
        self.expected_version = expected_version
        self._current_version = current_version
        super().__init__(
            f"cuts.json version conflict: expected {expected_version}, found {current_version}"
        )

    @property
    def current_version(self) -> str:
        return self._current_version


def is_cuts_version(value: object) -> bool:
    """True only for a 64-character lowercase hexadecimal sha256 string."""
    return isinstance(value, str) and _VERSION_RE.fullmatch(value) is not None


def read_cuts_snapshot(job_dir: Path) -> CutsSnapshot:
    """Read cuts.json once; hash those same bytes. Absence is a distinct, stable version."""
    path = job_dir / "cuts.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return CutsSnapshot(cuts=None, version=MISSING_CUTS_VERSION)
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid cuts.json at {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"cuts.json at {path} must contain a JSON object")
    return CutsSnapshot(cuts=parsed, version=hashlib.sha256(raw).hexdigest())


def require_cuts_version(job_dir: Path, expected_version: str) -> CutsSnapshot:
    """Verify ``expected_version`` against disk. The caller must already hold the job lock."""
    if not is_cuts_version(expected_version):
        raise ValueError("expected_version must be a lowercase sha256 hex string")
    snapshot = read_cuts_snapshot(job_dir)
    if snapshot.version != expected_version:
        raise CutsVersionConflict(expected_version, snapshot.version)
    return snapshot


@contextmanager
def cut_write_if_current(job_dir: Path, expected_version: str) -> Iterator[CutsSnapshot]:
    """Hold the shared job lock while verifying, then yield for the caller's write.

    Do not use from code that already holds ``job_save_lock(job_dir)`` - the lock is
    nonreentrant and this context manager takes it itself.
    """
    with job_save_lock(job_dir):
        snapshot = require_cuts_version(job_dir, expected_version)
        yield snapshot


def stamp_cuts_revision(payload: dict) -> None:
    """Put a fresh uuid4 hex token in ``payload`` before each successful canonical cuts write under the lock."""
    payload["cuts_revision_id"] = uuid.uuid4().hex
