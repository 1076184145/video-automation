"""A translated video shows the translation, and only a translation of the present transcript.

"Render translated final" always renders by force. It used to write the captions of the transcript into the caption file of
the translation first, so the video showed the original words. The captions of a translation are now made from the saved
translation, for the clips, the layout and the style of the render. A translation that is missing, unreadable, of another
language or of an earlier transcript is refused before the earlier video is touched.

FFmpeg is not started here: a stand-in keeps the caption file it was asked to burn in. The frames of real renders are checked
outside of these tests.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest

from video_automation import render, subtitle_translation
from video_automation.api import _execute_managed_job_command, _execute_queue_item, create_server
from video_automation.api_job_utils import job_files, remove_render_outputs, update_transcript_from_editor
from video_automation.library_api import queue_repository_for
from video_automation.subtitle_translation import translate_subtitles

from mp4_files import rendered
from pipeline_support import read_json

A, B = (0.0, 4.0), (10.0, 14.0)
SOURCE = [(0.5, 3.5, "source one"), (6.0, 8.0, "source cut"), (10.5, 11.5, "source two"), (12.0, 12.8, "um"), (13.0, 13.8, "source end")]
ANSWERS = {
    "en": {"source one": "english one", "source cut": "english cut", "source two": "english two", "um": "", "source end": "english end", "source fixed": "english fixed"},
    "ja": {"source one": "日本語で書いた一番目の行", "source cut": "切り取られた行", "source two": "二番目の行", "um": "", "source end": "最後の行です", "source fixed": "直した行"},
}
LABELS = {"English": "en", "Japanese": "ja"}


def cues(text: str) -> list[tuple[str, str, str]]:
    lines = [line.split(",", 9) for line in text.splitlines() if line.startswith("Dialogue:")]
    return [(fields[1], fields[2], fields[9]) for fields in lines]


def write_plan(job_dir: Path, *clips: tuple[float, float]) -> None:
    kept = [{"start": start, "end": end, "duration": end - start, "keep": True} for start, end in clips]
    (job_dir / "cuts.json").write_text(json.dumps({"duration_seconds": 20.0, "clips": kept}), encoding="utf-8")


def write_transcript(job_dir: Path, segments: list[tuple[float, float, str]] = SOURCE) -> None:
    payload = {"language": "xx", "segments": [{"start": start, "end": end, "text": text} for start, end, text in segments]}
    (job_dir / "transcript.json").write_text(json.dumps(payload), encoding="utf-8")


def write_crop_plan(job_dir: Path) -> None:
    crop = {"status": "ready", "target": {"width": 1080, "height": 1920}, "ffmpeg_filter": "scale=1080:1920"}
    (job_dir / "crop_plan.json").write_text(json.dumps(crop), encoding="utf-8")


@pytest.fixture
def job(make_job):
    job = make_job(status="needs_review")
    manifest = {"duration_seconds": 20.0, "streams": [{"codec_type": "video", "width": 1280, "height": 720}]}
    (job.job_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    write_transcript(job.job_dir)
    write_plan(job.job_dir, A, B)
    return job


@pytest.fixture(autouse=True)
def provider(monkeypatch) -> list[str]:
    """Translates with ANSWERS; returns the languages it was asked for."""
    asked: list[str] = []

    def answer(settings, *, user, **_: Any) -> dict[str, Any]:
        question = json.loads(user)
        language = LABELS[question["target_language"]]
        asked.append(language)
        return {"translations": [{"id": item["id"], "text": ANSWERS[language][item["text"]]} for item in question["segments"]]}

    monkeypatch.setattr(subtitle_translation, "call_structured_llm", answer)
    return asked


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch) -> list[dict[str, Any]]:
    """Every render: the filters, and the caption file as it was when FFmpeg started. The "video" holds the same text."""
    runs: list[dict[str, Any]] = []

    def run(settings, command, **_: Any) -> CompletedProcess:
        filters = " ".join(str(part) for part in command)
        burned = re.search(r"subtitles='([^']+)'", filters)
        output = Path(command[-1])
        name = re.sub(r"^\.rendering-\w+-", "", output.name)  # the name it gets when it is complete
        ass = Path(burned[1].replace("\\:", ":").replace("\\\\", "/")) if burned else None
        text = ass.read_text(encoding="utf-8") if ass else ""
        runs.append({"filters": filters, "ass": ass.name if ass else "", "text": text, "output": name})
        output.write_bytes(rendered(command, f"{name}: {cues(text)}"))
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(render, "_run_ffmpeg_with_resource_gate", run)
    monkeypatch.setattr(render, "_valid_media_output", lambda settings, path: path.is_file() and path.stat().st_size > 0)
    monkeypatch.setattr(render, "_refresh_web_preview", lambda *args, **kwargs: None)
    return runs


@pytest.fixture
def api(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def call(job, language: str) -> tuple[int, Any]:
        client = AuthenticatedConnection(server, timeout=10)
        try:
            body = json.dumps({"target_language": language})
            client.request("POST", f"/jobs/{job.job_dir.name}/subtitles/render-translated", body, {"Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    try:
        yield call
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def render_translated(settings, job, language: str) -> None:
    """Run the queued command the way the queue worker does."""
    _execute_managed_job_command(settings, job, "render_translated_subtitles", {"target_language": language}, control_callback=lambda: None)


def translation_path(job, language: str = "en") -> Path:
    return job.job_dir / f"transcript_translated_{language}.json"


def marked(job) -> dict[str, str]:
    return {file["name"]: file["earlier_reason"] for file in job_files(job.job_dir) if file.get("from_earlier_plan")}


# ----- the words in the video -----

ONE, TWO, END = ("0:00:00.50", "0:00:03.50"), ("0:00:04.50", "0:00:05.50"), ("0:00:07.00", "0:00:07.80")


@pytest.mark.parametrize("layout", ["landscape", "vertical"])
def test_the_video_shows_the_translation_however_often_it_is_rendered(settings, job, ffmpeg, layout):
    if layout == "vertical":
        (job.job_dir / "final_render_preview.json").write_text('{"vertical": true}', encoding="utf-8")
        write_crop_plan(job.job_dir)
    for language in ("en", "ja"):
        translate_subtitles(settings, job.job_dir, target_language=language, force=True)
    expected = {language: [(*time, ANSWERS[language][text]) for time, text in ((ONE, "source one"), (TWO, "source two"), (END, "source end"))] for language in ("en", "ja")}
    files = {language: job.job_dir / f"subtitles_translated_{language}_clipped.ass" for language in ("en", "ja")}
    translated = {language: path.read_bytes() for language, path in files.items()}

    for language in ("en", "ja", "en", "en"):
        render_translated(settings, job, language)
        assert ffmpeg[-1]["output"] == f"final_translated_{language}.mp4"
        assert ffmpeg[-1]["ass"] == files[language].name
        assert cues(ffmpeg[-1]["text"]) == expected[language]  # nothing at the line that was left blank
        assert ("scale=1080:1920" in ffmpeg[-1]["filters"]) == (layout == "vertical")
        assert ("PlayResX: 1080" in ffmpeg[-1]["text"]) == (layout == "vertical")
        assert {name: path.read_bytes() for name, path in files.items()} == translated


def test_the_translation_follows_the_clips_and_the_style_of_the_render(settings, job, ffmpeg):
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    write_plan(job.job_dir, B)
    used = replace(settings, subtitle_replacements=(("two", "2"),), ass_preset="bilibili")
    render_translated(used, job, "en")
    assert cues(ffmpeg[-1]["text"]) == [("0:00:00.50", "0:00:01.50", "english 2"), ("0:00:03.00", "0:00:03.80", "english end")]
    render.render_final_video(used, job.job_dir, job.source_path, force=True, burn_subtitles=True)
    style = [line for line in ffmpeg[-1]["text"].splitlines() if line.startswith("Style:")]
    assert style == [line for line in ffmpeg[-2]["text"].splitlines() if line.startswith("Style:")]


@pytest.mark.parametrize("since", ["edits-saved", "other-platform-rendered"])
def test_a_vertical_video_is_translated_in_its_own_layout(settings, job, ffmpeg, since):
    write_crop_plan(job.job_dir)
    render.render_final_video(settings, job.job_dir, job.source_path, force=True, vertical=True, burn_subtitles=True)
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    if since == "edits-saved":  # removes the video and its render preview
        remove_render_outputs(job.job_dir)
        write_plan(job.job_dir, B)
    else:  # has written the render preview last
        several = replace(settings, export_platforms=("douyin", "bilibili"))
        render.render_platform_variants(several, job.job_dir, job.source_path, primary_vertical=True)
        assert read_json(job.job_dir / "final_render_preview.json")["vertical"] is False
    render_translated(settings, job, "en")
    assert "scale=1080:1920" in ffmpeg[-1]["filters"] and "PlayResX: 1080" in ffmpeg[-1]["text"]


def test_the_segmented_render_burns_in_the_same_captions(settings, job, monkeypatch):
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    seen: list[tuple[str, list[str]]] = []

    def segmented(settings, effective, job_dir, source, output, *, subtitle_filename, **_: Any) -> Path:
        seen.append((subtitle_filename, [cue[2] for cue in cues((job_dir / subtitle_filename).read_text(encoding="utf-8"))]))
        return output

    monkeypatch.setattr(render, "_render_final_segmented", segmented)
    render_translated(replace(settings, render_segment_parallel_enabled=True), job, "en")
    assert seen == [("subtitles_translated_en_clipped.ass", ["english one", "english two", "english end"])]


def test_captions_in_the_spoken_language_are_unchanged(settings, job, ffmpeg):
    spoken = ["source one", "source two", "um", "source end"]
    render.render_final_video(settings, job.job_dir, job.source_path, force=True, burn_subtitles=True)
    assert (ffmpeg[-1]["ass"], [cue[2] for cue in cues(ffmpeg[-1]["text"])]) == ("subtitles_clipped.ass", spoken)
    own = (job.job_dir / "subtitles_clipped.ass").read_bytes()
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    render_translated(settings, job, "en")
    assert (job.job_dir / "subtitles_clipped.ass").read_bytes() == own

    # A further platform has a caption file of its own: its style, the words of the transcript.
    several = replace(settings, export_platforms=("douyin", "bilibili"))
    render.render_platform_variants(several, job.job_dir, job.source_path, primary_vertical=True, burn_subtitles=True)
    assert (ffmpeg[-1]["ass"], [cue[2] for cue in cues(ffmpeg[-1]["text"])]) == ("subtitles_clipped_bilibili.ass", spoken)


def test_a_translation_without_any_words_leaves_the_video_without_captions(settings, job, ffmpeg, monkeypatch):
    monkeypatch.setitem(ANSWERS, "en", dict.fromkeys(ANSWERS["en"], ""))
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    render_translated(settings, job, "en")
    assert ffmpeg[-1]["ass"] == "subtitles_translated_en_clipped.ass" and cues(ffmpeg[-1]["text"]) == []


# ----- translations that cannot be used -----

def break_translation(job, case: str) -> None:
    path = translation_path(job)
    saved = read_json(path)
    segments = [(start, end, text.replace("two", "fixed")) for start, end, text in SOURCE]
    if case == "transcript-corrected":
        write_transcript(job.job_dir, segments)
    elif case == "line-removed-from-transcript":
        write_transcript(job.job_dir, SOURCE[1:])
    elif case == "line-moved-in-transcript":
        write_transcript(job.job_dir, [(0.6, 3.5, "source one"), *SOURCE[1:]])
    elif case == "transcript-gone":
        (job.job_dir / "transcript.json").unlink()
    elif case == "other-language":
        path.write_text(json.dumps({**saved, "target_language": "ja"}), encoding="utf-8")
    elif case == "no-language":
        path.write_text(json.dumps({key: value for key, value in saved.items() if key != "target_language"}), encoding="utf-8")
    elif case == "no-segments":
        path.write_text(json.dumps({**saved, "segments": None}), encoding="utf-8")
    elif case == "segment-without-time":
        path.write_text(json.dumps({**saved, "segments": [{"text": "english one"}]}), encoding="utf-8")
    elif case == "segment-at-no-time":
        path.write_text(json.dumps({**saved, "segments": [{"start": 0.5, "end": float("nan"), "text": "english one"}]}), encoding="utf-8")
    elif case == "segment-without-text":
        path.write_text(json.dumps({**saved, "segments": [{"start": 0.5, "end": 3.5, "text": None}]}), encoding="utf-8")
    elif case == "not-json":
        path.write_text('{"segments": [', encoding="utf-8")
    elif case == "empty-file":
        path.write_bytes(b"")


OUTDATED = ["transcript-corrected", "line-removed-from-transcript", "line-moved-in-transcript", "transcript-gone"]
UNREADABLE = ["other-language", "no-language", "no-segments", "segment-without-time", "segment-at-no-time", "segment-without-text", "not-json", "empty-file"]


@pytest.mark.parametrize("case", OUTDATED + UNREADABLE)
def test_an_unusable_translation_is_refused_and_the_earlier_video_stays(settings, job, api, ffmpeg, provider, case):
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    render_translated(settings, job, "en")
    video, captions = job.job_dir / "final_translated_en.mp4", job.job_dir / "subtitles_translated_en_clipped.ass"
    before = video.read_bytes(), captions.read_bytes()
    rendered = len(ffmpeg)
    break_translation(job, case)

    code = "translation_outdated" if case in OUTDATED else "translation_invalid"
    status, body = api(job, "en")
    assert (status, body["error"]["code"]) == (409, code)
    assert "Translate the subtitles again" in body["error"]["message"] and "English" in body["error"]["message"]
    # The transcript can also change while the render waits for its turn.
    with pytest.raises(RuntimeError, match="Translate the subtitles again"):
        render_translated(settings, job, "en")
    assert read_json(job.job_dir / "subtitle_translation_render_en.json")["status"] == "failed"
    assert (video.read_bytes(), captions.read_bytes()) == before and len(ffmpeg) == rendered

    # Nothing of it is listed as current, until the subtitles are translated and rendered again.
    of_translation = {file["name"] for file in job_files(job.job_dir) if re.fullmatch(r"(final|transcript|subtitles)_translated_en.*", file["name"])}
    assert marked(job) == dict.fromkeys(of_translation, code) and "final_translated_en.mp4" in of_translation
    if case == "transcript-gone":
        return
    asked = len(provider)
    os.utime(video, ns=(0, video.stat().st_mtime_ns - 10**10))
    translate_subtitles(settings, job.job_dir, target_language="en")  # not forced: an unusable result is not a cached one
    assert len(provider) == asked + 1
    assert "final_translated_en.mp4" in marked(job) and not any(name.startswith(("transcript", "subtitles")) for name in marked(job))
    assert api(job, "en")[0] == 202
    render_translated(settings, job, "en")
    words = [cue[2] for cue in cues(ffmpeg[-1]["text"])]
    assert words == {
        "transcript-corrected": ["english one", "english fixed", "english end"],
        "line-removed-from-transcript": ["english two", "english end"],
    }.get(case, ["english one", "english two", "english end"])
    assert marked(job) == {}


def test_a_current_translation_is_not_made_again(settings, job, provider):
    first = translate_subtitles(settings, job.job_dir, target_language="en")
    assert translate_subtitles(settings, job.job_dir, target_language="en") == first and provider == ["en"]
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    translate_subtitles(settings, job.job_dir, target_language="ja")
    assert provider == ["en", "en", "ja"]


def test_saving_the_transcript_unchanged_keeps_the_translation(settings, job, api, ffmpeg):
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    update_transcript_from_editor(job.job_dir, read_json(job.job_dir / "transcript.json")["segments"])
    assert api(job, "en")[0] == 202
    render_translated(settings, job, "en")
    assert [cue[2] for cue in cues(ffmpeg[-1]["text"])] == ["english one", "english two", "english end"]


def test_one_language_says_nothing_about_another(settings, job, api, ffmpeg):
    for language in ("en", "ja"):
        translate_subtitles(settings, job.job_dir, target_language=language, force=True)
    break_translation(job, "not-json")
    assert api(job, "en")[0] == 409 and api(job, "ja")[0] == 202
    render_translated(settings, job, "ja")
    assert [cue[2] for cue in cues(ffmpeg[-1]["text"])] == ["日本語で書いた一番目の行", "二番目の行", "最後の行です"]
    assert not any("_ja" in name for name in marked(job))


def test_a_language_without_a_translation_gets_no_other_text(settings, job, api, ffmpeg):
    status, body = api(job, "ja")
    assert (status, body["error"]) == (400, "translated subtitles are not ready for ja")
    # Captions of which the translation was removed cannot be checked, nor made for other clips.
    translate_subtitles(settings, job.job_dir, target_language="ja", force=True)
    translation_path(job, "ja").unlink()
    with pytest.raises(RuntimeError, match="There is no saved Japanese translation. Translate the subtitles first."):
        render_translated(settings, job, "ja")
    with pytest.raises(RuntimeError, match="unsupported subtitle translation target"):
        render.render_final_video(settings, job.job_dir, job.source_path, force=True, burn_subtitles=True, subtitle_filename="subtitles_translated_fr_clipped.ass")
    assert ffmpeg == []


# ----- translations of earlier versions, which do not say what they were made from -----

@pytest.mark.parametrize(("change", "usable"), [
    (None, True), ("transcript-saved-later", False), ("line-removed-from-transcript", False), ("line-moved-in-transcript", False), ("transcript-gone", False),
])
def test_a_translation_of_an_earlier_version(settings, job, api, ffmpeg, change, usable):
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    path, transcript = translation_path(job), job.job_dir / "transcript.json"
    saved = read_json(path)
    assert saved.pop("source_fingerprint")
    path.write_text(json.dumps(saved), encoding="utf-8")
    if change and change != "transcript-saved-later":
        break_translation(job, change)
    if transcript.exists():
        later = 10**10 if change == "transcript-saved-later" else -(10**10)
        os.utime(transcript, ns=(0, path.stat().st_mtime_ns + later))
    if not usable:
        assert (api(job, "en")[0], api(job, "en")[1]["error"]["code"]) == (409, "translation_outdated")
        return
    assert api(job, "en")[0] == 202
    render_translated(settings, job, "en")
    assert [cue[2] for cue in cues(ffmpeg[-1]["text"])] == ["english one", "english two", "english end"]
    assert marked(job) == {}


# ----- the preview of the job -----

@pytest.mark.parametrize("pieces", ["whole", "segmented"])
def test_a_translated_video_leaves_the_preview_of_the_final_video(settings, job, ffmpeg, monkeypatch, pieces):
    """web_preview.mp4 is what the job page plays as its video. Made from the translated video it showed the translation
    as the job's own video, newer than final.mp4, and a later preview of final.mp4 took it for current."""
    refreshed: list[str] = []
    monkeypatch.setattr(render, "_refresh_web_preview", lambda settings, job_dir, *, source_path=None, force: refreshed.append(source_path.name))
    if pieces == "segmented":
        settings = replace(settings, render_segment_parallel_enabled=True)

        def segmented(settings, effective, job_dir, source, output, **kwargs):
            if kwargs["refresh_web_preview"]:
                refreshed.append(output.name)
            return output

        monkeypatch.setattr(render, "_render_final_segmented", segmented)
    render.render_final_video(settings, job.job_dir, job.source_path, force=True, burn_subtitles=True)
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)

    render_translated(settings, job, "en")

    assert refreshed == ["final.mp4"]


# ----- the encoder of the job -----

@pytest.mark.parametrize("pinned", [True, False])
def test_a_job_pinned_to_the_cpu_renders_its_translation_on_the_cpu(settings, job, ffmpeg, monkeypatch, pinned):
    """"Retry on the CPU" keeps libx264 for the job when the GPU encoder failed it; its commands used the global encoder."""
    monkeypatch.setattr(render, "probe_nvenc_encoder", lambda path: {"available": True})
    settings = replace(settings, render_video_encoder="h264_nvenc", api_host="127.0.0.1", api_port=0)
    queue = queue_repository_for(settings)
    if pinned:  # as the rerun route keeps it
        queue.complete(queue.enqueue(job.job_dir.name, {"path": str(job.source_path), "render_video_encoder": "libx264"})["id"])
    translate_subtitles(settings, job.job_dir, target_language="en", force=True)
    server = create_server(settings, start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        client = AuthenticatedConnection(server, timeout=10)
        client.request("POST", f"/jobs/{job.job_dir.name}/subtitles/render-translated", '{"target_language": "en"}', {"Content-Type": "application/json"})
        assert client.getresponse().status == 202
        client.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    _execute_queue_item(settings, queue.get_by_job(job.job_dir.name))

    assert ffmpeg[-1]["output"] == "final_translated_en.mp4"
    used = re.search(r"-c:v (\S+)", ffmpeg[-1]["filters"])[1]
    assert used == ("libx264" if pinned else "h264_nvenc")
    assert queue.process_options(job.job_dir.name) == ({"render_video_encoder": "libx264"} if pinned else {})
