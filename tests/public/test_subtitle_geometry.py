"""Burned-in captions are laid out for the picture of the render they belong to.

Sizes, margins and line breaks of an ASS file are measured on its canvas (PlayResX, PlayResY), which is stretched over the
picture. A job keeps its vertical crop plan when it is rendered as recorded again, and its captions file from render to
render. Neither may decide the canvas of another render: not for the captions of the transcript, not for those of a
translation, with or without "force". What people set stays as it is: the crop plan, the translation, the style and where
the captions stand.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest

from video_automation import pipeline_executor, render, subtitle_translation
from video_automation.api import _execute_managed_job_command
from video_automation.crop import generate_vertical_crop_plan
from video_automation.render import render_final_video, render_platform_variants
from video_automation.subtitle_translation import translate_subtitles
from video_automation.subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles

from mp4_files import rendered
from pipeline_support import PROCESS_OPTIONS, read_json

WIDE, TALL = (640, 360), (1080, 1920)
LONG = "这是一条比较长的中文字幕用来检查画面边缘会不会超出"
WORDS = {LONG: "a long line that checks the edges of the picture", "OK": "yes"}


def captions(ass: Path) -> dict[str, Any]:
    """The canvas, the style and the cues of an ASS file."""
    text = ass.read_text(encoding="utf-8")
    canvas = tuple(int(re.search(rf"^PlayRes{axis}: (\d+)$", text, re.MULTILINE)[1]) for axis in "XY")
    style = next(line for line in text.splitlines() if line.startswith("Style:")).split(",")
    cues = [line.split(",", 9) for line in text.splitlines() if line.startswith("Dialogue:")]
    return {
        "canvas": canvas, "font": int(style[2]), "alignment": int(style[18]), "margin": int(style[21]),
        "times": [(cue[1], cue[2]) for cue in cues], "text": [cue[9] for cue in cues],
    }


def units(line: str) -> int:
    """How wide a line is, in half characters of CJK text."""
    return sum(2 if ord(char) > 0x2E80 else 1 for char in line)


def write(job_dir: Path, name: str, payload: Any) -> None:
    (job_dir / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def set_source(job_dir: Path, width: int, height: int, **stream: Any) -> None:
    write(job_dir, "manifest.json", {"duration_seconds": 12.0, "streams": [
        {"codec_type": "audio"}, {"codec_type": "video", "width": width, "height": height, **stream},
    ]})


@pytest.fixture
def job(make_job):
    """A landscape recording of 640x360 with a long line and a very short one."""
    job = make_job(status="needs_review")
    set_source(job.job_dir, *WIDE)
    write(job.job_dir, "transcript.json", {"language": "zh", "segments": [{"start": 0.4, "end": 2.4, "text": LONG}, {"start": 6.8, "end": 7.1, "text": "OK"}]})
    write(job.job_dir, "cuts.json", {"status": "needs_review", "duration_seconds": 12.0, "clips": [{"start": 0.0, "end": 3.0, "keep": True}, {"start": 6.0, "end": 9.0, "keep": True}]})
    return job


@pytest.fixture(autouse=True)
def burned(monkeypatch) -> list[dict[str, Any]]:
    """Every render: the size its filters make of the picture, and the captions file as FFmpeg found it."""
    runs: list[dict[str, Any]] = []

    def run(settings, command, **_: Any) -> CompletedProcess:
        text = " ".join(map(str, command))
        scaled = re.search(r"\bscale=(\d+):(\d+)", text)
        ass = re.search(r"subtitles='([^']+)'", text)
        if ass:
            path = Path(ass[1].replace("\\:", ":"))
            runs.append({"scaled": scaled and (int(scaled[1]), int(scaled[2])), "name": path.name, **captions(path)})
        Path(command[-1]).write_bytes(rendered(command))
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", run)
    monkeypatch.setattr(render, "run_ffmpeg_with_progress", lambda command, **_: run(None, command))
    monkeypatch.setattr(render, "_valid_media_output", lambda settings, path: True)
    monkeypatch.setattr(render, "_refresh_web_preview", lambda *args, **kwargs: None)
    return runs


def render_job(settings, job, *, vertical: bool, force: bool = True) -> None:
    if not force:
        (job.job_dir / "final.mp4").unlink(missing_ok=True)  # as saved edits do
    render_final_video(settings, job.job_dir, job.source_path, force=force, vertical=vertical, burn_subtitles=True)


def translate(settings, job, monkeypatch) -> None:
    def answer(settings, *, user, **_: Any) -> dict[str, Any]:
        return {"translations": [{"id": item["id"], "text": WORDS[item["text"]]} for item in json.loads(user)["segments"]]}

    monkeypatch.setattr(subtitle_translation, "call_structured_llm", answer)
    translate_subtitles(settings, job.job_dir, target_language="en")


# ----- the canvas is the picture -----

@pytest.mark.parametrize("segmented", [False, True], ids=["in-one-run", "in-segments"])
@pytest.mark.parametrize("force", [True, False], ids=["forced", "not-forced"])
def test_captions_follow_the_layout_of_every_render(settings, job, burned, force, segmented):
    settings = replace(settings, render_segment_parallel_enabled=segmented)
    for vertical, picture in ((True, TALL), (False, WIDE), (True, TALL), (False, WIDE), (False, WIDE)):
        render_job(settings, job, vertical=vertical, force=force)
        assert burned[-1]["canvas"] == picture
        if not segmented:
            assert burned[-1]["scaled"] == (TALL if vertical else None)
        assert read_json(job.job_dir / "crop_plan.json")["target"] == {"width": 1080, "height": 1920}, "the crop plan is kept"
    assert len({tuple(run["times"]) for run in burned if run["canvas"] == WIDE}) == 1
    assert {run["canvas"]: run["margin"] for run in burned} == {TALL: max(settings.ass_margin_v, 150), WIDE: settings.ass_margin_v}
    assert {run["alignment"] for run in burned} == {settings.ass_alignment}


@pytest.mark.parametrize("mode", ["crop", "pad", "blur"])
def test_every_kind_of_vertical_picture_has_its_canvas(settings, job, burned, mode):
    settings = replace(settings, vertical_mode=mode)
    render_job(settings, job, vertical=True)
    assert (burned[-1]["canvas"], burned[-1]["scaled"]) == (TALL, TALL)
    # A plan for another size, such as 720x1280, makes a picture of that size.
    plan = generate_vertical_crop_plan(settings, job.job_dir, force=True, target_width=720, target_height=1280)
    render_job(settings, job, vertical=True)
    assert (burned[-1]["canvas"], burned[-1]["scaled"]) == ((720, 1280), (720, 1280))
    # A plan whose filter cannot be used is not followed by the picture, so not by the captions either.
    write(job.job_dir, "crop_plan.json", {**plan, "ffmpeg_filter": "scale=10:10,drawtext=x"})
    render_job(settings, job, vertical=True)
    assert (burned[-1]["canvas"], burned[-1]["scaled"]) == (TALL, TALL)


@pytest.mark.parametrize(("stored", "stream", "shown"), [
    ((1920, 1080), {}, (1920, 1080)),
    ((720, 1280), {}, (720, 1280)),
    ((1920, 1080), {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}, (1080, 1920)),
    ((1920, 1080), {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90}]}, (1080, 1920)),
    ((1920, 1080), {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 180}]}, (1920, 1080)),
    ((1920, 1080), {"side_data_list": [{"side_data_type": "Content light level metadata"}], "tags": {"rotate": "270"}}, (1080, 1920)),
    ((1920, 1080), {"side_data_list": None, "tags": {"rotate": "sideways"}}, (1920, 1080)),
], ids=["landscape", "portrait", "upright", "upright-other-side", "upside-down", "older-note", "unreadable-note"])
def test_a_recording_is_measured_as_it_is_shown(settings, job, burned, stored, stream, shown):
    set_source(job.job_dir, *stored, **stream)
    render_job(settings, job, vertical=True)
    render_job(settings, job, vertical=False)
    assert [run["canvas"] for run in burned] == [TALL, shown]


def test_every_version_for_a_platform_has_its_own_canvas(settings, job, burned):
    settings = replace(settings, export_platforms=("douyin", "bilibili"))
    render_job(settings, job, vertical=True)
    render_platform_variants(settings, job.job_dir, job.source_path, primary_vertical=True, burn_subtitles=True)
    assert [(run["name"], run["canvas"]) for run in burned] == [("subtitles_clipped.ass", TALL), ("subtitles_clipped_bilibili.ass", WIDE)]


# ----- translations -----

def test_translated_captions_follow_the_layout_of_the_video(settings, job, burned, monkeypatch):
    translate(settings, job, monkeypatch)
    said = [job.job_dir / name for name in ("transcript_translated_en.json", "transcript.json")]
    before = [path.read_bytes() for path in said]
    for vertical, picture in ((True, TALL), (False, WIDE), (True, TALL), (False, WIDE)):
        render_job(settings, job, vertical=vertical)
        _execute_managed_job_command(settings, job, "render_translated_subtitles", {"target_language": "en"}, control_callback=lambda: None)
        original, translated = burned[-2:]
        assert (original["name"], translated["name"]) == ("subtitles_clipped.ass", "subtitles_translated_en_clipped.ass")
        assert original["canvas"] == translated["canvas"] == picture
        assert original["text"][0].replace("\\N", "") in LONG and "a long line" in translated["text"][0]
        assert (original["times"][-1], translated["times"][-1]) == (("0:00:03.80", original["times"][-1][1]),) * 2, "the short cue"
    assert [path.read_bytes() for path in said] == before


# ----- the captions file of an earlier render -----

def test_a_file_that_fits_is_used_again_with_what_people_changed_in_it(settings, job, burned):
    render_job(settings, job, vertical=False)
    ass = job.job_dir / "subtitles_clipped.ass"
    moved = ass.read_text(encoding="utf-8").replace(",,OK", r",,{\an8}OK")
    # Other programs write no canvas, or another one of the same shape.
    for text in (moved.replace("PlayRes", "; PlayRes"), moved.replace("PlayResX: 640", "PlayResX: 1920").replace("PlayResY: 360", "PlayResY: 1080"), moved):
        ass.write_text(text, encoding="utf-8")
        before = ass.read_bytes()
        generate_clipped_ass_subtitles(settings, job.job_dir, play_res=WIDE)
        assert ass.read_bytes() == before
    render_job(settings, job, vertical=False, force=False)
    assert burned[-1]["text"][-1] == r"{\an8}OK" and ass.read_bytes() == before
    generate_clipped_ass_subtitles(settings, job.job_dir, play_res=TALL)
    assert captions(ass)["canvas"] == TALL


# ----- captions that are written while nothing is rendered -----

@pytest.mark.parametrize("make", [generate_ass_subtitles, generate_clipped_ass_subtitles])
def test_without_a_render_the_last_video_tells_the_layout(settings, job, make):
    """Saving the transcript or the clips writes both files again, and so does translating."""
    def canvas() -> tuple[int, int]:
        return captions(make(settings, job.job_dir, force=True))["canvas"]

    assert canvas() == WIDE
    generate_vertical_crop_plan(settings, job.job_dir)
    assert canvas() == TALL, "a vertical video is planned"
    render_job(settings, job, vertical=False)
    assert canvas() == WIDE
    (job.job_dir / "final.mp4").unlink()  # by a saved edit
    assert canvas() == WIDE
    render_job(settings, job, vertical=True)
    assert canvas() == TALL


def test_the_caption_step_works_for_the_video_of_its_run(settings, job):
    generate_vertical_crop_plan(settings, job.job_dir)
    for vertical, picture in ((False, WIDE), (True, TALL)):
        job.status = "pending"
        pipeline_executor.process_job(settings, job, **{
            **PROCESS_OPTIONS, "force": True, "render_final_enabled": True, "vertical_enabled": vertical, "burn_subtitles_enabled": True,
        }, selected_stages=["style_subtitles"], expand_selected_dependencies=False)
        for name in ("subtitles.ass", "subtitles_clipped.ass"):
            assert captions(job.job_dir / name)["canvas"] == picture


def test_lines_are_broken_for_the_width_they_are_shown_on(settings, job, burned):
    render_job(settings, job, vertical=True)
    render_job(settings, job, vertical=False)
    tall, wide = burned
    for run in (tall, wide):
        longest = max(units(line) for text in run["text"] for line in text.split("\\N"))
        assert longest * run["font"] / 2 < run["canvas"][0], "a line is wider than the picture"
    assert "".join(wide["text"]).replace("\\N", "") == "".join(tall["text"]).replace("\\N", "") == LONG + "OK"
