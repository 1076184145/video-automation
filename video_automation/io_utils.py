from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


def read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2))


def write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    replace_file(tmp_path, path)


def replace_file(tmp_path: Path, path: Path) -> None:
    """Put a complete file in place. On Windows another program can hold the old one for a moment."""
    last_error: OSError | None = None
    for attempt in range(12):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
    try:
        tmp_path.unlink(missing_ok=True)
    finally:
        if last_error is not None:
            raise last_error


def move_file(source: Path, target: Path) -> None:
    """Like ``replace_file``, but for a file that may be the only copy: if it cannot be moved, it stays where it is."""
    for attempt in range(12):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(0.05 * (attempt + 1))


def valid_json_file(path: Path) -> bool:
    return read_json_file(path) is not None


def _decode(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback
