"""Runs the node:test file for output of an earlier cut plan, so CI covers how pages show it."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_earlier_plan_files_under_node():
    """Marked files are never current; Downloads lists them apart, in both languages (web/js/utils.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_earlier_plan_files.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
