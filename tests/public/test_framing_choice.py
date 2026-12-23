"""How a vertical video is framed when nobody says so, and when somebody does.

.env.example and the settings page name VERTICAL_MODE=blur, the whole picture over a blurred background. The fallback in
the code was crop, and the Windows package has no env file, so only a source checkout got what is documented.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from video_automation import config
from video_automation.config import Settings
from video_automation.crop import generate_vertical_crop_plan

from test_turned_recording import plan

ROOT = Path(__file__).resolve().parents[2]
METHODS = {"blur": "fit_full_frame_blur_background", "pad": "fit_full_frame_pad", "crop": "anchored_safe_crop"}


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Load the settings of an app folder with these env files and this environment."""

    def run(*, template: bool = False, env_file: str | None = None, **environment: str) -> Settings:
        project = tmp_path / "app"
        shutil.rmtree(project, ignore_errors=True)
        project.mkdir()
        if template:
            shutil.copy(ROOT / ".env.example", project)
        if env_file is not None:
            (project / ".env").write_text(env_file, encoding="utf-8")
        monkeypatch.setattr(config, "PROJECT_ROOT", project)
        with patch.dict(os.environ, environment, clear=True):
            return Settings.load()

    return run


def framing(settings: Settings, folder: Path, width: int = 1920, height: int = 1080, **options) -> str:
    chosen = {"vertical_mode": settings.vertical_mode, **options}
    return {method: mode for mode, method in METHODS.items()}[plan(settings, folder, width, height, **chosen)["method"]]


def test_a_packaged_app_and_a_source_checkout_frame_a_new_video_alike(start, tmp_path):
    assert framing(start(), tmp_path / "packaged") == "blur"
    assert framing(start(template=True), tmp_path / "source") == "blur"
    assert framing(start(env_file="WHISPER_BACKEND=cli\n"), tmp_path / "other settings only") == "blur"


@pytest.mark.parametrize(("value", "expected"), [
    ("crop", "crop"), ("pad", "pad"), ("blur", "blur"), ("letterbox", "pad"), ("fit-blur", "blur"), ("CROP", "crop"), ("fill", "crop"),
])
def test_a_mode_that_was_set_is_used(start, tmp_path, value, expected):
    line = f"VERTICAL_MODE={value}\n"
    assert framing(start(env_file=line), tmp_path / "file") == expected
    assert framing(start(template=True, env_file=line), tmp_path / "file over the template") == expected
    assert framing(start(env_file="VERTICAL_MODE=pad\n", VERTICAL_MODE=value), tmp_path / "environment over the file") == expected


def test_a_video_that_was_already_framed_keeps_its_plan(start, tmp_path):
    earlier = plan(start(), tmp_path / "job", 768, 576, vertical_mode="crop")
    assert earlier["method"] == METHODS["crop"]
    assert generate_vertical_crop_plan(start(), tmp_path / "job") == earlier
