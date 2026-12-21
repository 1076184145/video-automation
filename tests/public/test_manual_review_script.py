"""The script a job writes for rendering its review video by hand (render_review.ps1) keeps the earlier review video
when FFmpeg fails or is stopped: FFmpeg writes a file of its own, which replaces review.mp4 only after FFmpeg succeeded.

The script is read here, not run (these tests start no programs); a run with Windows PowerShell, with FFmpeg stopped
half-way and to the end, is in the evidence of this change.
"""

from __future__ import annotations

from pathlib import Path

from video_automation import render
from video_automation.video_check import is_unfinished


def _script(tmp_path: Path) -> tuple[Path, list[str], list[str]]:
    output = tmp_path / "it's a job" / "review.mp4"
    command = ["ffmpeg", "-hide_banner", "-y", "-i", str(tmp_path / "talk.mp4"), "-c:v", "libx264", "-crf", "23", str(output)]
    return output, command, render._render_powershell(command).splitlines()


def _ffmpeg_line(lines: list[str]) -> int:
    return next(index for index, line in enumerate(lines) if line.startswith("& 'ffmpeg'"))


def test_ffmpeg_writes_a_file_of_its_own_that_the_app_does_not_list(tmp_path):
    output, command, lines = _script(tmp_path)
    ffmpeg = lines[_ffmpeg_line(lines)]

    assert ffmpeg.endswith(" $partial")
    assert str(output) not in ffmpeg.replace("''", "'")
    partial = Path(next(line for line in lines if line.startswith("$partial = "))[len("$partial = '"):-1].replace("''", "'"))
    assert partial.parent == output.parent and partial != output
    assert is_unfinished(partial.name)  # not listed as a video of the job, and removed by cleanup if left behind
    # The rest of the command is the one the app runs.
    assert ffmpeg == "& " + " ".join(render._ps_quote(part) for part in command[:-1]) + " $partial"


def test_the_review_video_is_replaced_only_after_ffmpeg_succeeded(tmp_path):
    output, _command, lines = _script(tmp_path)
    ffmpeg = _ffmpeg_line(lines)
    check = next(index for index, line in enumerate(lines) if "$LASTEXITCODE -ne 0" in line)
    replace = next(index for index, line in enumerate(lines) if "Replace($partial, $output" in line)

    assert ffmpeg < check < replace
    assert "exit $LASTEXITCODE" in lines[check] and "$output" not in lines[check]
    assert f"$output = {render._ps_quote(str(output))}" in lines
    # The earlier video is never removed: it is replaced in one step, or the new one is moved where there was none.
    assert not any("Remove-Item" in line and "$output" in line for line in lines)
    assert "Move($partial, $output)" in lines[replace]
