from __future__ import annotations

import re
from itertools import groupby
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


def censor_text(text: str, words: Iterable[str], *, replacement: str = "[哔]") -> str:
    return censor_parts([text], words, replacement=replacement)[0]


def censor_parts(parts: list[str], words: Iterable[str], *, replacement: str = "[哔]") -> list[str]:
    """Censor each of the parts a text is divided into. An ordinary word may go over several of them."""
    listed = sorted((item for item in words if item), key=len, reverse=True)
    ordinary = _ORDINARY.finditer("".join(parts)) if _BUILT_IN == set(listed) else ()
    spared = {position for word in ordinary for position in range(*word.span())}
    result, start = [], 0
    for part in parts:
        value = ""
        for keep, characters in groupby(enumerate(part, start), key=lambda item: item[0] in spared):
            piece = "".join(character for _, character in characters)
            for word in () if keep else listed:
                piece = piece.replace(word, replacement)
            value += piece
        result.append(value)
        start += len(part)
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
