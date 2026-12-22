from __future__ import annotations

import logging
import wave
from pathlib import Path
from typing import Any

from . import native_cuts
from .caption_text import as_written
from .config import Settings
from .cuts_version import (
    CutsVersionConflict,
    cut_replace_if_unchanged,
    read_cuts_file_version,
    read_cuts_snapshot,
    stamp_cuts_revision,
)
from .io_utils import read_json_file, write_json_atomic, write_text_atomic

logger = logging.getLogger(__name__)

# A sound no longer than this between two pauses is a click, not speech. Keep in step with cuts.rs.
CLICK_SECONDS = 0.12
# The sound track of a recording often stops a little before the picture. A longer rest may be shown without sound on purpose.
SOUNDLESS_REST_SECONDS = 0.6


def snap_to_silence_valley(audio_path: str, raw_time: float, is_start: bool, window_sec: float = .3) -> float:
    """Find a quiet 10ms RMS local minimum in directional, bounded PCM audio.

    Unsupported audio or no genuinely quiet valley leaves the boundary unchanged.
    Callers must additionally protect word/VAD intervals before accepting a snap.
    Only the nearby frames are read, never the full recording.
    """
    import math
    import struct

    if not math.isfinite(raw_time) or raw_time < 0 or not math.isfinite(window_sec) or not 0 <= window_sec <= 1:
        raise ValueError("Invalid acoustic boundary/search window.")
    try:
        with wave.open(str(audio_path), "rb") as source:
            rate, channels = source.getframerate(), source.getnchannels()
            if source.getsampwidth() != 2 or source.getcomptype() != "NONE":
                return raw_time
            duration = source.getnframes() / rate
            if raw_time > duration:
                return raw_time
            lo, hi = (max(0., raw_time - window_sec), raw_time) if is_start else (raw_time, min(duration, raw_time + window_sec))
            first = max(0, int((lo - .01) * rate))
            source.setpos(first)
            data = source.readframes(max(0, int((hi + .01) * rate) - first))
        samples = [sample[0] / 32768. for sample in struct.iter_unpack("<h", data)]
        # Square channels separately: mixing antiphase stereo before RMS can
        # manufacture false silence. A prefix sum makes each window O(1).
        energy = [0.]
        for i in range(0, len(samples), channels):
            energy.append(energy[-1] + sum(s * s for s in samples[i:i + channels]) / channels)
        radius = max(1, round(rate * .005))

        def rms(at: float) -> float:
            center = round(at * rate) - first
            left, right = max(0, center - radius), min(len(energy) - 1, center + radius)
            return math.sqrt(max(0., energy[right] - energy[left]) / (right - left)) if right > left else 1.

        times = [lo + i * .005 for i in range(int((hi - lo) / .005) + 1)] + [hi, raw_time]
        times = sorted(set(times))
        levels = [rms(at) for at in times]
        raw_level = rms(raw_time)
        valleys = [i for i, level in enumerate(levels)
                   if level <= .01 and (raw_level <= .01 or level <= raw_level * .5)
                   and (i == 0 or level <= levels[i - 1])
                   and (i == len(levels) - 1 or level <= levels[i + 1])]
        if valleys:
            best = min(valleys, key=lambda i: (levels[i], abs(times[i] - raw_time)))
            return round(times[best], 6)
    except (OSError, EOFError, wave.Error, struct.error):
        return raw_time
    return raw_time


def build_filter_complex_with_crossfade(
    clips: list[dict[str, float]], *, post_filters: list[str] | None = None, output_fps: int = 30,
) -> str:
    """15ms edge afades plus concat, NOT overlapping acrossfade.

    This keeps audio/video/subtitle durations identical. Plans use a shared
    frame grid; padding and explicit frame counts avoid concat accumulating
    one extra video frame (and thus silence) at each splice.
    """
    if not clips or output_fps <= 0:
        raise ValueError("Nonempty edit spans and a positive frame rate are required.")
    parts, inputs = [], []
    for i, clip in enumerate(clips):
        start, end = clip["start"], clip["end"]
        frames = round((end - start) * output_fps)
        if frames < 1:
            raise ValueError("Edit span is shorter than one frame.")
        duration = frames / output_fps
        fade = min(.015, duration / 2)
        parts.append(f"[0:v]trim=start={start:.9f}:end={end:.9f},setpts=PTS-STARTPTS,"
                     f"fps=fps={output_fps}:start_time=0,tpad=stop_mode=clone:stop_duration=1,"
                     f"trim=end_frame={frames},setpts=N/({output_fps}*TB)[v{i}]")
        parts.append(f"[0:a]atrim=start={start:.9f}:end={end:.9f},asetpts=PTS-STARTPTS,"
                     f"aresample=48000:async=1:first_pts=0,apad,atrim=duration={duration:.9f},"
                     f"afade=t=in:st=0:d={fade:.6f},afade=t=out:st={duration - fade:.9f}:d={fade:.6f}[a{i}]")
        inputs.append(f"[v{i}][a{i}]")
    parts.append(f"{''.join(inputs)}concat=n={len(clips)}:v=1:a=1[cv][outa]")
    parts.append(f"[cv]{','.join(post_filters or ['null'])}[outv]")
    return ";".join(parts)


def write_cuts_payload(job_dir: Path, payload: dict[str, Any]) -> None:
    """Persist the canonical cuts artifacts as one logical operation."""
    stamp_cuts_revision(payload)
    markdown = _render_markdown(payload)
    write_json_atomic(job_dir / "cuts.json", payload)
    write_text_atomic(job_dir / "cuts.md", markdown)


def generate_cuts(
    job_dir: Path,
    duration: float,
    *,
    force: bool = False,
    min_clip_seconds: float = 2.0,
    merge_gap_seconds: float = 1.5,
) -> dict[str, Any]:
    # The exact bytes found now are what this plan may replace. An empty or corrupt cuts.json is kept unless
    # the replan was explicitly forced (a stage rerun always is); a plain run must not overwrite it silently.
    base_file_version = read_cuts_file_version(job_dir)
    try:
        cached = read_cuts_snapshot(job_dir).cuts
    except ValueError as exc:
        if not force:
            raise ValueError(f"{exc}. Rerun cut planning to regenerate cuts.json.") from exc
        cached = None
    if cached is not None and (job_dir / "cuts.md").exists() and not force:
        return cached

    silence_payload = _read_json(job_dir / "silence.json")
    _extend_last_silence_over_soundless_rest(silence_payload, job_dir / "audio.wav", duration)
    freeze_payload = _read_json(job_dir / "freeze.json")
    scene_payload = _read_json(job_dir / "scene.json")
    transcript_payload = _read_json(job_dir / "transcript.json")

    settings = Settings.load()
    native_enabled = getattr(settings, "native_cuts_enabled", True)

    invalid_segments = build_invalid_segments(duration, silence_payload, freeze_payload, native_enabled=native_enabled)

    clips = None
    if native_enabled:
        try:
            clips = native_cuts.generate_and_stabilize_clips(
                duration, invalid_segments, silence_payload.get("min_gap_seconds", 0.35), min_clip_seconds, merge_gap_seconds
            )
        except Exception as e:
            logger.warning(f"Native clips generation failed: {e}. Falling back to Python.")
            clips = None

    if clips is None:
        clips = _clips_from_invalid_segments(
            duration,
            invalid_segments,
            silence_payload.get("min_gap_seconds", 0.35),
            min_clip_seconds=min_clip_seconds,
            merge_gap_seconds=merge_gap_seconds,
        )

    transcript_segments = _summarize_segments(transcript_payload)
    scenes = _summarize_scenes(scene_payload, duration)
    clips = _attach_scenes_to_clips(clips, scenes)

    scored_clips = None
    if native_enabled:
        try:
            scored_clips = native_cuts.attach_transcript_and_score(clips, transcript_segments)
        except Exception as e:
            logger.warning(f"Native scoring failed: {e}. Falling back to Python.")
            scored_clips = None

    if scored_clips is None:
        clips = _attach_transcript_to_clips(clips, transcript_segments)
        clips = _score_content_value(clips)
    else:
        clips = scored_clips
    clips = _with_written_text(clips, transcript_segments)  # after scoring, as for edited clips

    semantic_highlights = _semantic_highlights(job_dir)
    clips = _attach_semantic_highlights(clips, semantic_highlights)
    payload = {
        "status": "needs_review",
        "duration_seconds": duration,
        "source": _cut_source(invalid_segments),
        "invalid_segments": invalid_segments,
        "highlight_signals": {
            "scenes": scenes,
            "scene_count": len(scenes),
            "semantic_highlight_count": len(semantic_highlights),
        },
        "semantic_highlights": semantic_highlights,
        "content_scoring": {
            "method": "0.4*structure_score+0.6*semantic_score" if semantic_highlights else "speech_density+scene_density+duration_balance",
            "note": "Final scores rank clips for review; they do not auto-delete or reorder media.",
        },
        "clip_stabilization": {
            "min_clip_seconds": min_clip_seconds,
            "merge_gap_seconds": merge_gap_seconds,
            "note": "Adjacent kept clips separated by short gaps are merged to reduce jump cuts.",
        },
        "clips": clips,
        "transcript_segments": transcript_segments,
        "notes": [
            "Review clips before final rendering.",
            "This file is advisory only; no source media has been cut.",
            _invalid_note(invalid_segments),
            "Scene changes now contribute to content_score, but they do not remove media by themselves.",
        ],
    }
    try:
        # Replace only the bytes this plan started from; newer cuts written meanwhile (a save, a restore,
        # another plan) win. read_cuts_snapshot raises ValueError if those newer bytes are not valid cuts.
        with cut_replace_if_unchanged(job_dir, base_file_version):
            write_cuts_payload(job_dir, payload)
    except CutsVersionConflict:
        current = read_cuts_snapshot(job_dir).cuts
        if current is None:
            raise
        return current
    return payload


def update_cuts_from_editor(job_dir: Path, clips: list[dict[str, Any]]) -> dict[str, Any]:
    cuts_json = job_dir / "cuts.json"
    current = read_json_file(cuts_json)
    if not isinstance(current, dict):
        raise RuntimeError("cuts.json is missing or invalid")

    duration = float(current.get("duration_seconds") or 0.0)
    edited_clips = _validate_editor_clips(clips, duration)
    transcript_segments = current.get("transcript_segments") if isinstance(current.get("transcript_segments"), list) else []
    scenes = current.get("highlight_signals", {}).get("scenes", [])

    settings = Settings.load()
    native_enabled = getattr(settings, "native_cuts_enabled", True)

    edited_clips = _attach_scenes_to_clips(edited_clips, scenes if isinstance(scenes, list) else [])

    scored_clips = None
    if native_enabled:
        try:
            scored_clips = native_cuts.attach_transcript_and_score(edited_clips, transcript_segments)
        except Exception as e:
            logger.warning(f"Native editor scoring failed: {e}. Falling back to Python.")
            scored_clips = None

    if scored_clips is None:
        edited_clips = _attach_transcript_to_clips(edited_clips, transcript_segments)
        edited_clips = _score_content_value(edited_clips)
    else:
        edited_clips = scored_clips
    edited_clips = _with_written_text(edited_clips, transcript_segments)

    semantic_highlights = _semantic_highlights(job_dir, current)
    edited_clips = _attach_semantic_highlights(edited_clips, semantic_highlights)

    payload = dict(current)
    payload["status"] = "needs_review"
    payload["source"] = "manual_edit"
    payload["clips"] = edited_clips
    payload["semantic_highlights"] = semantic_highlights
    payload["content_scoring"] = {
        "method": "0.4*structure_score+0.6*semantic_score" if semantic_highlights else "speech_density+scene_density+duration_balance",
        "note": "Final scores rank clips for review; they do not auto-delete or reorder media.",
    }
    # Earlier versions named freeze detection in every plan, also where it had no part in the cuts.
    invalid_segments = payload.get("invalid_segments")
    known = [item for item in invalid_segments if isinstance(item, dict)] if isinstance(invalid_segments, list) else []
    notes = [_invalid_note(known) if note == _EARLIER_INVALID_NOTE else note for note in payload.get("notes", []) if isinstance(note, str)]
    if "Clips were edited in the Web UI." not in notes:
        notes.append("Clips were edited in the Web UI.")
    payload["notes"] = notes
    (job_dir / "clip_refinement.json").unlink(missing_ok=True)
    payload.pop("refinement", None)
    write_cuts_payload(job_dir, payload)
    return payload


def _validate_editor_clips(clips: list[dict[str, Any]], duration: float) -> list[dict[str, Any]]:
    if not isinstance(clips, list) or not clips:
        raise RuntimeError("clips must be a non-empty list")
    normalized = []
    for index, clip in enumerate(clips, start=1):
        if not isinstance(clip, dict):
            raise RuntimeError(f"clip {index} is invalid")
        try:
            start = round(max(0.0, float(clip["start"])), 3)
            end = round(float(clip["end"]), 3)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"clip {index} start/end is invalid") from exc
        if duration > 0:
            end = min(duration, end)
        if end <= start:
            raise RuntimeError(f"clip {index} end must be greater than start")
        normalized.append({
            "start": start,
            "end": end,
            "duration": round(end - start, 3),
            "keep": bool(clip.get("keep", True)),
            "reason": str(clip.get("reason") or "manual edit"),
            **_editor_subtitle_override(clip),
        })
    return normalized


def _editor_subtitle_override(clip: dict[str, Any]) -> dict[str, Any]:
    if not clip.get("subtitle_override"):
        return {}
    text = str(clip.get("subtitle_text") or clip.get("transcript_text") or "").strip()
    return {
        "subtitle_override": True,
        "subtitle_text": text,
        "transcript_text": _truncate_text(text, 160),
    }


def _read_json(path: Path) -> dict[str, Any]:
    return read_json_file(path) or {}


def _extend_last_silence_over_soundless_rest(silence_payload: dict[str, Any], audio_path: Path, duration: float) -> None:
    """Let a pause that lasts to the end of the sound track also cover the short rest of the picture. Silence detection
    only sees the sound track, so that rest would be a sound after the pause: a short word to keep."""
    try:
        last = silence_payload["silences"][-1]
        pause_end = float(last["end"])
        with wave.open(str(audio_path), "rb") as track:
            sound_end = track.getnframes() / track.getframerate()
    except (OSError, EOFError, wave.Error, LookupError, TypeError, ValueError):
        return
    if round(sound_end - pause_end, 3) <= CLICK_SECONDS and 0 < round(duration - sound_end, 3) <= SOUNDLESS_REST_SECONDS:
        last["end"] = duration


def build_invalid_segments(duration: float, silence_payload: dict[str, Any], freeze_payload: dict[str, Any], native_enabled: bool = False) -> list[dict[str, Any]]:
    if native_enabled:
        try:
            return native_cuts.merge_invalid_ranges(
                duration,
                silence_payload.get("silences", []),
                freeze_payload.get("freezes", [])
            )
        except Exception as e:
            logger.warning(f"Native invalid segments merge failed: {e}. Falling back to Python.")

    silences = _valid_ranges(silence_payload.get("silences", []), duration)
    freezes = _valid_ranges(freeze_payload.get("freezes", []), duration)
    if silences and freezes:
        return _merge_ranges(_intersect_ranges(silences, freezes), "silence+freeze")
    if silences:
        return _merge_ranges(silences, "silence")
    return []


def _valid_ranges(ranges: list[dict[str, Any]], duration: float) -> list[dict[str, float]]:
    valid = []
    for item in ranges:
        try:
            start = max(0.0, float(item["start"]))
            end = min(duration, float(item["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if end <= start:
            continue
        valid.append({"start": round(start, 3), "end": round(end, 3), "duration": round(end - start, 3)})
    return sorted(valid, key=lambda item: item["start"])


def _intersect_ranges(left: list[dict[str, float]], right: list[dict[str, float]]) -> list[dict[str, float]]:
    intersections = []
    left_index = 0
    right_index = 0
    while left_index < len(left) and right_index < len(right):
        left_item = left[left_index]
        right_item = right[right_index]
        start = max(left_item["start"], right_item["start"])
        end = min(left_item["end"], right_item["end"])
        if end > start:
            intersections.append({"start": round(start, 3), "end": round(end, 3), "duration": round(end - start, 3)})
        if left_item["end"] < right_item["end"]:
            left_index += 1
        else:
            right_index += 1
    return intersections


def _merge_ranges(ranges: list[dict[str, float]], reason: str, *, gap_seconds: float = CLICK_SECONDS, min_duration: float = 0.35) -> list[dict[str, Any]]:
    if not ranges:
        return []
    merged = []
    current = dict(ranges[0])
    for item in ranges[1:]:
        if item["start"] <= current["end"] + gap_seconds:
            current["end"] = max(current["end"], item["end"])
            current["duration"] = round(current["end"] - current["start"], 3)
            continue
        if current["duration"] >= min_duration:
            merged.append(_invalid_segment(current["start"], current["end"], reason))
        current = dict(item)
    if current["duration"] >= min_duration:
        merged.append(_invalid_segment(current["start"], current["end"], reason))
    return merged


def _invalid_segment(start: float, end: float, reason: str) -> dict[str, Any]:
    return {
        "start": round(start, 3),
        "end": round(end, 3),
        "duration": round(max(0.0, end - start), 3),
        "drop": True,
        "reason": reason,
    }


def _clips_from_invalid_segments(
    duration: float,
    invalid_segments: list[dict[str, Any]],
    min_gap: float,
    *,
    min_clip_seconds: float,
    merge_gap_seconds: float,
) -> list[dict[str, Any]]:
    if duration <= 0:
        return []
    if not invalid_segments:
        return [{"start": 0.0, "end": round(duration, 3), "duration": round(duration, 3), "keep": True, "reason": "full media"}]
    # Plan on the sounds exactly as detected, then widen every kept clip by half of min_gap into the pauses next to
    # it. A cut therefore always lies inside its pause and leaves min_gap of it; it never reaches into the sound.
    room = round(max(0.0, min_gap) / 2, 3)
    clips: list[dict[str, Any]] = []
    cursor = 0.0
    for segment in invalid_segments:
        start = max(0.0, float(segment.get("start", 0.0)))
        if start > cursor:
            clips.append(_clip(cursor, start, f"before {segment.get('reason', 'invalid segment')}"))
        cursor = min(duration, float(segment.get("end", start)))
    if cursor < duration:
        clips.append(_clip(cursor, duration, "tail"))
    # _merge_ranges already bridged clicks between two pauses; this drops one at the very start or end of the media.
    clips = [clip for clip in clips if clip["duration"] > CLICK_SECONDS]
    clips = _stabilize_keep_clips(
        clips, min_clip_seconds=min_clip_seconds, merge_gap_seconds=merge_gap_seconds, min_gap=2 * room
    )
    for clip in clips:
        clip["start"] = round(max(0.0, clip["start"] - room), 3)
        clip["end"] = round(min(duration, clip["end"] + room), 3)
        clip["duration"] = round(clip["end"] - clip["start"], 3)
    return clips


def _stabilize_keep_clips(
    clips: list[dict[str, Any]], *, min_clip_seconds: float, merge_gap_seconds: float, min_gap: float
) -> list[dict[str, Any]]:
    if len(clips) <= 1:
        return clips
    # Both limits are compared with a pause plus min_gap, so "join closer than 1.5 s" with a min_gap of 0.35 s joins
    # pauses up to 1.15 s. A pause that is no longer than min_gap is never cut.
    merge_gap = max(round(merge_gap_seconds - min_gap, 3), min_gap)
    # A short clip may keep a longer pause to reach min_clip_seconds, but at most half of that length may be pause.
    # With every preset that is no more than merge_gap, so the pauses beside a short word are shortened like any other.
    absorb_gap = round(max(merge_gap_seconds, min_clip_seconds / 2) - min_gap, 3)
    merged = _merge_clips_across_short_gaps(clips, merge_gap)
    merged = _absorb_short_clips(merged, min_clip_seconds, max_gap=absorb_gap)
    return _merge_clips_across_short_gaps(merged, merge_gap)


def _merge_clips_across_short_gaps(clips: list[dict[str, Any]], merge_gap_seconds: float) -> list[dict[str, Any]]:
    if not clips:
        return []
    merged = [dict(clips[0])]
    for clip in clips[1:]:
        current = dict(clip)
        previous = merged[-1]
        gap = round(max(0.0, float(current["start"]) - float(previous["end"])), 3)
        if gap <= merge_gap_seconds:
            previous["end"] = current["end"]
            previous["duration"] = round(float(previous["end"]) - float(previous["start"]), 3)
            previous["reason"] = _join_reasons(previous.get("reason"), current.get("reason"), f"merged gap {gap:.2f}s")
            continue
        merged.append(current)
    return merged


def _absorb_short_clips(clips: list[dict[str, Any]], min_clip_seconds: float, max_gap: float) -> list[dict[str, Any]]:
    if len(clips) <= 1:
        return clips
    result: list[dict[str, Any]] = []
    index = 0
    while index < len(clips):
        current = dict(clips[index])
        if float(current["duration"]) >= min_clip_seconds:
            result.append(current)
            index += 1
            continue
        left = result[-1] if result else None
        right = dict(clips[index + 1]) if index + 1 < len(clips) else None
        left_gap = round(float(current["start"]) - float(left["end"]), 3) if left else float("inf")
        right_gap = round(float(right["start"]) - float(current["end"]), 3) if right else float("inf")
        if left and (left_gap <= right_gap or not right) and left_gap <= max_gap:
            left["end"] = current["end"]
            left["duration"] = round(float(left["end"]) - float(left["start"]), 3)
            left["reason"] = _join_reasons(left.get("reason"), current.get("reason"), "absorbed short clip")
            index += 1
            continue
        if right and right_gap <= max_gap:
            right["start"] = current["start"]
            right["duration"] = round(float(right["end"]) - float(right["start"]), 3)
            right["reason"] = _join_reasons(current.get("reason"), right.get("reason"), "absorbed short clip")
            clips[index + 1] = right
            index += 1
            continue
        result.append(current)
        index += 1
    return result


def _join_reasons(*parts: Any) -> str:
    values = []
    for part in parts:
        value = str(part or "").strip()
        if value and value not in values:
            values.append(value)
    return " / ".join(values) if values else "merged clip"


_EARLIER_INVALID_NOTE = "When silence.json and freeze.json both exist, only overlapping silent and static spans are treated as invalid."


def _uses_freezes(invalid_segments: list[dict[str, Any]]) -> bool:
    """Whether static spans had a part in the cuts. A freeze.json without any leaves the silent spans as they are."""
    return any(segment.get("reason") == "silence+freeze" for segment in invalid_segments)


def _cut_source(invalid_segments: list[dict[str, Any]]) -> str:
    if not invalid_segments:
        return "full_media"
    return "silence+freeze" if _uses_freezes(invalid_segments) else "silence.json"


def _invalid_note(invalid_segments: list[dict[str, Any]]) -> str:
    if not invalid_segments:
        return "The silence and freeze results give no span to treat as invalid."
    if _uses_freezes(invalid_segments):
        return "Freeze detection found static spans, so only silent spans that are also static are treated as invalid."
    return "Silent spans are treated as invalid. There were no static spans from freeze detection to compare them with."


def _clip(start: float, end: float, reason: str) -> dict[str, Any]:
    return {
        "start": round(start, 3),
        "end": round(end, 3),
        "duration": round(max(0.0, end - start), 3),
        "keep": True,
        "reason": reason,
    }


def _summarize_segments(transcript_payload: dict[str, Any]) -> list[dict[str, Any]]:
    segments = transcript_payload.get("segments")
    if not isinstance(segments, list):
        return []
    summarized = []
    for segment in segments[:200]:
        if not isinstance(segment, dict):
            continue
        words = segment.get("words") if isinstance(segment.get("words"), list) else []
        summarized.append({
            "start": segment.get("start"),
            "end": segment.get("end"),
            "text": _truncate_text(str(segment.get("text", "")).strip(), 4096),
            "words": summarize_words(words),
        })
    return summarized


def summarize_words(words: list[Any]) -> list[dict[str, Any]]:
    summarized: list[dict[str, Any]] = []
    for word in words[:200]:
        if not isinstance(word, dict):
            continue
        summarized.append({
            "start": word.get("start"),
            "end": word.get("end"),
            "word": _truncate_text(str(word.get("word", "")).strip(), 128),
        })
    return summarized


def _attach_transcript_to_clips(clips: list[dict[str, Any]], transcript_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = []
    for clip in clips:
        overlapping = _segments_for_clip(clip, transcript_segments)
        text = _clip_text_from_segments(clip, overlapping)
        value = dict(clip)
        if value.get("subtitle_override"):
            value["subtitle_text"] = str(value.get("subtitle_text") or value.get("transcript_text") or "").strip()
            value["transcript_text"] = _truncate_text(value["subtitle_text"], 160)
        else:
            value["transcript_text"] = _truncate_text(text, 160)
        value["transcript_segments"] = overlapping[:20]
        enriched.append(value)
    return enriched


def _with_written_text(clips: list[dict[str, Any]], transcript_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give clips the words they play as the transcript writes them, with its spaces, and none of those cut out."""
    written = []
    for segment in transcript_segments:
        raw = segment.get("words") if isinstance(segment, dict) else None
        words = [word for word in raw if isinstance(word, dict)] if isinstance(raw, list) else []
        texts = as_written(str(segment.get("text") or ""), [str(word.get("word") or "").strip() for word in words]) if words else None
        written.append([{**word, "word": text} for word, text in zip(words, texts, strict=True)] if texts else None)
    if not any(written):
        return clips

    result = []
    for clip in clips:
        if not clip.get("subtitle_override"):
            parts = []
            for segment, words in zip(transcript_segments, written, strict=True):
                if not _segments_for_clip(clip, [segment]):
                    continue
                if words:
                    parts.append("".join(word["word"] for word in words if _segments_for_clip(clip, [word])).strip())
                else:
                    parts.append(_clip_text_from_segments(clip, [segment]))
            clip = {**clip, "transcript_text": _truncate_text(" ".join(part for part in parts if part), 160)}
        result.append(clip)
    return result


def _clip_text_from_segments(clip: dict[str, Any], segments: list[dict[str, Any]]) -> str:
    try:
        clip_start = float(clip["start"])
        clip_end = float(clip["end"])
    except (KeyError, TypeError, ValueError):
        return ""
    parts = []
    for segment in segments:
        words = segment.get("words")
        if isinstance(words, list) and words:
            selected = []
            for word in words:
                if not isinstance(word, dict):
                    continue
                try:
                    start = float(word["start"])
                    end = float(word["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                if end <= clip_start or start >= clip_end:
                    continue
                selected.append(str(word.get("word", "")).strip())
            if selected:
                parts.append("".join(selected))
                continue
        if segment.get("text"):
            parts.append(str(segment["text"]).strip())
    return " ".join(part for part in parts if part).strip()


def _summarize_scenes(scene_payload: dict[str, Any], duration: float) -> list[dict[str, Any]]:
    scenes = []
    for scene in scene_payload.get("scenes", []):
        try:
            time_value = float(scene["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if time_value < 0 or time_value > duration:
            continue
        scenes.append({"time": round(time_value, 3), "reason": str(scene.get("reason", "scene_change"))})
    return sorted(scenes, key=lambda scene: scene["time"])


def _attach_scenes_to_clips(clips: list[dict[str, Any]], scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = []
    for clip in clips:
        matches = _scenes_for_clip(clip, scenes)
        value = dict(clip)
        value["scene_count"] = len(matches)
        value["scene_times"] = [scene["time"] for scene in matches]
        enriched.append(value)
    return enriched


def _score_content_value(clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scored = []
    for clip in clips:
        value = dict(clip)
        duration = max(0.001, float(value.get("duration") or 0.001))
        text = str(value.get("transcript_text") or "")
        scene_count = int(value.get("scene_count") or 0)
        speech_density = min(1.0, len(text) / max(28.0, duration * 7.0))
        scene_density = min(1.0, scene_count / max(1.0, duration / 18.0))
        duration_balance = 1.0 if 8 <= duration <= 75 else 0.55 if 4 <= duration <= 120 else 0.25
        score = round((speech_density * 0.55 + scene_density * 0.3 + duration_balance * 0.15) * 100, 1)
        value["content_score"] = score
        value["content_signals"] = {
            "speech_density": round(speech_density, 3),
            "scene_density": round(scene_density, 3),
            "duration_balance": round(duration_balance, 3),
        }
        value["recommendation"] = "strong_keep" if score >= 70 else "review" if score >= 42 else "trim_candidate"
        scored.append(value)
    ranked = sorted(scored, key=lambda item: float(item.get("content_score") or 0), reverse=True)
    ranks = {id(item): index for index, item in enumerate(ranked, start=1)}
    for item in scored:
        item["content_rank"] = ranks[id(item)]
    return scored


def _semantic_highlights(job_dir: Path, current: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    payload = read_json_file(job_dir / "highlights.json")
    if not isinstance(payload, dict) and isinstance(current, dict):
        existing = current.get("semantic_highlights")
        return [dict(item) for item in existing if isinstance(item, dict)] if isinstance(existing, list) else []
    items = payload.get("highlights") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    highlights: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            start = round(max(0.0, float(item.get("start"))), 3)
            end = round(max(start, float(item.get("end"))), 3)
            score = round(max(0.0, min(100.0, float(item.get("score") or 0.0))), 1)
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        highlights.append({
            "start": start,
            "end": end,
            "score": score,
            "reason": str(item.get("reason") or "").strip(),
            "recommended_use": str(item.get("recommended_use") or "").strip(),
        })
    return sorted(highlights, key=lambda item: item["start"])


def _attach_semantic_highlights(clips: list[dict[str, Any]], highlights: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = []
    for clip in clips:
        value = dict(clip)
        matches = _semantic_matches_for_clip(value, highlights)
        semantic_score = max((float(item.get("score") or 0.0) for item in matches), default=0.0)
        structure_score = float(value.get("content_score") or 0.0)
        value["semantic_score"] = round(semantic_score, 1)
        value["semantic_reasons"] = [str(item.get("reason") or "").strip() for item in matches if str(item.get("reason") or "").strip()][:3]
        value["semantic_recommended_use"] = [str(item.get("recommended_use") or "").strip() for item in matches if str(item.get("recommended_use") or "").strip()][:3]
        value["final_score"] = round(structure_score * 0.4 + semantic_score * 0.6, 1) if highlights else round(structure_score, 1)
        value["recommendation"] = "strong_keep" if value["final_score"] >= 70 else "review" if value["final_score"] >= 42 else "trim_candidate"
        enriched.append(value)
    ranked = sorted(enriched, key=lambda item: float(item.get("final_score") or 0), reverse=True)
    ranks = {id(item): index for index, item in enumerate(ranked, start=1)}
    for item in enriched:
        item["final_rank"] = ranks[id(item)]
    return enriched


def _semantic_matches_for_clip(clip: dict[str, Any], highlights: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        start = float(clip.get("start") or 0.0)
        end = float(clip.get("end") or 0.0)
    except (TypeError, ValueError):
        return []
    matches = []
    for item in highlights:
        try:
            item_start = float(item.get("start") or 0.0)
            item_end = float(item.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        if item_start < end and item_end > start:
            matches.append(item)
    return sorted(matches, key=lambda item: float(item.get("score") or 0.0), reverse=True)


def _scenes_for_clip(clip: dict[str, Any], scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        clip_start = float(clip["start"])
        clip_end = float(clip["end"])
    except (KeyError, TypeError, ValueError):
        return []
    return [scene for scene in scenes if clip_start <= float(scene["time"]) < clip_end]


def _segments_for_clip(clip: dict[str, Any], transcript_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        clip_start = float(clip["start"])
        clip_end = float(clip["end"])
    except (KeyError, TypeError, ValueError):
        return []
    matches = []
    for segment in transcript_segments:
        try:
            start = float(segment["start"])
            end = float(segment["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end <= clip_start or start >= clip_end:
            continue
        matches.append(segment)
    return matches


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return "." * max(0, limit)
    return text[: limit - 3].rstrip() + "..."


def _render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Cut Review",
        "",
        f"- Source: {payload['source']}",
        f"- Duration: {payload['duration_seconds']:.2f}s",
        f"- Invalid segment count: {len(payload['invalid_segments'])}",
        f"- Scene change count: {payload['highlight_signals']['scene_count']}",
        f"- Clip count: {len(payload['clips'])}",
        f"- Content scoring: {payload.get('content_scoring', {}).get('method', 'n/a')}",
        "",
        "## Highlight Signals",
        "",
        "| # | Time | Reason |",
        "|---|---:|---|",
    ]
    for index, scene in enumerate(payload["highlight_signals"]["scenes"], start=1):
        lines.append(f"| {index} | {scene['time']:.3f} | {scene['reason']} |")
    lines.extend([
        "",
        "## Invalid Segments",
        "",
        "| # | Start | End | Duration | Reason |",
        "|---|---:|---:|---:|---|",
    ])
    for index, segment in enumerate(payload["invalid_segments"], start=1):
        lines.append(f"| {index} | {segment['start']:.3f} | {segment['end']:.3f} | {segment['duration']:.3f} | {segment['reason']} |")
    lines.extend([
        "",
        "## Suggested Clips",
        "",
        "| # | Start | End | Duration | Final | Structure | Semantic | Rank | Scenes | Recommendation | Reason | Content |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|",
    ])
    for index, clip in enumerate(payload["clips"], start=1):
        lines.append(
            f"| {index} | {clip['start']:.3f} | {clip['end']:.3f} | {clip['duration']:.3f} | "
            f"{clip.get('final_score', clip.get('content_score', 0)):.1f} | {clip.get('content_score', 0):.1f} | "
            f"{clip.get('semantic_score', 0):.1f} | {clip.get('final_rank', clip.get('content_rank', ''))} | {clip.get('scene_count', 0)} | "
            f"{clip.get('recommendation', '')} | {clip['reason']} | {_markdown_cell(clip.get('transcript_text', ''))} |"
        )
    lines.extend(["", "## Notes", ""])
    lines.extend(f"- {note}" for note in payload["notes"])
    return "\n".join(lines) + "\n"


def _markdown_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()
