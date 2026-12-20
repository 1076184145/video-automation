"""Runs the node:test file for the approval question and its messages, so CI covers them."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_approval_under_node():
    """Short clips are asked about once; other findings are reported in both languages (web/js/approval.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_approval.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
