"""Runs the node:test file for the activity dock restored open on its Log tab, so CI covers the reload path."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_activity_log_restore_under_node():
    """A Log tab restored on reload settles on the running job, the open page's or the newest one, whatever order the
    queue, the job list and the event stream's hello answer in, and never overrides the user's choice
    (web/js/activity-bar.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_activity_log_restore.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
