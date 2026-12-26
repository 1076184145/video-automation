"""The advice after a failed job is in the language of the page.

The server writes its advice in Chinese, and the page had English texts for two of its eight kinds only: the advice for
any error it does not recognise, a missing FFmpeg, a full disk or an empty transcript read in Chinese in the English
interface. The page now has each advice in both languages; the new Chinese texts are the server's own.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from video_automation import error_advisor

WEB = Path(__file__).resolve().parents[2] / "web" / "js"


def texts(language: str) -> dict[str, str]:
    source = (WEB / f"i18n-{language}.js").read_text(encoding="utf-8")
    return {key: json.loads(f'"{value}"') for key, value in re.findall(r'^\s*"(error_advice\.[^"]+)":\s*"((?:[^"\\]|\\.)*)",?\s*$', source, re.M)}


ADVICE = [factory() for _, factory in error_advisor._RULES] + [error_advisor._generic_advice()]


def test_every_kind_of_advice_is_here():
    assert {advice["code"] for advice in ADVICE} == {
        "gpu_memory", "nvenc_unavailable", "missing_ffmpeg", "empty_transcript", "audio_damaged", "silent_retry", "no_speech_retry", "disk_space", "video_in_use", "render_invalid", "generic"}


@pytest.mark.parametrize("advice", ADVICE, ids=lambda advice: advice["code"])
def test_the_page_has_each_advice_in_both_languages(advice):
    code, english, chinese = advice["code"], texts("en"), texts("zh")
    keys = [f"error_advice.{code}.{part}" for part in ("title", "summary", "steps")]
    for action in advice["actions"]:
        if "render_video_encoder" in (action.get("job_overrides") or {}):
            continue  # the CPU retry, which the page labels itself (stage.cpu_retry)
        keys.append(next((key for key in (f"error_advice.{code}.action.{action['type']}", f"error_advice.{code}.action") if key in english), action["type"]))
    for key in keys:
        assert key in english and key in chinese, key
        assert not re.search(r"[\u4e00-\u9fff]", english[key]) and re.search(r"[\u4e00-\u9fff]", chinese[key]), key
    assert len(chinese[f"error_advice.{code}.steps"].split("\n")) == len(advice["next_steps"])
