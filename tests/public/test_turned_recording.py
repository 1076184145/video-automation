"""A phone held upright stores its picture on its side and notes the rotation; FFmpeg turns the picture upright before any
filter. The vertical crop is planned for that upright picture, as the captions already were.

The plan used to take the stored size: an upright 1080x1920 phone video was planned as a 1920x1080 landscape one, and its
vertical video was a 608x1080 piece of the picture blown up. The anchors and the framing mode still apply as set, to the
picture as it is shown. A plan already in the job folder is used as it is.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from video_automation.crop import generate_vertical_crop_plan


def plan(settings, job_dir, width, height, *, side_data=None, tags=None, **options):
    stream = {"codec_type": "video", "width": width, "height": height}
    if side_data is not None:
        stream["side_data_list"] = side_data
    if tags is not None:
        stream["tags"] = tags
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "manifest.json").write_text(json.dumps({"streams": [stream]}), encoding="utf-8")  # no recording: no cropdetect
    return generate_vertical_crop_plan(replace(settings, **{"vertical_mode": "crop", **options}), job_dir, force=True)


@pytest.mark.parametrize("turned", [
    {"side_data": [{"side_data_type": "Display Matrix", "rotation": 90}]},
    {"side_data": [{"side_data_type": "Display Matrix", "rotation": -90}]},
    {"side_data": [{"rotation": 270}]},
    {"tags": {"rotate": "90"}},
], ids=["90", "-90", "270", "older rotate tag"])
def test_an_upright_phone_video_is_planned_as_it_is_shown(settings, tmp_path, turned):
    shown = plan(settings, tmp_path / "phone", 1920, 1080, **turned)
    assert shown["source"] == {"width": 1080, "height": 1920}
    assert shown["crop"] == {"x": 0, "y": 0, "width": 1080, "height": 1920}
    assert shown["ffmpeg_filter"] == "crop=1080:1920:0:0,scale=1080:1920"
    upright = plan(settings, tmp_path / "upright", 1080, 1920)
    assert {key: shown[key] for key in ("source", "crop", "ffmpeg_filter")} == {key: upright[key] for key in ("source", "crop", "ffmpeg_filter")}


@pytest.mark.parametrize("turned", [None, [{"rotation": 180}], [{"rotation": 0}]], ids=["none", "upside down", "zero"])
def test_a_landscape_picture_is_cropped_as_before(settings, tmp_path, turned):
    landscape = plan(settings, tmp_path / "landscape", 1920, 1080, side_data=turned)
    assert landscape["source"] == {"width": 1920, "height": 1080}
    assert landscape["crop"] == {"x": 656, "y": 0, "width": 608, "height": 1080}


def test_a_phone_video_held_sideways_is_a_landscape_picture(settings, tmp_path):
    sideways = plan(settings, tmp_path / "sideways", 1080, 1920, side_data=[{"rotation": 90}])
    assert sideways["source"] == {"width": 1920, "height": 1080}
    assert sideways["crop"]["width"] == 608


def test_the_anchor_and_the_framing_mode_apply_to_the_picture_as_shown(settings, tmp_path):
    turned = [{"rotation": 90}]
    left = plan(settings, tmp_path / "left", 1080, 1920, side_data=turned, crop_anchor_x=0.0)
    assert left["crop"] == {"x": 0, "y": 0, "width": 608, "height": 1080}
    right = plan(settings, tmp_path / "right", 1080, 1920, side_data=turned, crop_anchor_x=1.0)
    assert right["crop"]["x"] == 1920 - 608
    padded = plan(settings, tmp_path / "pad", 1920, 1080, side_data=turned, vertical_mode="pad")
    assert padded["source"] == {"width": 1080, "height": 1920}


def test_a_plan_in_the_job_folder_is_kept(settings, tmp_path):
    job_dir = tmp_path / "kept"
    plan(settings, job_dir, 1920, 1080, side_data=[{"rotation": 90}])
    edited = {"status": "ready", "ffmpeg_filter": "crop=500:900:10:20,scale=1080:1920", "target": {"width": 1080, "height": 1920}}
    (job_dir / "crop_plan.json").write_text(json.dumps(edited), encoding="utf-8")
    assert generate_vertical_crop_plan(settings, job_dir) == edited
