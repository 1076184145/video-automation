"""Runs the node:test file for the clip table's time fields, so CI covers their units in each page language."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_clip_time_language_under_node():
    """An English page writes "1m2.5s", a Chinese one "1分2.5秒"; both are read back (web/js/clip-time.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_clip_time_language.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
