"""Map original clip intervals onto the edited timeline."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

Cue = tuple[float, float, dict[str, Any]]  # start and end in seconds, and the caption itself
CUE_NOTES = ("avg_probability", "word_count", "speaker")  # what is known of a caption besides its time and text


def _coerce_seconds(value: Any) -> float | None:
    """Return a finite number of seconds, or None if invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number * 1000):
        return None
    return number


def _to_ms(seconds: float) -> int:
    """Round seconds to integer milliseconds."""
    return int(round(seconds * 1000.0))


def _frac(seconds: float) -> Fraction:
    """Exact-enough rational view of a seconds value for frame math."""
    return Fraction(seconds).limit_denominator(1_000_000)


def _override_text(clip: dict[str, Any]) -> str:
    return str(clip.get("subtitle_text") or clip.get("transcript_text") or "").strip()


def _clip_bounds_ms(clip: dict[str, Any]) -> tuple[int, int] | None:
    start = _coerce_seconds(clip.get("start"))
    end = _coerce_seconds(clip.get("end"))
    if start is None or start < 0 or end is None:
        return None
    ms_start, ms_end = _to_ms(start), _to_ms(end)
    return (ms_start, ms_end) if ms_end > ms_start else None


@dataclass(frozen=True, slots=True)
class TimelineSpan:
    """One kept clip in both source and output clocks (seconds)."""

    source_start: float
    source_end: float
    output_start: float
    output_end: float
    override: bool = False
    override_text: str = ""


def kept_clips(cuts: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize kept clip ranges in their authored output order."""
    entries = cuts.get("clips")
    if not isinstance(entries, list):
        return []
    kept: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("keep", True):
            continue
        bounds = _clip_bounds_ms(entry)
        if bounds is None:
            continue
        ms_start, ms_end = bounds
        clip = dict(entry)
        clip["start"] = ms_start / 1000
        clip["end"] = ms_end / 1000
        clip["duration"] = (ms_end - ms_start) / 1000
        if clip.get("subtitle_override"):
            clip["subtitle_text"] = _override_text(clip)
        kept.append(clip)
    return kept


def timeline_spans(clips: Iterable[dict[str, Any]]) -> list[TimelineSpan]:
    """Lay kept clips end-to-end in output time with drift-free ms offsets."""
    spans: list[TimelineSpan] = []
    offset_ms = 0
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        bounds = _clip_bounds_ms(clip)
        if bounds is None:
            continue
        ms_start, ms_end = bounds
        duration_ms = ms_end - ms_start
        override = bool(clip.get("subtitle_override"))
        spans.append(
            TimelineSpan(
                source_start=ms_start / 1000,
                source_end=ms_end / 1000,
                output_start=offset_ms / 1000,
                output_end=(offset_ms + duration_ms) / 1000,
                override=override,
                override_text=_override_text(clip) if override else "",
            )
        )
        offset_ms += duration_ms
    return spans


def remap_segments(
    segments: Iterable[dict[str, Any]],
    clips: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project half-open cue overlaps onto every kept occurrence, in seconds."""
    return [item for _, _, item in map_cues(valid_cues(segments), timeline_spans(clips))]


def valid_cues(segments: Iterable[dict[str, Any]]) -> list[Cue]:
    """Return the captions that have text and a usable time range."""
    cues: list[Cue] = []
    for cue in segments:
        if not isinstance(cue, dict) or "text" not in cue:
            continue
        start = _coerce_seconds(cue.get("start"))
        end = _coerce_seconds(cue.get("end"))
        if start is None or end is None or end <= start:
            continue
        cues.append((start, end, cue))
    return cues


def map_cues(cues: list[Cue], spans: list[TimelineSpan]) -> Iterator[tuple[int, int | None, dict[str, Any]]]:
    """Yield (span index, cue index, caption in output time); a clip's own text has no cue index."""
    for span_index, span in enumerate(spans):
        out_base_ms = _to_ms(span.output_start)
        if span.override:
            if span.override_text:
                yield span_index, None, {
                    "start": span.output_start,
                    "end": span.output_end,
                    "text": span.override_text,
                }
            continue
        for cue_index, (cue_start, cue_end, cue) in enumerate(cues):
            src_start = max(span.source_start, cue_start)
            src_end = min(span.source_end, cue_end)
            if src_end <= src_start:
                continue
            out_start = out_base_ms + _to_ms(src_start - span.source_start)
            out_end = out_base_ms + _to_ms(src_end - span.source_start)
            if out_end <= out_start:
                continue
            item = {
                "start": out_start / 1000,
                "end": out_end / 1000,
                "text": cue["text"],
            }
            for key in CUE_NOTES:
                if key in cue:
                    item[key] = cue[key]
            yield span_index, cue_index, item


def frame_number(seconds: float, timebase: int, ntsc: bool) -> int:
    """Convert seconds to a zero-based FCP7 frame using the declared rate."""
    rate = Fraction(timebase * 1000, 1001) if ntsc else Fraction(timebase)
    return round(_frac(seconds) * rate)


def project_frame_spans(
    spans: Iterable[TimelineSpan],
    timebase: int,
    ntsc: bool = False,
    source_duration: float | None = None,
) -> list[tuple[int, int, int, int]]:
    """Project output/source seconds into FCP7 (start, end, in, out) frames."""
    def frames(seconds: float) -> int:
        return frame_number(seconds, timebase, ntsc)

    total_in = frames(source_duration) if source_duration is not None and source_duration > 0 else None
    projected: list[tuple[int, int, int, int]] = []
    cursor = 0
    for span in spans:
        start_frame = max(frames(span.output_start), cursor)
        end_frame = frames(span.output_end)
        if end_frame <= start_frame:
            end_frame = start_frame + 1
        length = end_frame - start_frame
        in_frame = max(0, frames(span.source_start))
        if total_in is not None and in_frame + length > total_in:
            in_frame = max(0, total_in - length)
        out_frame = in_frame + length
        projected.append((start_frame, end_frame, in_frame, out_frame))
        cursor = end_frame
    return projected
