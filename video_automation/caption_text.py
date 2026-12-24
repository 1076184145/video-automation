"""The text of a caption after an edit: only words that were kept, each where it is heard.

A recognised segment can reach over many clips. Repeating its text for every one of them fills a subtitle file with
copies that also contain what was cut out. ``cues_for_clips`` decides instead which words belong to which clips:

* With word times, every kept word goes to the clips that play it. A cue keeps its text if all of it was kept in one
  place, loses the words that were cut out, and is divided if its words were moved apart. Word times miss the sound by
  some tenths of a second, so a word counts as kept if most of the sound under it was, or the end of the sound next to it
  when it was timed in a pause.
* Without word times (edited text, translations, some recognisers) nobody can say which words a clip contains. The text
  is shown once, with the longest continuous part that was kept, and not guessed or repeated for the others.

A clip that plays the same part of the recording again repeats its captions. Text never moves into a clip with the
user's own caption, nor out of it.
"""

from __future__ import annotations

import unicodedata
from bisect import bisect_right
from difflib import SequenceMatcher
from typing import Any

from .timeline_mapping import Cue, TimelineSpan

Range = tuple[int, int]  # milliseconds
Run = list[int]  # clips that play one continuous piece of the recording, or pieces of it with only cuts in between

TIMING_NOISE_MS = 50  # less sound than this under a caption or a word does not tell whose sound it is
MAX_ALIGNED_CHARACTERS = 4000  # comparing an edited text with its words takes quadratic time; recognisers stay far below


def cues_for_clips(
    cues: list[Cue], spans: list[TimelineSpan], sounds: list[Range]
) -> tuple[list[Cue], list[frozenset[int] | None]]:
    """Return the cues with the text they have left, and for each the clips it may be shown in (``None``: any)."""
    bounds = [(to_ms(span.source_start), to_ms(span.source_end)) for span in spans]
    kept = _union([bound for bound, span in zip(bounds, spans, strict=True) if not span.override])
    result: list[Cue] = []
    allowed: list[frozenset[int] | None] = []
    for cue in cues:
        whole = to_ms(cue[0]), to_ms(cue[1])
        runs = _runs(whole, spans, bounds)
        words = cue[2].get("words") or []
        if words and runs and not (len(runs) == 1 and covered(whole, kept) == whole[1] - whole[0]):
            heard = [covered_parts((to_ms(word["start"]), to_ms(word["end"])), sounds) for word in words]
            if any(total(parts) >= TIMING_NOISE_MS for parts in heard):
                for part, clips in _divided(cue, words, heard, runs, bounds, sounds, kept):
                    result.append(part)
                    allowed.append(clips)
                continue
        result.append(cue)
        allowed.append(_shown_once(whole, runs, bounds, sounds) if len(runs) > 1 else None)
    return result, allowed


def _runs(whole: Range, spans: list[TimelineSpan], bounds: list[Range]) -> list[Run]:
    """The clips a cue reaches, together when they follow each other like in the recording."""
    runs: list[Run] = []
    for index, bound in enumerate(bounds):
        if spans[index].override or overlap(whole, bound) == 0:
            continue
        if runs and runs[-1][-1] == index - 1 and bounds[index - 1][1] <= bound[0]:
            runs[-1].append(index)
        else:
            runs.append([index])
    return runs


def _divided(
    cue: Cue, words: list[dict[str, Any]], heard: list[list[Range]], runs: list[Run], bounds: list[Range],
    sounds: list[Range], kept: list[Range],
) -> list[tuple[Cue, frozenset[int] | None]]:
    """Give each word to the runs that play it; runs with the same words share one cue."""
    ranges = [[bounds[index] for index in run] for run in runs]
    contents: list[list[int]] = [[] for _ in runs]
    evidence = []
    for number, word in enumerate(words):
        parts = heard[number]
        if total(parts) < TIMING_NOISE_MS:
            parts = [_sound_of_word((to_ms(word["start"]), to_ms(word["end"])), sounds, kept)]
        evidence.append(parts)
        for run in _runs_of_word(parts, ranges, kept):
            contents[run].append(number)
    if len(runs) == 1 and len(contents[0]) == len(words):
        return [(cue, None)]

    result: list[tuple[Cue, frozenset[int] | None]] = []
    for numbers in dict.fromkeys(tuple(numbers) for numbers in contents if numbers):
        same = [run for run, content in enumerate(contents) if tuple(content) == numbers]
        chosen = [words[number] for number in numbers]
        start, end = to_ms(chosen[0]["start"]), to_ms(chosen[-1]["end"])
        if not any(overlap((start, end), bound) for run in same for bound in ranges[run]):
            # Timed beside the clip that plays it.
            start, end = evidence[numbers[0]][0][0], evidence[numbers[-1]][-1][1]
        payload = {"text": _text_of(words, numbers), "words": chosen, "word_count": len(chosen)}
        probabilities = [word["probability"] for word in chosen if "probability" in word]
        if probabilities:
            payload["avg_probability"] = round(sum(probabilities) / len(probabilities), 4)
        if "speaker" in cue[2]:
            payload["speaker"] = cue[2]["speaker"]
        result.append(((start / 1000, end / 1000, payload), frozenset(index for run in same for index in runs[run])))
    return result


def _sound_of_word(word: Range, sounds: list[Range], kept: list[Range]) -> Range:
    """What tells whether a word that was timed in a pause was kept: that time if it was, or else the nearest sound."""
    if 2 * covered(word, kept) >= word[1] - word[0]:
        return word
    start, end = min(sounds, key=lambda sound: (max(0, word[0] - sound[1], sound[0] - word[1]), sound[0]))
    length = word[1] - word[0]
    return (max(start, end - length), end) if start <= word[0] else (start, min(end, start + length))


def _runs_of_word(parts: list[Range], ranges: list[list[Range]], kept: list[Range]) -> list[int]:
    """The runs that play a word: none if most of it was cut out, several if it is repeated."""
    length = total(parts)
    if 2 * sum(covered(part, kept) for part in parts) < length:
        return []
    played = [sum(overlap(part, bound) for part in parts for bound in run) for run in ranges]
    whole = [run for run, amount in enumerate(played) if 2 * amount > length]
    if whole:
        return whole

    def distance(run: int) -> int:
        return min(max(0, bound[0] - parts[-1][1], parts[0][0] - bound[1]) for bound in ranges[run])

    return [max(range(len(ranges)), key=lambda run: (played[run], -distance(run)))]


def _shown_once(whole: Range, runs: list[Run], bounds: list[Range], sounds: list[Range]) -> frozenset[int]:
    """The clips for a text that cannot be divided: the run that plays most of it, and runs that play the same again."""
    pieces = [[part for index in run for part in covered_parts(whole, [bounds[index]])] for run in runs]
    heard = [sum(covered(part, sounds) for part in run) for run in pieces]
    longest = max(range(len(runs)), key=lambda run: (heard[run], total(pieces[run])))
    again = [
        run for run in range(len(runs))
        if 2 * sum(overlap(part, other) for part in pieces[run] for other in pieces[longest]) >= total(pieces[run])
    ]
    return frozenset(index for run in again for index in runs[run])


def _text_of(words: list[dict[str, Any]], numbers: tuple[int, ...]) -> str:
    """The text of some words of a cue; the text of each word begins with the space before it, if there is one."""
    text = ""
    for position, number in enumerate(numbers):
        word = str(words[number]["text"])
        if position and number == numbers[position - 1] + 1:
            text += word
        else:
            text = joined(text, word)
    return text.strip()


def joined(left: str, right: str) -> str:
    """Two captions, or parts of them, as one text; Chinese and Japanese are written without a space."""
    left, right = left.rstrip(), right.lstrip()
    return f"{left} {right}" if left and right and may_be_spaced(left[-1], right[0]) else left + right


def may_be_spaced(left: str, right: str) -> bool:
    """Whether a space can stand between two characters: not beside a Chinese or Japanese one."""
    return not any(
        unicodedata.east_asian_width(char) in {"F", "W"} and not unicodedata.name(char, "").startswith("HANGUL")
        for char in (left, right)
    )


def as_written(text: str, words: list[str]) -> list[str] | None:
    """Divide the text of a segment among its words, or return ``None`` if it says something else.

    The text has the spaces and all punctuation, and corrections the words lack. Put together the parts are the whole
    text; changed letters go with the words they replaced.
    """
    text = " ".join(text.split())
    letters = [index for index, char in enumerate(text) if not char.isspace()]
    written = "".join(text[index] for index in letters)
    owners = [number for number, word in enumerate(words) for char in word if not char.isspace()]
    spoken = "".join("".join(word.split()) for word in words)
    if not written or not spoken:
        return None
    if written == spoken:
        steps = [("equal", 0, len(spoken), 0, len(written))]
    elif max(len(written), len(spoken)) > MAX_ALIGNED_CHARACTERS:
        return None
    else:
        matcher = SequenceMatcher(None, spoken, written, autojunk=False)
        if matcher.ratio() < 0.5:
            return None
        steps = list(matcher.get_opcodes())
    parts = [""] * len(words)
    for _, spoken_start, spoken_end, written_start, written_end in steps:
        for position in range(written_start, written_end):
            if spoken_end > spoken_start:
                source = spoken_start + (position - written_start) * (spoken_end - spoken_start) // (written_end - written_start)
            else:
                source = max(0, spoken_start - 1)
            index = letters[position]
            parts[owners[source]] += (" " if index and text[index - 1].isspace() else "") + text[index]
    return parts


def sounds_between(pauses: list[Range], media_end: int) -> list[Range]:
    """The sounds of a recording: what lies between its pauses."""
    sounds: list[Range] = []
    cursor = 0
    for start, end in pauses:
        if start > cursor:
            sounds.append((cursor, start))
        cursor = max(cursor, end)
    if media_end > cursor:
        sounds.append((cursor, media_end))
    return sounds


def to_ms(seconds: float) -> int:
    return round(float(seconds) * 1000)


def total(ranges: list[Range]) -> int:
    return sum(end - start for start, end in ranges)


def overlap(left: Range, right: Range) -> int:
    return max(0, min(left[1], right[1]) - max(left[0], right[0]))


def covered_parts(whole: Range, ranges: list[Range]) -> list[Range]:
    """The parts of ``whole`` inside ``ranges``, which are in order and do not overlap."""
    parts = []
    for start, end in ranges[max(0, bisect_right(ranges, whole[0], key=lambda item: item[0]) - 1):]:
        if start >= whole[1]:
            break
        if min(end, whole[1]) > max(start, whole[0]):
            parts.append((max(start, whole[0]), min(end, whole[1])))
    return parts


def covered(whole: Range, ranges: list[Range]) -> int:
    return total(covered_parts(whole, ranges))


def _union(ranges: list[Range]) -> list[Range]:
    merged: list[Range] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
