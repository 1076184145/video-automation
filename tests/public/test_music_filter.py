"""A short spoken line keeps its caption; what looks sung is still left out.

Without word times Whisper gives most lines a length in whole seconds, and two of them to a line that was said in one.
Three characters in two seconds then looked as thin as a held note, so "太好了" had no caption in the video. In the
recordings this was found in, every line the filter had left out was speech of two or three characters and exactly
2.0 s. The lines here are made up. All results are read back from the written ASS file.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles

BEFORE = {"start": 1.0, "end": 3.0, "text": "今天我们来看一下新的地图"}


def shown(settings, folder, *segments, clipped=False):
    """The texts in the ASS file for these lines, after a line that is always shown."""
    folder.mkdir()
    (folder / "transcript.json").write_text(json.dumps({"segments": [BEFORE, *segments]}), encoding="utf-8")
    cuts = {"clips": [{"start": 0.0, "end": 60.0, "keep": True}], "invalid_segments": []}
    (folder / "cuts.json").write_text(json.dumps(cuts), encoding="utf-8")
    write = generate_clipped_ass_subtitles if clipped else generate_ass_subtitles
    rows = [row.split(",", 9)[9] for row in write(settings, folder, force=True).read_text("utf-8").splitlines() if row.startswith("Dialogue:")]
    assert rows[0] == BEFORE["text"]
    return rows[1:]


def line(text, seconds, start=101.6, **more):
    return {"start": start, "end": round(start + seconds, 3), "text": text, **more}


def timed(text, seconds, probability=0.9, start=101.6):
    """The same line with a time for each character."""
    step = seconds / len(text)
    words = [{"start": round(start + step * n, 3), "end": round(start + step * (n + 1), 3), "word": char, "probability": probability}
             for n, char in enumerate(text)]
    return line(text, seconds, start, words=words)


@pytest.mark.parametrize("clipped", [False, True], ids=["whole recording", "edited"])
@pytest.mark.parametrize("text", ["太好了", "然后", "3比0", "はい"])
def test_a_short_spoken_line_that_was_given_two_seconds_is_shown(settings, tmp_path, text, clipped):
    start = 21.6 if clipped else 101.6
    assert shown(settings, tmp_path / "job", line(text, 2.0, start), clipped=clipped) == [text]


@pytest.mark.parametrize("text, seconds", [
    ("啊", 2.0), ("啊啊", 2.0), ("啦啦啦", 2.0), ("呜呜", 1.5),  # a sound that is held or repeated
    ("Ooh", 2.0), ("Mmm", 1.8),  # three letters are one syllable
    ("太好了", 3.0), ("风吹沙", 2.4), ("爱我还是他", 3.0), ("然后", 4.0),  # too long to be a matter of whole seconds
])
def test_a_thin_line_is_still_left_out(settings, tmp_path, text, seconds):
    assert shown(settings, tmp_path / "job", line(text, seconds)) == []
    everything = replace(settings, subtitle_music_vocal_filter_enabled=False)
    assert shown(everything, tmp_path / "off", line(text, seconds)) == [text]


def test_with_word_times_the_length_is_the_real_one(settings, tmp_path):
    assert shown(settings, tmp_path / "held", timed("太好了", 2.0)) == []
    assert shown(settings, tmp_path / "spoken", timed("太好了", 0.8)) == ["太好了"]


def test_the_users_own_settings_decide(settings, tmp_path):
    named = replace(settings, subtitle_music_vocal_patterns=("风吹沙",))
    assert shown(named, tmp_path / "pattern", line("风吹沙", 2.0)) == []
    strict = replace(settings, subtitle_music_vocal_min_chars_per_second=4.0)
    assert shown(strict, tmp_path / "strict", line("太好了", 2.0)) == []
    unsure = replace(settings, subtitle_music_vocal_min_avg_probability=0.5)
    assert shown(unsure, tmp_path / "unsure", timed("今天真的太好了", 2.0, probability=0.3)) == []
