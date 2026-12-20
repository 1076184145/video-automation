"""Captions on the edited timeline, without losing the short words that were kept.

Two things take the caption of a short word away although the word is heard. Speech recognisers often time it late,
partly or wholly in the pause after it: the edit cuts that pause and leaves the caption a fraction of its time, or none.
And they often time it shorter than the minimum duration in the first place, like noise: "Go." at 0.2 s. The first
concerns every cue that was long enough, the second only words the recogniser was sure of (``is_confident_speech``);
noise, sound markers and unsure words stay out. ``remap_captions`` gives such a caption time inside the clip that still
contains the word:

1. Find the sound the cue belongs to: the sound under the cue or, if there is none, the short sound beside the pause
   the cue was timed in, provided no other cue captions it.
2. Only if at least half of that sound was kept, show the cue with its sound, for about its original duration. It grows
   into free time next to the word and never across a cut, over another caption or past the end of the video.
3. Without enough free time, the caption next to it gives up only what is missing to the minimum duration, and only
   what it can spare itself. If that is not enough either, a cue the cut made short is shown for the time there is
   (``FLASH_MS``), and one that always was short is added to the text of the caption it touches. With no other caption
   in its clip it has the whole clip.

A cue whose sound was cut out stays out.
"""

from __future__ import annotations

import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .clip_evaluator import excluded_windows_from_payload
from .speech_evidence import is_confident_speech
from .timeline_mapping import Cue, TimelineSpan, map_cues, timeline_spans, valid_cues

Range = tuple[int, int]  # milliseconds

TIMING_NOISE_MS = 50  # less sound than this under a cue does not tell whose sound it is
REACH_MS = 1500  # how far from its sound a short word may have been timed (Whisper: rarely 0.2-0.4 s, once 1.3 s)
FLASH_MS = 100  # a caption that could only be shown for less than this is left out


@dataclass(slots=True, eq=False)
class _Caption:
    start: int  # output clock, milliseconds
    end: int
    item: dict[str, Any]
    cut_at_end: bool = False  # the cut that took its time is behind it


def pauses_of(cuts: dict[str, Any]) -> list[Range]:
    """Return the pauses the planner detected, in milliseconds."""
    return [(_ms(window.start), _ms(window.end)) for window in excluded_windows_from_payload(cuts)]


def remap_captions(
    segments: Iterable[dict[str, Any]],
    clips: Iterable[dict[str, Any]],
    pauses: list[Range],
    *,
    min_duration: float = 0.0,
    video_end: float | None = None,
    is_shown: Callable[[dict[str, Any]], bool] = lambda cue: True,
) -> list[dict[str, Any]]:
    """Like ``remap_segments``, but keep a cue when its word was kept and only its time was cut or was short.

    ``is_shown`` says whether a cue would be displayed as it is. Cues below ``min_duration`` that cannot be restored are
    left out. A restored cue carries ``cue_seconds``, its duration before the edit, for filters that depend on it, and
    ``short_speech`` if that was below ``min_duration``. No caption grows past ``video_end``.
    """
    spans = timeline_spans(clips)
    cues = valid_cues(segments)
    minimum = max(0, _ms(min_duration))
    placed: list[list[_Caption]] = [[] for _ in spans]
    shown_in: list[list[int]] = [[] for _ in cues]
    for span_index, cue_index, item in map_cues(cues, spans):
        caption = _Caption(_ms(item["start"]), _ms(item["end"]), item)
        if cue_index is None:
            placed[span_index].append(caption)
        elif caption.end - caption.start >= minimum:
            placed[span_index].append(caption)
            shown_in[cue_index].append(span_index)

    for span_index, captions in enumerate(_restorable(cues, spans, pauses, shown_in, minimum, is_shown)):
        if not captions:
            continue
        first, last = _ms(spans[span_index].output_start), _ms(spans[span_index].output_end)
        if video_end is not None:
            last = min(last, _ms(video_end))
        visible = [caption for caption in placed[span_index] if is_shown(caption.item)]
        dropped: list[_Caption] = []
        for caption in captions:
            others = visible + [other for other in captions if other is not caption and other not in dropped]
            (placed[span_index] if _make_room(caption, others, first, last, minimum) else dropped).append(caption)
        placed[span_index].sort(key=lambda caption: caption.start)
    return [
        {**caption.item, "start": caption.start / 1000, "end": caption.end / 1000}
        for captions in placed
        for caption in captions
    ]


def _restorable(
    cues: list[Cue],
    spans: list[TimelineSpan],
    pauses: list[Range],
    shown_in: list[list[int]],
    minimum: int,
    is_shown: Callable[[dict[str, Any]], bool],
) -> list[list[_Caption]]:
    """For every span, the captions to restore, at the time of their sound."""
    result: list[list[_Caption]] = [[] for _ in spans]
    bounds = [(_ms(span.source_start), _ms(span.source_end)) for span in spans]
    short = [
        _ms(end) - _ms(start) < minimum
        and is_confident_speech(str(cue["text"]), cue.get("avg_probability", cue.get("source_probability")))
        for start, end, cue in cues
    ]
    for index, sound in enumerate(_sounds_of_cues(cues, pauses, max((end for _, end in bounds), default=0), short, minimum)):
        start, end, cue = _ms(cues[index][0]), _ms(cues[index][1]), cues[index][2]
        if not sound or (end - start < minimum and not short[index]):
            continue
        shown = list(shown_in[index])
        for span_index, (span_start, span_end) in enumerate(bounds):
            if span_end <= sound[0][0] or sound[-1][1] <= span_start:
                continue
            if spans[span_index].override or span_index in shown_in[index]:
                continue
            kept = [(max(a, span_start), min(b, span_end)) for a, b in sound if min(b, span_end) > max(a, span_start)]
            if not kept or 2 * _total(kept) < _total(sound):
                continue
            item = {"text": cue["text"], "cue_seconds": (end - start) / 1000, "short_speech": short[index]}
            item.update({key: cue[key] for key in ("avg_probability", "word_count") if key in cue})
            # Shown with another part of the recording (a sentence across a cut) is shown; a repeated clip is not.
            if any(_overlap((kept[0][0], kept[-1][1]), bounds[other]) == 0 for other in shown):
                continue
            if not is_shown({**item, "start": start / 1000, "end": end / 1000}):
                continue
            shown.append(span_index)
            offset = _ms(spans[span_index].output_start) - span_start
            result[span_index].append(_Caption(
                max(span_start, min(kept[0][0], start)) + offset,
                min(span_end, max(kept[-1][1], end)) + offset,
                item,
                cut_at_end=end > span_end,
            ))
    return result


def _sounds_of_cues(
    cues: list[Cue], pauses: list[Range], media_end: int, short: list[bool], minimum: int
) -> list[list[Range]]:
    """Return the sound each cue belongs to; nothing if that cannot be told."""
    sounds: list[Range] = []
    cursor = 0
    for start, end in pauses:
        if start > cursor:
            sounds.append((cursor, start))
        cursor = max(cursor, end)
    if media_end > cursor:
        sounds.append((cursor, media_end))
    starts = [start for start, _ in sounds]

    under: list[list[Range]] = []
    captioned_by: list[list[int]] = [[] for _ in sounds]
    for index, (start_seconds, end_seconds, _) in enumerate(cues):
        start, end = _ms(start_seconds), _ms(end_seconds)
        parts = []
        for position in range(max(0, bisect_right(starts, start) - 1), bisect_right(starts, end)):
            part = (max(start, sounds[position][0]), min(end, sounds[position][1]))
            if part[1] > part[0]:
                parts.append(part)
            if part[1] - part[0] >= TIMING_NOISE_MS:
                captioned_by[position].append(index)
        under.append(parts if _total(parts) >= TIMING_NOISE_MS else [])

    def may_be(index: int, position: int) -> bool:
        """Whether the cue can be this whole sound; a short word is timed shorter than it is heard."""
        length = _ms(cues[index][1]) - _ms(cues[index][0])
        return sounds[position][1] - sounds[position][0] <= 2 * (max(length, minimum) if short[index] else length)

    for position, indexes in enumerate(captioned_by):
        if len(indexes) == 1 and short[indexes[0]] and len(under[indexes[0]]) == 1 and may_be(indexes[0], position):
            under[indexes[0]] = [sounds[position]]

    # A cue without sound of its own gets the nearest short sound that has no caption; one sound goes to one cue.
    nearest: dict[int, tuple[int, int]] = {}
    for index, (start_seconds, end_seconds, _) in enumerate(cues):
        start, end = _ms(start_seconds), _ms(end_seconds)
        if under[index]:
            continue
        after = bisect_right(starts, (start + end) // 2)
        choices = [
            (max(0, start - sounds[position][1], sounds[position][0] - end), position)
            for position in (after - 1, after)
            if 0 <= position < len(sounds) and not captioned_by[position] and may_be(index, position)
        ]
        if choices and min(choices)[0] <= REACH_MS:
            distance, position = min(choices)
            nearest[position] = min(nearest.get(position, (distance, index)), (distance, index))
    for position, (_, index) in nearest.items():
        under[index] = [sounds[position]]
    return under


def _make_room(caption: _Caption, others: list[_Caption], first: int, last: int, minimum: int) -> bool:
    """Give a restored caption readable time between its neighbours; ``False`` if it gets no time of its own."""
    middle = caption.start + caption.end
    before = max((other for other in others if other.start + other.end < middle), key=lambda other: other.end, default=None)
    after = min((other for other in others if other.start + other.end >= middle), key=lambda other: other.start, default=None)
    left = max(first, before.end) if before else first
    right = min(last, after.start) if after else last
    start, end = max(caption.start, left), min(caption.end, right)
    joins = caption.item["short_speech"] and (before or after)
    if end <= start:
        if joins:
            _join(caption, before, after, caption.start, caption.start)
        return False

    wanted = max(minimum, _ms(caption.item["cue_seconds"]))
    for side in ("left", "right") if caption.cut_at_end else ("right", "left"):
        if side == "left":
            start = max(left, min(start, _floor(end - wanted)))
        else:
            end = min(right, max(end, _ceil(start + wanted)))
    free = start, end
    if end - start < minimum and before and before.end == start:
        start = min(start, max(_floor(end - minimum), before.start + minimum))
    if end - start < minimum and after and after.start == end:
        end = max(end, min(_ceil(start + minimum), after.end - minimum))
    if end - start < minimum and joins:
        _join(caption, before, after, *free)
        return False
    if end - start < FLASH_MS:
        return False
    if before:
        before.end = min(before.end, start)
    if after:
        after.start = max(after.start, end)
    caption.start, caption.end = start, end
    return True


def _join(caption: _Caption, before: _Caption | None, after: _Caption | None, start: int, end: int) -> None:
    """Add a word without readable time of its own to the nearest caption, which is then shown from or to ``start``-``end``."""
    if after is None or (before is not None and caption.start - before.end <= after.start - caption.end):
        assert before is not None
        before.item["text"] = _joined(str(before.item["text"]), str(caption.item["text"]))
        before.end = max(before.end, end)
        target = before
    else:
        after.item["text"] = _joined(str(caption.item["text"]), str(after.item["text"]))
        after.start = min(after.start, start)
        target = after
    if "word_count" in target.item and "word_count" in caption.item:
        target.item["word_count"] += caption.item["word_count"]


def _joined(left: str, right: str) -> str:
    """Two captions as one text; Chinese and Japanese are written without a space."""
    def spaceless(char: str) -> bool:
        return unicodedata.east_asian_width(char) in {"F", "W"} and not unicodedata.name(char, "").startswith("HANGUL")

    return left + ("" if spaceless(left[-1:] or " ") or spaceless(right[:1] or " ") else " ") + right


def _ms(seconds: float) -> int:
    return round(float(seconds) * 1000)


def _floor(ms: int) -> int:
    """Round outwards to what an ASS file can hold, hundredths of a second."""
    return ms // 10 * 10


def _ceil(ms: int) -> int:
    return -(-ms // 10) * 10


def _total(ranges: list[Range]) -> int:
    return sum(end - start for start, end in ranges)


def _overlap(left: Range, right: Range) -> int:
    return max(0, min(left[1], right[1]) - max(left[0], right[0]))
