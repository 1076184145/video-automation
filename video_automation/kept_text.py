"""What of a transcript may be handed over with an edited video: only what is still said in it.

Captions favour the viewer. A line without word times is shown whole where most of it was kept (see ``caption_text``),
because nobody can say which of its words were cut out. In a file for someone else the same doubt counts the other way:

* A word stays if most of its sound was kept, like in the captions.
* A word that shares its time with others (``approximate``, see ``transcript_edits``) stays only if none of it was cut.
* A line without word times stays only if no speech was cut out of it. It is never divided by guessing.

Translations have no word times at all. The captions in the video still show a line of them whole; ``uncertain_lines`` says
which ones to look at.

A pause that was cut takes nothing with it but words that were timed inside it. Nothing is written here: the transcript,
the plan and the times of the clips stay as they are.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from typing import Any

from .caption_text import (
    TIMING_NOISE_MS, Range, _runs, _shown_once, _text_of, _union, as_written, covered, covered_parts, overlap,
    sounds_between, to_ms, total,
)
from .clipped_captions import REACH_MS, pauses_of
from .cuts import CLICK_SECONDS, _truncate_text
from .timeline_mapping import _coerce_seconds, kept_clips, timeline_spans

LISTED_WORDS = 200  # the plan lists no more words of a segment, see ``cuts.summarize_words``


class KeptText:
    """Tells what of a recording's transcript belongs to the clips its cut plan keeps."""

    def __init__(self, cuts: dict[str, Any], transcript: dict[str, Any] | None = None):
        self._cuts = cuts
        self.clips = kept_clips(cuts)
        segments = (transcript or {}).get("segments")
        self._segments = [segment for segment in segments if isinstance(segment, dict)] if isinstance(segments, list) else []
        ends = [_coerce_seconds(item.get("end")) or 0.0 for item in [*self.clips, *self._segments]]
        length = _coerce_seconds(cuts.get("duration_seconds")) or max(ends, default=0.0)
        self._sounds = sounds_between(pauses_of(cuts), to_ms(length))
        self._kept = _union([(to_ms(clip["start"]), to_ms(clip["end"])) for clip in self.clips])
        self.speech_cut = self._speech_cut((0, to_ms(length)))  # anywhere in the recording
        self._shared_times = {_times(word) for segment in self._segments for word in _words(segment) if word.get("approximate")}

    def is_whole(self, start: Any, end: Any) -> bool:
        """Whether no speech was cut out between two times of the recording."""
        times = _times({"start": start, "end": end})
        return times is not None and not self._speech_cut(times)

    def written_about(self, highlights: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        """The highlights and the summary in a ``highlights.json`` that are not about anything that was cut out. A reason
        is written about its whole highlight and the summary about the recording. Without clips nothing is known."""
        items = highlights.get("highlights")
        items = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        summary = str(highlights.get("summary") or "").strip()
        if self.clips:
            items = [item for item in items if self.is_whole(item.get("start"), item.get("end"))]
        return items, "" if self.clips and self.speech_cut else summary

    def touches(self, segment: Any) -> bool:
        """Whether a segment has a text and any of its time was kept."""
        times = _times(segment) if isinstance(segment, dict) else None
        return times is not None and bool(str(segment.get("text") or "").strip()) and covered(times, self._kept) > 0

    def segments(self, segments: Iterable[Any], *, only_doubtful: bool = False) -> list[dict[str, Any]]:
        """The segments with the words they have left; one of which nothing was cut is returned as it is.

        ``only_doubtful`` leaves out no more than what cannot be told by the time of a word. The rest is for the captions,
        which know better where a word timed beside its sound belongs.
        """
        remaining = (self._remaining(segment, only_doubtful) for segment in segments if isinstance(segment, dict))
        return [segment for segment in remaining if segment]

    def uncertain_lines(self, segments: Iterable[Any], *, min_duration: float = 0.0) -> list[dict[str, float]]:
        """The lines without word times that the edited video shows whole although some of their words were cut out, or are
        said in another place. ``at`` is when the caption begins there; captions below ``min_duration`` are not shown."""
        spans = timeline_spans(self.clips)
        bounds = [(to_ms(span.source_start), to_ms(span.source_end)) for span in spans]
        edges = sorted({edge for bound in bounds for edge in bound})
        result = []
        for segment in segments:
            times = _times(segment) if isinstance(segment, dict) else None
            if times is None or not str(segment.get("text") or "").strip() or _words(segment):
                continue
            if bisect_right(edges, times[0]) == bisect_left(edges, times[1]):
                continue  # no clip begins or ends in it
            runs = _runs(times, spans, bounds)
            if not any(self._speech_cut(times, _union([bounds[index] for index in run])) for run in runs):
                continue  # all of it is said in every place it has, or it has none
            shown = _shown_once(times, runs, bounds, self._sounds)
            kept = covered_parts(times, _union([bounds[index] for index in shown]))
            heard = sum(covered(part, self._sounds) for part in kept)
            if total(kept) < to_ms(min_duration) and 2 * heard < covered(times, self._sounds):
                continue
            first = spans[min(shown)]
            at = first.output_start + max(0.0, times[0] / 1000 - first.source_start)
            result.append({"start": times[0] / 1000, "end": times[1] / 1000, "at": round(at, 3)})
        return result

    def exported_clips(self) -> list[dict[str, Any]]:
        """The kept clips with everything the plan knows about them, except what was said or written about removed parts."""
        listed = self._cuts.get("transcript_segments")
        listed = listed if isinstance(listed, list) and listed else self._segments
        remaining = [
            (times, segment, self._remaining(segment, False))
            for segment in listed if isinstance(segment, dict) and (times := _times(segment))
        ]
        whole, _ = self.written_about({"highlights": self._cuts.get("semantic_highlights")})
        result = []
        for clip in self.clips:
            clip = dict(clip)
            if isinstance(clip.get("transcript_segments"), list):
                clip["transcript_segments"] = self.segments(clip["transcript_segments"])
            bounds = to_ms(clip["start"]), to_ms(clip["end"])
            touched = [(before, after) for times, before, after in remaining if overlap(times, bounds)]
            # A text that no listed segment explains cannot be checked.
            changed = any(after is not before for before, after in touched) or (self.speech_cut and not touched)
            if changed and "transcript_text" in clip and not clip.get("subtitle_override"):
                clip["transcript_text"] = _truncate_text(_said_in(bounds, [after for _, after in touched if after]), 160)
            for key, source in (("semantic_reasons", "reason"), ("semantic_recommended_use", "recommended_use")):
                if self.speech_cut and isinstance(clip.get(key), list):  # written about a highlight as a whole, with what was cut
                    known = {str(item.get(source) or "").strip() for item in whole}
                    clip[key] = [text for text in clip[key] if text in known]
            result.append(clip)
        return result

    def _remaining(self, segment: dict[str, Any], only_doubtful: bool) -> dict[str, Any] | None:
        times = _times(segment)
        if times is None:
            return None
        if covered(times, self._kept) == times[1] - times[0]:
            return segment
        whole = not self._speech_cut(times)
        words = _words(segment)
        spoken = [_text(word).strip() for word in words]
        written = as_written(str(segment.get("text") or ""), spoken) if any(map(_times, words)) else None
        if written is None:
            unheard = total(covered_parts(times, self._sounds)) < TIMING_NOISE_MS
            return segment if whole or (only_doubtful and unheard) else None
        numbers = tuple(number for number, word in enumerate(words) if self._stays(word, whole, only_doubtful))
        listed_all = only_doubtful or len(words) < LISTED_WORDS
        if len(numbers) == len(words) and (listed_all or whole):
            return segment
        # The text can go on after the last word of a shortened list; then only the words tell what it may say.
        texts = written if listed_all else [f" {word}" if word.isascii() else word for word in spoken]
        text = _text_of([{"text": text} for text in texts], numbers)
        return {**segment, "text": text, "words": [words[number] for number in numbers]} if text else None

    def _stays(self, word: dict[str, Any], whole: bool, only_doubtful: bool) -> bool:
        if whole and only_doubtful:
            return True
        start, end = _coerce_seconds(word.get("start")), _coerce_seconds(word.get("end"))
        if start is None or end is None:
            return whole
        times = _times(word)
        if times is None:  # recognisers give some words no duration
            around = to_ms(start) - TIMING_NOISE_MS, to_ms(start) + TIMING_NOISE_MS
            return covered((max(0, around[0]), around[1]), self._kept) == around[1] - max(0, around[0])
        heard = covered_parts(times, self._sounds)
        if total(heard) < TIMING_NOISE_MS:  # timed in a pause: late, or too quiet to count as speech
            if only_doubtful:
                near = times[0] - REACH_MS, times[1] + REACH_MS
                return any(covered(part, self._kept) for part in covered_parts(near, self._sounds))
            return covered(times, self._kept) >= min(TIMING_NOISE_MS, times[1] - times[0])
        if word.get("approximate") or times in self._shared_times:
            return not self._speech_cut(times)
        return only_doubtful or 2 * sum(covered(part, self._kept) for part in heard) >= total(heard)

    def _speech_cut(self, times: Range, kept: list[Range] | None = None) -> bool:
        """Whether a sound longer than a click is not in ``kept``, or in any clip. Where nothing is heard, the time itself
        has to be there."""
        kept = self._kept if kept is None else kept
        heard = covered_parts(times, self._sounds)
        for start, end in heard if total(heard) >= TIMING_NOISE_MS else [times]:
            for kept_start, kept_end in [*covered_parts((start, end), kept), (end, end)]:
                if kept_start - start > to_ms(CLICK_SECONDS):
                    return True
                start = kept_end
        return False


def _words(segment: dict[str, Any]) -> list[dict[str, Any]]:
    words = segment.get("words")
    return [word for word in words if isinstance(word, dict) and _text(word).strip()] if isinstance(words, list) else []


def _text(word: dict[str, Any]) -> str:
    return str(word.get("word") or word.get("text") or "")


def _times(item: dict[str, Any]) -> Range | None:
    start, end = _coerce_seconds(item.get("start")), _coerce_seconds(item.get("end"))
    return (to_ms(start), to_ms(end)) if start is not None and end is not None and to_ms(end) > to_ms(start) else None


def _said_in(bounds: Range, segments: list[dict[str, Any]]) -> str:
    """The text of a clip from segments that say nothing else any more, put together like ``cuts`` does it."""
    parts = []
    for segment in segments:
        text, words = str(segment.get("text") or "").strip(), _words(segment)
        written = as_written(text, [_text(word).strip() for word in words]) if words else None
        numbers = tuple(number for number, word in enumerate(words) if (times := _times(word)) and overlap(times, bounds))
        parts.append(_text_of([{"text": part} for part in written], numbers) if written else text)
    return " ".join(part for part in parts if part)
