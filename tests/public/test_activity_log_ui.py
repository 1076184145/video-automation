"""Runs the node:test file for the activity dock's Log panel, so CI covers web/js/activity-bar.js."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_activity_log_lines_under_node():
    """Log line rendering (level split, tint, escaping) and the job.log tail state in web/js/activity-bar.js."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_activity_log_lines.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
