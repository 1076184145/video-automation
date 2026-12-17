"""Runs the node:test file for Home's short dates, so CI covers uiLocale() and missing/invalid created_at handling."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_job_dates_under_node():
    """Dates follow the UI language; bad timestamps are left out (i18n.js, utils.js, job-card.js, dashboard.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_job_dates.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
