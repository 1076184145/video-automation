"""Runs the node:test file for the interface wording, so CI covers it, and checks what the profile label describes."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from video_automation.profiles import PROFILE_PRESETS

ROOT = Path(__file__).resolve().parents[2]


def test_interface_wording_under_node():
    """Labels, hints and messages in both languages."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_interface_wording.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_bilibili_profile_keeps_the_picture_shape_and_adds_captions():
    """The profile is labelled "source framing + captions"."""
    assert PROFILE_PRESETS["bilibili"]["vertical"] is False
    assert PROFILE_PRESETS["bilibili"]["burn_subtitles"] is True
