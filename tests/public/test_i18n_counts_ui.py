"""Runs the node:test file for "{count} ..." messages, so CI covers the English singular wording."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_i18n_counts_under_node():
    """English says "1 setup issue" and "1 required tool missing"; Chinese keeps one wording (tCount in web/js/i18n.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_i18n_counts.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
