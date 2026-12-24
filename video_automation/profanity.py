from __future__ import annotations

import re
from itertools import accumulate
from typing import Any, Iterable

from .config import DEFAULT_PROFANITY_WORDS

_BUILT_IN = frozenset(DEFAULT_PROFANITY_WORDS.split(","))
# Everyday words with a word of the built-in list inside them, as 操 in 操作. They stay readable while that list is
# used. A list of the user's own is followed to the letter.
_ORDINARY = re.compile("操[作场控心纵练盘办劳持守刀]|体操|妈妈的")


def apply_replacements(text: str, replacements: Iterable[tuple[str, str]]) -> str:
    value = text
    for source, target in sorted((item for item in replacements if item[0]), key=lambda item: len(item[0]), reverse=True):
        value = value.replace(source, target)
    return value


def blocked_spans(text: str, words: Iterable[str]) -> list[tuple[int, int]]:
    """Where the listed words are in a text; the longer ones are looked for first."""
    listed = sorted((item for item in words if item), key=len, reverse=True)
    if _BUILT_IN == set(listed):
        text = _ORDINARY.sub(lambda word: "\0" * len(word[0]), text)
    spans = []
    for word in listed:
        spans += [found.span() for found in re.finditer(re.escape(word), text)]
        text = text.replace(word, "\0" * len(word))
    return sorted(spans)


def ordinary_spans(text: str, words: Iterable[str]) -> list[tuple[int, int]]:
    """Where the everyday words are that stay readable while the built-in list is used."""
    return [found.span() for found in _ORDINARY.finditer(text)] if _BUILT_IN == {item for item in words if item} else []


def censor_text(text: str, words: Iterable[str], *, replacement: str = "[哔]") -> str:
    shown, rest = "", 0
    for start, end in blocked_spans(text, words):
        shown += text[rest:start] + replacement
        rest = end
    return shown + text[rest:]


def censor_parts(
    parts: list[str], words: Iterable[str], *, replacement: str = "[哔]", across: bool = False
) -> list[str | None]:
    """Censor a text that is divided into parts, such as words with times. A listed word can go over several of them: its
    replacement is in the part it begins in, and a part that has nothing else is ``None``. With ``across`` only those that
    go over several parts are hidden, for parts that have been censored one by one."""
    spans = blocked_spans("".join(parts), words)
    if across:
        borders = set(accumulate(map(len, parts)))
        spans = [span for span in spans if borders.intersection(range(span[0] + 1, span[1]))]
    result: list[str | None] = []
    start = 0
    for part in parts:
        end = start + len(part)
        hidden = [span for span in spans if span[0] < end and span[1] > start]
        shown = part
        for first, last in reversed(hidden):
            shown = shown[:max(0, first - start)] + (replacement if first >= start else "") + shown[last - start:]
        result.append(None if part and not shown and hidden[0][0] < start else shown)
        start = end
    return result


def censor_transcript_payload(payload: dict[str, Any], words: Iterable[str], *, replacement: str = "[哔]") -> dict[str, Any]:
    censored = dict(payload)
    if isinstance(censored.get("text"), str):
        censored["text"] = censor_text(censored["text"], words, replacement=replacement)

    segments = censored.get("segments")
    if isinstance(segments, list):
        censored_segments = []
        for segment in segments:
            if not isinstance(segment, dict):
                censored_segments.append(segment)
                continue
            value = dict(segment)
            if isinstance(value.get("text"), str):
                value["text"] = censor_text(value["text"], words, replacement=replacement)
            censored_segments.append(value)
        censored["segments"] = censored_segments
    return censored
