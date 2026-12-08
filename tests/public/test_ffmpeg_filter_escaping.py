"""Paths embedded in FFmpeg filter graphs must survive FFmpeg's two rounds of unescaping.

render.py burns subtitles with ``subtitles='<escaped path>'``. FFmpeg parses that string twice with
av_get_token (libavutil/avstring.c): the graph parser takes the filter arguments up to one of
"[],;", then the option parser takes the value up to ':'. This file ports av_get_token, so the round
trip is checked without starting FFmpeg.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from video_automation.render import _ffmpeg_filter_path

WHITESPACE = " \n\t\r"


def av_get_token(buf: str, term: str) -> tuple[str, str]:
    """A port of FFmpeg's av_get_token: returns (token, rest of buf)."""
    index = 0
    while index < len(buf) and buf[index] in WHITESPACE:
        index += 1
    out: list[str] = []
    end = 0
    while index < len(buf) and buf[index] not in term:
        char = buf[index]
        index += 1
        if char == "\\" and index < len(buf):
            out.append(buf[index])
            index += 1
            end = len(out)
        elif char == "'":
            while index < len(buf) and buf[index] != "'":
                out.append(buf[index])
                index += 1
            if index < len(buf):
                index += 1
                end = len(out)
        else:
            out.append(char)
    while len(out) > end and out[-1] in WHITESPACE:
        out.pop()
    return "".join(out), buf[index:]


def ffmpeg_filter_value(filter_text: str) -> tuple[str, str]:
    """The filter name and its first (implicit) option value, as FFmpeg's parsers would see them."""
    name, rest = av_get_token(filter_text, "=,;[")
    assert rest.startswith("="), filter_text
    arguments, rest = av_get_token(rest[1:], "[],;")
    assert rest == "", f"the filter graph continues after the arguments: {rest!r}"
    value, rest = av_get_token(arguments, ":")
    assert rest == "", f"the option parser split the path at ':': {rest!r}"
    return name, value


def test_the_port_matches_ffmpegs_documented_examples():
    # From the FFmpeg filter documentation's "Notes on filtergraph escaping".
    assert av_get_token(r"this is a 'string': may contain one, or more, special characters", ":")[0] == "this is a string"
    assert av_get_token(r"text=this is a \'string\'\: may contain", ",")[0] == r"text=this is a 'string': may contain"


NAMES = [
    "plain",
    "O'Brien",
    "it's [weird], ok; yes",
    "two '' quotes",
    "a,b;c[d]=e",
    "100% done",
    "trailing quote'",
    "spaces  inside",
    "unicode 字幕 ✓",
]
if os.name != "nt":
    NAMES.append("colon:in:name")


@pytest.mark.parametrize("folder", NAMES)
def test_subtitle_paths_round_trip_through_both_parsers(tmp_path, folder):
    path = tmp_path / folder / "subtitles.ass"

    name, value = ffmpeg_filter_value(f"subtitles='{_ffmpeg_filter_path(path)}'")

    assert name == "subtitles"
    assert value == str(path.resolve()).replace("\\", "/")
