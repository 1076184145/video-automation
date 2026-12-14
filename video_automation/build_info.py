"""Build identity shared by source runs and both PyInstaller specs.

Channels: "source" for a run from a checkout, "standard" for desktop_app_slim.spec (the
VideoAutomationStandard release) and "full" for desktop_app.spec. A packaged build whose
build_info.json is missing reports "unknown" rather than guessing.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

PACKAGED_CHANNELS = ("standard", "full")
_VALUE = re.compile(r"[\w.+-]{1,64}")


def build_info() -> dict[str, str]:
    frozen = getattr(sys, "frozen", False)
    info = dict(version=__version__, channel="unknown" if frozen else "source", git_commit="unknown")
    if frozen:
        try:
            path = Path(sys._MEIPASS) / "build_info.json"
            bundled = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(bundled, dict):
                info.update({k: v for k in info if isinstance(v := bundled.get(k), str) and _VALUE.fullmatch(v)})
        except (OSError, ValueError, AttributeError):
            pass
    else:
        root = Path(__file__).resolve().parents[1]
        if (root / ".git").exists():
            try:
                info["git_commit"] = subprocess.check_output(
                    ["git", "rev-parse", "--short=8", "HEAD"], cwd=root, timeout=3,
                    stderr=subprocess.DEVNULL, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).strip() or "unknown"
            except (OSError, subprocess.SubprocessError):
                pass
    return info


def write_build_info(root: Path, channel: str) -> Path:
    if channel not in PACKAGED_CHANNELS:
        raise ValueError(f"unknown build channel: {channel!r}")
    path = root / "build" / channel / "build_info.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    info = build_info()
    info.update(channel=channel, build_time=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    path.write_text(json.dumps(info), encoding="utf-8")
    return path
