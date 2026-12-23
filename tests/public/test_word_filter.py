"""The built-in word filter hides swearing and leaves ordinary Chinese alone.

The filter replaces listed words wherever they occur. The built-in list had 退 in it, which .env.example never had, so a
packaged app without that file turned 我要退款 into 我要[哔]款. Both lists have 操, which is also in 操作. The results
are read back from the files a creator gets: the transcript, the captions and the exported SRT.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from video_automation import config, transcribe
from video_automation.config import DEFAULT_PROFANITY_WORDS, Settings
from video_automation.profanity import censor_text
from video_automation.project_exports import generate_project_exports
from video_automation.subtitles import generate_ass_subtitles, write_highlight_ass

from mp4_files import mp4
from test_clipped_captions import read_ass
from test_exported_srt_text import read_srt

ROOT = Path(__file__).resolve().parents[2]
BUILT_IN = tuple(DEFAULT_PROFANITY_WORDS.split(","))

ORDINARY = [
    "我要退款", "先退出游戏", "他退休了", "操作系统", "这波操作太帅了", "我操作失误了", "操场上做体操", "操控手感很好",
    "别操心", "妈妈的手机",
]
HIDDEN = [
    ("操", "[哔]"),
    ("操你大爷", "[哔]你大爷"),
    ("这事情操蛋", "这事情[哔]蛋"),
    ("我操", "[哔]"),
    ("我操这操作", "[哔]这操作"),
    ("我操操作系统坏了", "[哔]操作系统坏了"),
    ("卧槽他妈的", "[哔][哔]"),
    ("真他妈的牛逼", "真[哔][哔]"),
    ("妈的又退出了", "[哔]又退出了"),
]


@pytest.fixture(params=["packaged", "template"])
def installed(request, settings, tmp_path, monkeypatch) -> Settings:
    """The settings of an app without any env file, as the Windows package has it, and of a source checkout."""
    if request.param == "packaged":
        assert not (config.PROJECT_ROOT / ".env").exists() and not (config.PROJECT_ROOT / ".env.example").exists()
        return settings
    project = tmp_path / "checkout"
    project.mkdir()
    shutil.copy(ROOT / ".env.example", project)
    monkeypatch.setattr(config, "PROJECT_ROOT", project)
    with patch.dict(os.environ, {}, clear=True):
        return Settings.load()


def transcribed(settings: Settings, folder: Path, texts: list[str], monkeypatch) -> dict[str, Any]:
    """Run the transcription stage on a stand-in for the Whisper program that hears the given lines, 2 s each."""
    segments = [{"start": 2.0 * i, "end": 2.0 * i + 2, "text": text} for i, text in enumerate(texts)]

    def whisper(command, **_kwargs):
        work = Path(command[command.index("--output_dir") + 1])
        (work / "audio.json").write_text(json.dumps({"text": "\n".join(texts), "segments": segments}), encoding="utf-8")
        for name in ("audio.txt", "audio.srt"):
            (work / name).write_text("\n".join(texts), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    folder.mkdir(parents=True)
    audio = folder / "audio.wav"
    audio.write_bytes(b"")
    monkeypatch.setattr(transcribe.subprocess, "run", whisper)
    monkeypatch.setattr(transcribe, "_transcribe_timeout", lambda *_: 60.0)
    transcribe.transcribe_audio(replace(settings, whisper_backend="cli"), audio, folder)
    return json.loads((folder / "transcript.json").read_text(encoding="utf-8"))


def words_of(settings: Settings, folder: Path, texts: list[str], monkeypatch) -> list[list[str]]:
    """The lines as the transcript, its text file, the captions and the exported SRT have them."""
    transcript = transcribed(settings, folder, texts, monkeypatch)
    length = 2.0 * len(texts)
    (folder / "manifest.json").write_text(json.dumps({"duration_seconds": length}), encoding="utf-8")
    (folder / "cuts.json").write_text(json.dumps({
        "duration_seconds": length, "invalid_segments": [], "clips": [{"start": 0.0, "end": length, "keep": True}],
    }), encoding="utf-8")
    (folder / "final.mp4").write_bytes(mp4())
    quiet = replace(settings, subtitle_music_vocal_filter_enabled=False)  # these lines are short on purpose
    captions = [text for _, _, text in read_ass(generate_ass_subtitles(quiet, folder, force=True))]
    generate_project_exports(quiet, folder)
    exported = [text for _, _, text in read_srt(next(folder.glob("project_exports/**/*.srt")), length)]
    return [
        [segment["text"] for segment in transcript["segments"]],
        (folder / "transcript.txt").read_text(encoding="utf-8").split("\n"),
        captions,
        exported,
    ]


def test_ordinary_text_reaches_the_transcript_the_captions_and_the_srt(installed, tmp_path, monkeypatch):
    assert words_of(installed, tmp_path / "job", ORDINARY, monkeypatch) == [ORDINARY] * 4


def test_swearing_is_still_hidden_everywhere(installed, tmp_path, monkeypatch):
    spoken, shown = [text for text, _ in HIDDEN], [text for _, text in HIDDEN]
    assert words_of(installed, tmp_path / "job", spoken, monkeypatch) == [shown] * 4


def test_both_installations_use_one_list(installed):
    assert installed.profanity_words == BUILT_IN
    assert "\u9000" not in BUILT_IN and "\u64cd" in BUILT_IN


@pytest.mark.parametrize(("words", "text", "expected"), [
    (("退",), "我要退款", "我要*款"),
    (("操",), "这个操作", "这个*作"),
    ((*BUILT_IN, "退款"), "我要退款", "我要*"),
    ((*BUILT_IN, "操作"), "这个操作", "这个*"),
    (("款", "退款"), "退款和存款", "*和存*"),
    ((), "操作", "操作"),
], ids=["a-single-character", "one-of-the-built-in-words", "one-more-word", "an-ordinary-word", "the-longest-first", "no-words"])
def test_a_list_of_the_users_own_is_followed_to_the_letter(settings, words, text, expected, monkeypatch):
    assert censor_text(text, words, replacement="*") == expected
    if words:
        with patch.dict(os.environ, {"PROFANITY_WORDS": ",".join(words), "SUBTITLE_CENSOR_REPLACEMENT": "*"}, clear=True):
            loaded = Settings.load()
        assert loaded.profanity_words == words and loaded.subtitle_censor_replacement == "*"


def test_the_list_a_transcription_process_gets_is_still_the_built_in_one(settings):
    with patch.dict(os.environ, transcribe._transcription_child_env(settings), clear=True):
        words = Settings.load().profanity_words
    assert censor_text("我操这操作", words) == "[哔]这操作"


def test_an_ordinary_word_that_was_timed_in_two_parts_stays_whole(settings, tmp_path):
    """Recognisers often time Chinese character by character. The karaoke captions of highlights go word by word."""
    timed = [{"start": i * 0.2, "end": i * 0.2 + 0.2, "text": text} for i, text in enumerate("我的操作操")]
    sentence = {"start": 0.0, "end": 1.0, "text": "我的操作操", "words": timed}
    write_highlight_ass(settings, [sentence], [{"start": 0.0, "end": 1.0, "output_start": 0.0}], tmp_path / "h.ass")
    line = next(line for line in (tmp_path / "h.ass").read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue:"))
    assert [part.split("}")[1] for part in line.split(r"{\kf")[1:]] == ["我", "的", "操", "作", "[哔]"]
