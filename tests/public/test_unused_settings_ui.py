"""Runs the node:test file for settings that are not used, so CI covers them."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_unused_settings_under_node():
    """What the settings page says about settings the external whisper command does not use."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_unused_settings.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
