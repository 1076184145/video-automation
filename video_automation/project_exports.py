"""Project folders for Premiere and Jianying/CapCut.

A folder is brought up to date file by file. The small files (timeline, subtitles, notes) are made each time and written
when they differ, so a corrected transcript, other clips or other subtitle settings always reach them. Videos and covers
are copied with their times, so a copy with the size and time of the file in the job is that file, and no large video has to
be read to find out. A damaged video is not copied. Nothing that the job does not have any more stays in the folder. Every file is replaced in one step,
and the manifest is written last: after a failed or interrupted export each file is either the old or the new one, and the
next export looks at all of them again.

The manifest also says what each folder was made from (``made_from``). Listings use it to tell an export of the present
clips, text and video from an earlier one.
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .clipped_captions import pauses_of, remap_captions
from .config import Settings
from .current_video import RENDER_INVALID_MESSAGE, RENDER_OUTDATED_MESSAGE, damage_of, preferred_video, shows_plan
from .cuts_version import read_cuts_file_version, require_kept_clips
from .io_utils import read_json_file, replace_file, write_json_atomic
from .kept_text import KeptText
from .profanity import apply_replacements, censor_text
from .subtitles import censor_across_captions, segments_from_transcript
from .timeline_mapping import frame_number, project_frame_spans, timeline_spans
from .timeline_mapping import kept_clips as _kept_clips
from .video_check import PROBLEMS, piece_seconds, video_problem

CLIP_EXPORT_LIMIT = 100
TARGETS = ("premiere", "jianying")
MANIFEST_VERSION = 2  # 1 did not say what the files were made from
MANIFEST_NAME = "project_export_manifest.json"
_PARTIAL = ".partial-"
_VIDEOS = ("final.mp4", "review.mp4")
_ADDITIONS = ("cover_vertical.jpg", "cover_landscape.jpg", "metadata.json")


def generate_project_exports(
    settings: Settings,
    job_dir: Path,
    *,
    targets: list[str] | None = None,
    include_clips: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    selected = _normalize_targets(targets)
    require_kept_clips(job_dir)
    manifest_path = job_dir / MANIFEST_NAME
    cached = read_json_file(manifest_path) or {}
    known = {target: record for target in TARGETS if (record := _record(cached, target))}

    # Everything small is read once, so that all files of an export belong to the same clips and text.
    cuts_version = read_cuts_file_version(job_dir)
    cuts = read_json_file(job_dir / "cuts.json") or {}
    transcript = read_json_file(job_dir / "transcript.json") or {}
    media_manifest = read_json_file(job_dir / "manifest.json") or {}
    clips = _kept_clips(cuts)
    if not clips:
        raise RuntimeError("cuts.json has no clips marked keep=true")
    made_from = {"plan": _plan_fingerprint(cuts), "transcript": _transcript_fingerprint(transcript)}

    output_root = job_dir / "project_exports"
    output_root.mkdir(parents=True, exist_ok=True)
    exports: dict[str, Any] = {}
    errors: list[dict[str, str]] = []

    if "premiere" in selected:
        try:
            exports["premiere"] = _export_premiere(
                settings, job_dir, output_root, media_manifest, clips, *_clipped_srt(settings, transcript, cuts, clips), made_from, force=force,
            )
        except Exception as exc:
            errors.append({"target": "premiere", "error": str(exc)})

    if "jianying" in selected:
        try:
            exports["jianying"] = _export_jianying(
                settings, job_dir, output_root, media_manifest, clips, *_clipped_srt(settings, transcript, cuts, clips), made_from,
                known.get("jianying", {}), described=KeptText(cuts, transcript).exported_clips(), include_clips=include_clips, force=force,
            )
        except Exception as exc:
            errors.append({"target": "jianying", "error": str(exc)})

    # An export that was not asked for now stays listed as long as it is one of the present clips, text and video.
    kept = {
        target: record for target, record in known.items()
        if target not in selected and _made_from_current(job_dir, record, made_from)
    }
    listed = {**exports, **kept}
    payload = {
        "version": MANIFEST_VERSION,
        "status": "ready" if exports and not errors else "partial" if exports else "failed",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "targets": [target for target in TARGETS if target in selected or target in kept],
        "include_clips": listed["jianying"]["include_clips"] if "jianying" in listed else include_clips,
        "cuts_version": cuts_version,
        "source_media": _source_summary(job_dir, media_manifest),
        "exports": listed,
        "errors": errors,
        "notes": [
            "Premiere export uses Final Cut Pro 7 XML for direct import.",
            "Jianying export is a stable handoff package, not a proprietary draft project.",
        ],
    }
    unchanged = not force and {**cached, "generated_at": payload["generated_at"]} == payload
    if not unchanged:
        write_json_atomic(manifest_path, payload)
    if not exports:  # also when it failed the same way before
        raise RuntimeError("; ".join(item["error"] for item in errors) or "project export failed")
    return cached if unchanged else payload


def export_is_current(job_dir: Path, target: str) -> bool | None:
    """Whether an export (``premiere`` or ``jianying``) was made from the clips, the transcript and the video the job has
    now; None if nothing tells. A new cover or title does not make it an earlier one, nor does a first video."""
    manifest_path = job_dir / MANIFEST_NAME
    manifest = read_json_file(manifest_path)
    cuts = read_json_file(job_dir / "cuts.json") or {}
    if manifest is None or not _kept_clips(cuts):
        return None
    if manifest.get("version") != MANIFEST_VERSION:  # older versions: not if one of its inputs was written later
        inputs = ["cuts.json", "transcript.json", *(_VIDEOS if target == "jianying" else ())]
        times = [(job_dir / name).stat().st_mtime_ns for name in inputs if (job_dir / name).exists()]
        return False if max(times, default=0) > manifest_path.stat().st_mtime_ns else None
    record = _record(manifest, target)
    return record is not None and _made_from_current(job_dir, record, {
        "plan": _plan_fingerprint(cuts),
        "transcript": _transcript_fingerprint(read_json_file(job_dir / "transcript.json") or {}),
    })


def _record(manifest: dict[str, Any], target: str) -> dict[str, Any] | None:
    """What the manifest says about an export, if it also says what it was made from."""
    exports = manifest.get("exports")
    record = exports.get(target) if isinstance(exports, dict) else None
    return record if isinstance(record, dict) and isinstance(record.get("made_from"), dict) else None


def _made_from_current(job_dir: Path, record: dict[str, Any], now: dict[str, Any]) -> bool:
    made_from = record["made_from"]
    videos = made_from.get("videos")
    return (
        all(made_from.get(key) == value for key, value in now.items())
        and isinstance(videos, dict)
        and all(_identity(job_dir / name) == identity and not damage_of(job_dir / name) for name, identity in videos.items())
    )


def _plan_fingerprint(cuts: dict[str, Any]) -> str:
    """Names the pieces of the recording that are kept, and the pauses the captions are timed with."""
    return _fingerprint([[[clip["start"], clip["end"]] for clip in _kept_clips(cuts)], pauses_of(cuts)])


def _transcript_fingerprint(transcript: dict[str, Any]) -> str:
    """Names the words and their times, as far as the subtitles depend on them."""
    segments = segments_from_transcript(transcript, as_written=True) if isinstance(transcript.get("segments"), list) else []
    return _fingerprint([[_word(segment), [_word(word) for word in segment.get("words", [])]] for segment in segments])


def _word(value: dict[str, Any]) -> list[Any]:
    return [round(float(value["start"]), 3), round(float(value["end"]), 3), value["text"]]


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def _identity(path: Path) -> list[int | str] | None:
    """Size and time of a file. A copy made by ``_copy_file`` has those of the file it was copied from."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return [stat.st_size, str(stat.st_mtime_ns)]


def _export_premiere(
    settings: Settings,
    job_dir: Path,
    output_root: Path,
    media_manifest: dict[str, Any],
    clips: list[dict[str, float]],
    subtitles: str,
    left_out: list[dict[str, float]],
    made_from: dict[str, Any],
    *,
    force: bool,
) -> dict[str, Any]:
    target_dir = _target_dir(output_root, "premiere")
    source, source_mode, timeline_clips = _premiere_source_and_clips(job_dir, media_manifest, clips)
    fps = _fps(media_manifest)
    width = _manifest_dimension(media_manifest, "width") or 1920
    height = _manifest_dimension(media_manifest, "height") or 1080
    duration = _duration_for_source(media_manifest, source, timeline_clips)
    # The timeline plays a rendered video only when the recording is gone.
    videos = {source.name: _identity(source)} if source_mode == "rendered_fallback" else {}
    files = [
        _write_text(job_dir, target_dir / name, text, force=force)
        for name, text in {
            "premiere_timeline.xml": _fcp7_xml(source, timeline_clips, fps=fps, width=width, height=height, duration=duration),
            # The rendered fallback already contains the edits, but the transcript uses original time.
            "premiere_subtitles.srt": subtitles,
            "README_IMPORT.txt": _premiere_readme(source, source_mode) + _left_out_note(left_out),
        }.items()
    ]
    return {
        "status": "ready",
        "format": "final_cut_pro_7_xml",
        "source_mode": source_mode,
        "clip_count": len(timeline_clips),
        "made_from": {**made_from, "videos": videos},
        "files": files,
        **({"subtitles_left_out": left_out} if left_out else {}),
        "import_note": "Premiere Pro: File > Import, then select premiere_timeline.xml. Import the SRT separately if needed.",
    }


def _export_jianying(
    settings: Settings,
    job_dir: Path,
    output_root: Path,
    media_manifest: dict[str, Any],
    clips: list[dict[str, float]],
    subtitles: str,
    left_out: list[dict[str, float]],
    made_from: dict[str, Any],
    earlier: dict[str, Any],
    *,
    described: list[dict[str, Any]],
    include_clips: bool,
    force: bool,
) -> dict[str, Any]:
    target_dir = _target_dir(output_root, "jianying_package")
    copied: list[dict[str, Any]] = []
    videos: dict[str, Any] = {}
    for name in (*_VIDEOS, *_ADDITIONS):
        source = job_dir / name
        # A video that is damaged or shows an earlier cut is left out. Without it the folder is made from the recording alone.
        if source.is_file() and not (name in _VIDEOS and (damage_of(source) or shows_plan(source, {"clips": clips}) is False)):
            if name in _VIDEOS:
                videos[name] = _identity(source)
            copied.append(_copy_file(job_dir, source, target_dir / name, force=force))
        else:
            (target_dir / name).unlink(missing_ok=True)

    copied.append(_write_text(job_dir, target_dir / "subtitles.srt", subtitles, force=force))
    clips_json = json.dumps({"clips": described, "source": "cuts.json"}, ensure_ascii=False, indent=2)
    copied.append(_write_text(job_dir, target_dir / "clips.json", clips_json, force=force))

    recording = _original_source(media_manifest)
    recorded = [str(recording), *(_identity(recording) or [])] if recording else []
    before = earlier.get("made_from", {}).get("recording") or []
    if len(recorded) == 1 and before[:1] == recorded:
        recorded = before  # the recording is gone; the clips cut from it are still the ones of the plan, or removed
    clip_files = _export_clips(
        settings, job_dir, target_dir / "clips", recording, clips[:CLIP_EXPORT_LIMIT],
        earlier.get("clips") if before == recorded else [], wanted=include_clips, force=force,
        lasts=_duration_for_source(media_manifest, recording, clips) if recording else 0.0,
    )

    readme = _jianying_readme(include_clips=include_clips or bool(clip_files), clip_count=len(clip_files)) + _left_out_note(left_out)
    copied.append(_write_text(job_dir, target_dir / "README_IMPORT.txt", readme, force=force))

    return {
        "status": "ready",
        "format": "handoff_package",
        "include_clips": include_clips or bool(clip_files),
        "clip_export_limit": CLIP_EXPORT_LIMIT,
        "clip_export_truncated": bool(clip_files) and len(clips) > CLIP_EXPORT_LIMIT,
        "made_from": {**made_from, "videos": videos, "recording": recorded},
        "files": copied,
        "clips": clip_files,
        **({"subtitles_left_out": left_out} if left_out else {}),
        "import_note": "Import the video and subtitles.srt into Jianying/CapCut manually. This is not a draft project.",
    }


def _export_clips(
    settings: Settings,
    job_dir: Path,
    clips_dir: Path,
    recording: Path | None,
    clips: list[dict[str, float]],
    earlier: Any,
    *,
    wanted: bool,
    force: bool,
    lasts: float = 0.0,
) -> list[dict[str, Any]]:
    """Cut one file per clip from the recording, which lasts ``lasts`` seconds by its header. ``earlier`` lists the files
    cut from the same recording before: one that holds the same piece is not cut again, and clips that were not asked for
    now stay only if all of them are current. A file is used only if it is a whole video with the picture of its piece."""
    names = [f"clip_{index:03d}.mp4" for index in range(1, len(clips) + 1)]
    listed = {entry.get("name"): entry for entry in earlier if isinstance(entry, dict)} if isinstance(earlier, list) else {}

    def problem(path: Path, clip: dict[str, float]) -> str | None:
        start, end = float(clip["start"]), float(clip["start"]) + float(clip["duration"])
        return video_problem(path, seconds=piece_seconds(recording, start, end, lasts) if recording else end - start)

    def current(name: str, clip: dict[str, float]) -> bool:
        entry = listed.get(name) or {}
        piece = [entry.get("start"), entry.get("duration")] == [clip["start"], clip["duration"]]
        same = piece and _identity(clips_dir / name) == [entry.get("size_bytes"), entry.get("modified_at_ns")]
        return same and not problem(clips_dir / name, clip)

    up_to_date = {name: current(name, clip) for name, clip in zip(names, clips, strict=True)}
    can_cut = wanted and recording is not None and recording.exists()
    if not can_cut and not all(up_to_date.values()):
        names = []
    for path in [*clips_dir.glob("clip_*.mp4"), *clips_dir.glob(f"{_PARTIAL}*")]:
        if path.name not in names:
            path.unlink()
    if not names:
        if clips_dir.is_dir() and not any(clips_dir.iterdir()):
            clips_dir.rmdir()
        return []
    clips_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []
    for name, clip in zip(names, clips, strict=True):
        if not up_to_date[name] or (can_cut and force):
            with _replaced(clips_dir / name) as partial:
                _copy_segment(settings, recording, partial, float(clip["start"]), float(clip["duration"]))
                # FFmpeg can finish without an error and leave less picture than the clip, as from a recording that
                # ends early or is cut off. The last good file stays.
                if reason := problem(partial, clip):
                    raise RuntimeError(
                        f"clip export failed: {name} is not a whole copy of its clip ({PROBLEMS[reason]}). "
                        "Check the recording and export again."
                    )
        files.append({**_entry(job_dir, clips_dir / name), "start": clip["start"], "duration": clip["duration"]})
    return files


def _fcp7_xml(
    source: Path,
    clips: list[dict[str, float]],
    *,
    fps: float,
    width: int,
    height: int,
    duration: float,
) -> str:
    timebase, ntsc = _timebase(fps)
    frames = project_frame_spans(timeline_spans(clips), timebase, ntsc, duration)
    source_duration_frames = max(1, frame_number(duration, timebase, ntsc))
    timeline_duration_frames = frames[-1][1] if frames else 0
    xmeml = ET.Element("xmeml", {"version": "4"})
    sequence = ET.SubElement(xmeml, "sequence", {"id": "sequence-1"})
    ET.SubElement(sequence, "name").text = f"{source.stem} - Video Automation"
    _rate(sequence, timebase, ntsc)
    ET.SubElement(sequence, "duration").text = str(timeline_duration_frames)
    media = ET.SubElement(sequence, "media")
    video = ET.SubElement(media, "video")
    track = ET.SubElement(video, "track")
    audio = ET.SubElement(media, "audio")
    audio_track = ET.SubElement(audio, "track")

    for index, (start_frame, end_frame, in_frame, out_frame) in enumerate(frames, start=1):
        video_id = f"clipitem-v{index}"
        audio_id = f"clipitem-a{index}"
        _clipitem(
            track,
            video_id,
            source,
            index,
            start_frame,
            end_frame,
            in_frame,
            out_frame,
            source_duration_frames,
            timebase,
            ntsc,
            width,
            height,
            kind="video",
            linked_id=audio_id,
            full_file_definition=index == 1,
        )
        _clipitem(
            audio_track,
            audio_id,
            source,
            index,
            start_frame,
            end_frame,
            in_frame,
            out_frame,
            source_duration_frames,
            timebase,
            ntsc,
            width,
            height,
            kind="audio",
            linked_id=video_id,
            full_file_definition=False,
        )

    text = ET.tostring(xmeml, encoding="utf-8", xml_declaration=True).decode("utf-8")
    return text.replace("?>", "?>\n<!DOCTYPE xmeml>", 1)


def _clipitem(
    parent: ET.Element,
    item_id: str,
    source: Path,
    index: int,
    start: int,
    end: int,
    in_frame: int,
    out_frame: int,
    source_duration_frames: int,
    timebase: int,
    ntsc: bool,
    width: int,
    height: int,
    *,
    kind: str,
    linked_id: str,
    full_file_definition: bool,
) -> None:
    item = ET.SubElement(parent, "clipitem", {"id": item_id})
    ET.SubElement(item, "name").text = f"{source.name} #{index:03d}"
    ET.SubElement(item, "duration").text = str(max(1, end - start))
    _rate(item, timebase, ntsc)
    ET.SubElement(item, "start").text = str(start)
    ET.SubElement(item, "end").text = str(end)
    ET.SubElement(item, "in").text = str(in_frame)
    ET.SubElement(item, "out").text = str(out_frame)
    file_node = ET.SubElement(item, "file", {"id": "file-1"})
    if not full_file_definition:
        _links(item, item_id, linked_id, kind, index)
        return
    ET.SubElement(file_node, "name").text = source.name
    ET.SubElement(file_node, "pathurl").text = _path_url(source)
    _rate(file_node, timebase, ntsc)
    ET.SubElement(file_node, "duration").text = str(source_duration_frames)
    media = ET.SubElement(file_node, "media")
    video = ET.SubElement(media, "video")
    sample = ET.SubElement(video, "samplecharacteristics")
    _rate(sample, timebase, ntsc)
    ET.SubElement(sample, "width").text = str(width)
    ET.SubElement(sample, "height").text = str(height)
    audio = ET.SubElement(media, "audio")
    ET.SubElement(audio, "channelcount").text = "2"
    _links(item, item_id, linked_id, kind, index)


def _links(item: ET.Element, item_id: str, linked_id: str, kind: str, index: int) -> None:
    link = ET.SubElement(item, "link")
    ET.SubElement(link, "linkclipref").text = item_id
    ET.SubElement(link, "mediatype").text = kind
    ET.SubElement(link, "trackindex").text = "1"
    ET.SubElement(link, "clipindex").text = str(index)
    other = ET.SubElement(item, "link")
    ET.SubElement(other, "linkclipref").text = linked_id
    ET.SubElement(other, "mediatype").text = "audio" if kind == "video" else "video"
    ET.SubElement(other, "trackindex").text = "1"
    ET.SubElement(other, "clipindex").text = str(index)


def _clipped_srt(
    settings: Settings, transcript: dict[str, Any], cuts: dict[str, Any], clips: list[dict[str, float]],
) -> tuple[str, list[dict[str, float]]]:
    """The subtitles of the kept clips, and the times of the lines that are not among them although a part was kept."""
    kept_text = KeptText(cuts, transcript)
    lines = transcript.get("segments")
    kept: list[dict[str, Any]] = []
    left_out: list[dict[str, float]] = []
    for line in lines if isinstance(lines, list) else []:
        remaining = kept_text.segments([line], only_doubtful=True)
        kept += remaining
        if not remaining and kept_text.touches(line):
            left_out.append({"start": float(line["start"]), "end": float(line["end"])})
    # The same phrases as in the video. A recognised segment is up to 30 s long and can reach over many clips.
    segments = segments_from_transcript({**transcript, "segments": kept}, as_written=True, whole=settings.profanity_words)
    # Without a minimum duration every cue keeps its mapped time; only a word the edit left without any is added back.
    remapped = remap_captions(segments, clips, pauses_of(cuts))
    captions: list[dict[str, Any]] = []
    for segment in remapped:
        text = apply_replacements(str(segment["text"]), settings.subtitle_replacements)
        text = censor_text(text, settings.profanity_words, replacement=settings.subtitle_censor_replacement).strip()
        if text:
            captions.append({**segment, "text": text})
    blocks = [
        f"{number}\n{_srt_time(caption['start'])} --> {_srt_time(caption['end'])}\n{caption['text']}\n"
        for number, caption in enumerate(censor_across_captions(settings, captions, clips), 1)
    ]
    return "\n".join(blocks), left_out


def _left_out_note(lines: list[dict[str, float]]) -> str:
    if not lines:
        return ""
    return "\n".join([
        "",
        f"Lines left out of the subtitle file: {len(lines)}",
        "They have no word times, and speech was cut out of them, so nobody can tell which of their words are still said.",
        "Add them by hand if you need them. In the original recording they are at:",
        ", ".join(f"{_srt_time(line['start'])} - {_srt_time(line['end'])}" for line in lines),
        "Burned-in captions may still show these lines in full, including words you cut. Check the video before sharing.",
        "",
    ])


def _copy_segment(settings: Settings, source: Path, output: Path, start: float, duration: float) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([
        str(settings.ffmpeg_path),
        "-hide_banner",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(source),
        "-t",
        f"{duration:.3f}",
        "-map",
        "0",
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(output),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg clip export failed: {result.stderr.strip()}")


def _premiere_source_and_clips(job_dir: Path, manifest: dict[str, Any], clips: list[dict[str, float]]) -> tuple[Path, str, list[dict[str, float]]]:
    original = _original_source(manifest)
    if original and original.exists():
        return original, "original", clips
    fallback = preferred_video(job_dir)
    if fallback is None:
        raise RuntimeError("source media is missing and final.mp4/review.mp4 is not available")
    if damage_of(fallback):
        raise RuntimeError(RENDER_INVALID_MESSAGE)
    if shows_plan(fallback, {"clips": clips}) is False:
        raise RuntimeError(RENDER_OUTDATED_MESSAGE)
    duration = _duration_for_rendered(job_dir, fallback)
    if not math.isfinite(duration) or duration <= 0:
        duration = timeline_spans(clips)[-1].output_end
    return fallback, "rendered_fallback", [{"start": 0.0, "end": duration, "duration": duration, "keep": True}]


def _original_source(manifest: dict[str, Any]) -> Path | None:
    value = str(manifest.get("source_path") or "").strip()
    if not value:
        return None
    return Path(value)


def _duration_for_source(manifest: dict[str, Any], source: Path, clips: list[dict[str, float]]) -> float:
    original = _original_source(manifest)
    if original and source.resolve() == original.resolve():
        try:
            duration = float(manifest.get("duration_seconds") or 0)
        except (TypeError, ValueError, OverflowError):
            duration = 0.0
        if math.isfinite(duration) and duration > 0:
            return duration
    return max((clip["end"] for clip in clips), default=0.0)


def _duration_for_rendered(job_dir: Path, source: Path) -> float:
    for name in ["final_render_preview.json", "render_preview.json"]:
        preview = read_json_file(job_dir / name) or {}
        if str(preview.get("output_path") or "").lower() == str(source).lower():
            try:
                return sum(float(clip.get("duration") or 0.0) for clip in preview.get("clips", []))
            except (TypeError, ValueError):
                pass
    return 0.0


def _normalize_targets(targets: list[str] | None) -> list[str]:
    values = []
    for item in targets or TARGETS:
        value = str(item).strip().lower()
        if value not in TARGETS:
            raise RuntimeError(f"unsupported project export target: {value}")
        if value not in values:
            values.append(value)
    return values or list(TARGETS)


def _source_summary(job_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    source = _original_source(manifest)
    fallback = preferred_video(job_dir)
    return {
        "original_path": str(source) if source else "",
        "original_exists": bool(source and source.exists()),
        "rendered_fallback": str(fallback) if fallback and not damage_of(fallback) else "",
    }


def _copy_file(job_dir: Path, source: Path, target: Path, *, force: bool) -> dict[str, Any]:
    identity = _identity(source)
    if force or _identity(target) != identity:
        with _replaced(target) as partial:
            shutil.copy2(source, partial)
            if _identity(source) != identity:
                raise RuntimeError(f"{source.name} changed while it was copied. Export the project again.")
    return _entry(job_dir, target)


def _write_text(job_dir: Path, path: Path, text: str, *, force: bool) -> dict[str, Any]:
    try:
        same = path.read_text(encoding="utf-8") == text
    except (OSError, UnicodeDecodeError):
        same = False
    if force or not same:
        with _replaced(path) as partial:
            # Premiere's timeline has had Unix line ends on every system, the other files those of the system.
            partial.write_text(text, encoding="utf-8", newline="\n" if path.suffix == ".xml" else None)
    return _entry(job_dir, path)


def _target_dir(output_root: Path, name: str) -> Path:
    target_dir = output_root / name
    target_dir.mkdir(parents=True, exist_ok=True)
    for left_over in target_dir.glob(f"{_PARTIAL}*"):  # of an export that was stopped
        left_over.unlink()
    return target_dir


@contextmanager
def _replaced(path: Path) -> Iterator[Path]:
    """A name beside ``path`` to write to. The file is put in place when it is complete, and removed if that fails."""
    partial = path.with_name(f"{_PARTIAL}{path.name}")
    try:
        yield partial
        replace_file(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def _entry(job_dir: Path, path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "relative_path": str(path.relative_to(job_dir)).replace("\\", "/"),
        "size_bytes": stat.st_size,
        "modified_at": int(stat.st_mtime),
        "modified_at_ns": str(stat.st_mtime_ns),
    }


def _fps(manifest: dict[str, Any]) -> float:
    try:
        value = float(manifest.get("fps") or 30.0)
    except (TypeError, ValueError):
        return 30.0
    return value if math.isfinite(value) and value > 0 else 30.0


def _timebase(fps: float) -> tuple[int, bool]:
    ntsc_rates = {23.976: 24, 29.97: 30, 59.94: 60}
    for ntsc_fps, timebase in ntsc_rates.items():
        if abs(fps - ntsc_fps) < 0.005:
            return timebase, True
    return max(1, int(round(fps))), False


def _rate(parent: ET.Element, timebase: int, ntsc: bool) -> None:
    rate = ET.SubElement(parent, "rate")
    ET.SubElement(rate, "timebase").text = str(timebase)
    ET.SubElement(rate, "ntsc").text = "TRUE" if ntsc else "FALSE"


def _path_url(path: Path) -> str:
    try:
        return path.resolve().as_uri()
    except ValueError:
        return "file://localhost/" + str(path).replace("\\", "/")


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _manifest_dimension(manifest: dict[str, Any], key: str) -> int:
    direct = _positive_int(manifest.get(key))
    if direct:
        return direct
    for stream in manifest.get("streams", []):
        if isinstance(stream, dict) and stream.get("codec_type") == "video":
            value = _positive_int(stream.get(key))
            if value:
                return value
    return 0


def _srt_time(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    ms = milliseconds % 1000
    total_seconds = milliseconds // 1000
    sec = total_seconds % 60
    total_minutes = total_seconds // 60
    minute = total_minutes % 60
    hour = total_minutes // 60
    return f"{hour:02d}:{minute:02d}:{sec:02d},{ms:03d}"


def _premiere_readme(source: Path, source_mode: str) -> str:
    return "\n".join([
        "Premiere Pro import",
        "",
        "1. Open Premiere Pro.",
        "2. Use File > Import and select premiere_timeline.xml.",
        "3. If subtitles are needed, import premiere_subtitles.srt separately.",
        "",
        f"Source mode: {source_mode}",
        f"Media path: {source}",
        "",
        "If Premiere asks to relink media, choose the original video file.",
        "",
    ])


def _jianying_readme(*, include_clips: bool, clip_count: int) -> str:
    lines = [
        "Jianying / CapCut handoff package",
        "",
        "This folder is not a Jianying draft project. It contains stable media assets for manual import.",
        "",
        "Recommended import order:",
        "1. Import final.mp4 or review.mp4 as the main video.",
        "2. Import subtitles.srt as captions.",
        "3. Import cover_vertical.jpg or cover_landscape.jpg as the upload cover if available.",
        "4. Use metadata.json for title, description, tags, and cover text.",
    ]
    if include_clips:
        cap_note = f" Export is capped at {CLIP_EXPORT_LIMIT} clips." if clip_count >= CLIP_EXPORT_LIMIT else ""
        lines.extend(["", f"Clips exported: {clip_count}.{cap_note} You can import clips/*.mp4 for manual rearranging."])
    lines.append("")
    return "\n".join(lines)
