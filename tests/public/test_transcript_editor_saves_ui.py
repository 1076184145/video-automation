"""Runs the node:test file for saving the transcript editor, so CI covers which transcript an edit belongs to."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_transcript_editor_saves_under_node():
    """An outdated edit is refused and kept in its window; lines show the words that were kept (web/js/transcript-editor.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_transcript_editor_saves.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
