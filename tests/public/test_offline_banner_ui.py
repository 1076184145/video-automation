"""Runs the node:test file for the offline banner, so CI covers web/js/offline-banner.js in both languages."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_offline_banner_under_node():
    """Shown offline, hidden online, worded in the UI language, in a row of its own (web/js/offline-banner.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_offline_banner.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
