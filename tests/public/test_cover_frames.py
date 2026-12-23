"""The picture a cover is made from shows only what is still in the edited video.

A cover starts from a frame of the recording: of its best scenes, or the thumbnail made when the job began. Those used to be
taken without looking at the clips, so a scene that was cut out could go to the image service and onto the cover. The request
is a stub, and so is FFmpeg: it answers with the frame that a recording with 25 frames a second has at that time.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from PIL import Image

from video_automation import covers
from video_automation.provider_errors import ProviderRequestError

LENGTH = 20.0
CUT = [(0.0, 8.0), (14.0, 20.0)]
BEST_CUT_OUT = [(9.0, 13.0, 95), (2.0, 6.0, 60)]


def at(picture) -> float:
    """The time in the recording a picture is from."""
    red, green, _ = Image.open(picture).convert("RGB").getpixel((0, 0))
    return (red * 256 + green) / 25


class Recording:
    def __init__(self, folder: Path, settings) -> None:
        self.folder, self.settings = folder, settings
        self.source = folder.parent / "talk.mp4"
        self.source.write_bytes(b"recording")
        self.asked: list[float] = []
        self.sent: list[bytes | None] = []

    def write(self, name: str, value) -> None:
        (self.folder / name).write_text(json.dumps(value), encoding="utf-8")

    def plan(self, clips, highlights=()) -> None:
        self.write("cuts.json", {"duration_seconds": LENGTH, "clips": [
            {"start": clip[0], "end": clip[1], "keep": (*clip, True)[2], "content_score": 90 - index} for index, clip in enumerate(clips)
        ]})
        self.write("highlights.json", {"highlights": [{"start": a, "end": b, "score": score, "reason": "r"} for a, b, score in highlights]})

    def ffmpeg(self, command, timeout):
        """Seeks like FFmpeg: the first frame at or after the time, unless a filter ends the video before it."""
        begin = float(command[command.index("-ss") + 1])
        self.asked.append(begin)
        number = -(-round(begin * 1000) // 40)
        end = re.search(r"trim=end=([\d.]+)", command[command.index("-vf") + 1])
        if number * 40 < (LENGTH if end is None else begin + float(end[1])) * 1000 - 1e-6:
            Image.new("RGB", (64, 36), (number // 256, number % 256, 0)).save(command[-1], "PNG")
        return CompletedProcess(command, 0, "", "")

    def thumbnail(self, seconds: float) -> None:
        Image.new("RGB", (32, 18), (int(seconds * 25) // 256, int(seconds * 25) % 256, 0)).save(self.folder / "thumbnail.jpg", "PNG")
        self.write("thumbnail.json", {"status": "ready", "timestamp": seconds})

    def urlopen(self, request, timeout):
        body = json.loads(request.data)
        references = body.get("input_references")
        self.sent.append(base64.b64decode(references[0]["image_url"]["url"].split(",", 1)[1]) if references else None)
        picture = BytesIO()
        Image.new("RGB", (32, 32), "green").save(picture, "PNG")
        return BytesIO(json.dumps({"data": [{"b64_json": base64.b64encode(picture.getvalue()).decode()}]}).encode())

    def cover(self, **options) -> float | None:
        """Makes a cover; returns the time of the picture that was sent for it."""
        self.asked.clear()
        self.sent.clear()
        covers.generate_cover_candidates(self.settings, self.folder, title="t", aspects=["9:16"], **options)
        [sent] = self.sent
        return at(BytesIO(sent)) if sent else None


@pytest.fixture
def recording(settings, tmp_path, monkeypatch) -> Recording:
    folder = tmp_path / "job"
    folder.mkdir()
    made = Recording(folder, replace(
        settings, cover_provider="openrouter", cover_model="stub", cover_api_key="stub", cover_base_url="https://openrouter.ai/api/v1",
        cover_fallback_local=False,
    ))
    made.write("manifest.json", {"source_path": str(made.source), "source_name": "talk.mp4", "duration_seconds": LENGTH})
    made.write("transcript.json", {"segments": []})
    made.thumbnail(2.4)
    monkeypatch.setattr(covers, "run_command", made.ffmpeg)
    monkeypatch.setattr(covers.urllib.request, "urlopen", made.urlopen)
    # The scene from 8 to 14 seconds looks best, so only the clips can keep it off a cover.
    monkeypatch.setattr(covers, "_cover_reference_frame_score", lambda path: {"score": 200 if 8 <= at(path) < 14 else 100 - at(path)})
    return made


@pytest.mark.parametrize("clips, highlights, asked, chosen", [
    (CUT, BEST_CUT_OUT, [4.0], 4.0),
    ([*CUT, (8.0, 14.0, False)], BEST_CUT_OUT, [4.0], 4.0),
    (CUT, [(9.0, 13.0, 95)], [1.2, 2.8, 4.0, 5.2, 6.8, 14.9, 16.1, 17.0, 17.9, 19.1], 1.2),
    (CUT, [(6.0, 12.0, 95)], [7.0], 7.0),
    (CUT, [(7.0, 15.0, 95)], [14.0], 14.0),
    ([(0.0, 3.0), (3.5, 5.0), (5.6, 8.0)], [(1.0, 7.0, 95)], [1.735, 2.715, 3.95, 4.685, 6.265], 1.76),
    ([(0.0, 7.99)], [(7.8, 12.0, 95)], [7.895], 7.92),
    ([(0.0, 8.0)], [(7.95, 12.0, 95)], [1.2, 2.8, 4.0, 5.2, 6.8], 1.2),
], ids=[
    "best scene cut out", "best scene switched off", "every scene cut out", "over the end of a clip", "over two clips", "pauses cut inside",
    "next to the end of a clip", "only a moment is left",
])
def test_a_scene_gives_a_picture_only_of_what_is_left_of_it(recording, clips, highlights, asked, chosen):
    recording.plan(clips, highlights)
    assert (recording.cover(), recording.asked) == (chosen, asked)
    assert all(any(clip[0] <= time < clip[1] for clip in clips if clip[2:] != (False,)) for time in [*asked, chosen])


@pytest.mark.parametrize("clips", [[(0.0, LENGTH)], [(0.0, 10.0), (10.0, LENGTH)], None], ids=["nothing cut", "divided", "no plan"])
def test_the_same_places_as_before_when_nothing_is_cut(recording, clips):
    recording.plan(clips or [(0.0, LENGTH)], BEST_CUT_OUT + [(15.0, 19.5, 50)])
    if clips is None:
        (recording.folder / "cuts.json").unlink()
    assert recording.cover() == 11.0
    assert recording.asked == [11.0, 4.0, 15.675, 16.575, 17.25, 17.925, 18.825]


def test_no_frame_from_behind_the_end_of_a_clip(recording, tmp_path):
    """Asked for 7.97 seconds, FFmpeg gives the frame at 8.0: the first of what was cut out."""
    recording.plan([(0.0, 8.0)])
    target = tmp_path / "frame.jpg"
    assert covers._extract_cover_reference_frame(recording.settings, recording.source, target, 7.97) and at(target) == 8.0
    target.unlink()
    assert not covers._extract_cover_reference_frame(recording.settings, recording.source, target, 7.97, 8.0)
    assert covers._extract_cover_reference_frame(recording.settings, recording.source, target, 7.95, 8.0) and at(target) == 7.96


def test_a_stored_picture_is_used_as_long_as_the_video_shows_it(recording):
    recording.plan([(0.0, LENGTH)], BEST_CUT_OUT)
    assert (recording.cover(), len(recording.asked)) == (11.0, 2)
    assert (recording.cover(), recording.asked) == (11.0, [])
    recording.plan([(0.0, 7.0), (8.0, 16.0)], BEST_CUT_OUT)
    assert (recording.cover(), recording.asked) == (11.0, []), "the cut is somewhere else"
    recording.plan([(0.0, 11.0), (11.05, LENGTH)], BEST_CUT_OUT)
    assert recording.cover() != 11.0 and len(recording.asked) == 2, "cut out right there"
    recording.plan(CUT, BEST_CUT_OUT)
    assert (recording.cover(), recording.asked) == (4.0, [4.0])
    assert (recording.cover(), recording.asked) == (4.0, [])


@pytest.mark.parametrize("clips, asked, chosen", [
    ([(1.0, 2.5), (4.0, 6.0), (15.0, 17.0)], [], 2.4),
    ([(4.0, 6.0), (15.0, 17.0), (7.0, 7.5)], [5.0, 16.0, 7.25], 5.0),
], ids=["the thumbnail is in the video", "the thumbnail was cut out"])
def test_short_clips_give_a_picture_when_the_thumbnail_was_cut_out(recording, clips, asked, chosen):
    recording.plan(clips)
    assert (recording.cover(), recording.asked) == (chosen, asked)


@pytest.mark.parametrize("known", [True, False], ids=["cut out", "its time is not known"])
def test_a_thumbnail_nobody_can_vouch_for_is_not_used(recording, known):
    recording.plan([(4.0, 6.0)], BEST_CUT_OUT)
    recording.source.unlink()  # moved away since
    if not known:
        recording.thumbnail(5.0)
        (recording.folder / "thumbnail.json").unlink()
    assert recording.cover() is None, "the image service is asked without a picture"
    offline = replace(recording.settings, cover_fallback_local=True, cover_api_key="")
    with pytest.raises(ProviderRequestError) as raised:
        covers.generate_cover_candidates(offline, recording.folder, title="t")
    manifest = json.loads((recording.folder / "cover_manifest.json").read_text("utf-8"))
    assert raised.value.code == manifest["error_code"] == "frame_unavailable" and "cut out" in manifest["error"]


def test_a_cover_made_on_this_computer_shows_the_same_picture(recording):
    recording.plan(CUT, BEST_CUT_OUT)
    offline = replace(recording.settings, cover_fallback_local=True, cover_api_key="", cover_output_format="png")
    before = {path.name: path.read_bytes() for path in recording.folder.iterdir()}
    manifest = covers.generate_cover_candidates(offline, recording.folder, title="", aspects=["9:16"])
    assert (manifest["status"], manifest["generator"]) == ("ready", "fallback_frame_composite") and not recording.sent
    assert at(recording.folder / manifest["candidates"]["9:16"][0]["file"]) == at(recording.folder / "highlight_thumbnail.jpg") == 4.0
    assert {name: (recording.folder / name).read_bytes() for name in before} == before


def test_the_colours_told_to_the_image_service_are_of_a_picture_in_the_video(recording):
    """Some services take no picture; they are only told the colours of a stored one."""
    recording.plan([(0.0, LENGTH)], BEST_CUT_OUT)
    recording.cover()
    recording.plan(CUT, BEST_CUT_OUT)
    assert covers._cover_context(recording.folder, "t")["thumbnail"].endswith("rgb 0,60,0"), "of the thumbnail, at 2.4 seconds"
    recording.plan([(4.0, 6.0)], BEST_CUT_OUT)
    assert covers._cover_context(recording.folder, "t")["thumbnail"] == "no thumbnail available"
