"""Keep the word times of a transcript when its text is edited.

The transcript editor, like other clients, sends every segment as its start, end and text. When each word is spoken is
only in the saved transcript, so that decides (``with_word_times``):

* A segment that comes back as it was saved stays as it is, with its words and everything else known about it.
* In a segment whose text changed, the words the user left alone keep their times, and the others get the time of the
  words they replaced. The text is always the user's: each word is written as in the edited text, and a word that is no
  longer there is gone.
* Segments are found by their times, not by their position in the list. One that was divided, joined or moved takes the
  words that are spoken within its times.

What cannot be told is not guessed, and only the words concerned lose precision:

* A word replaced by a few takes them all; as many as before are taken one by one. Otherwise the new words share the time
  of all the words they replaced, like one long word (``approximate``).
* If words are repeated and one of them was removed, nobody can say which: they share their time in the same way.
* Added words belong to the word before them, or after them at the start. Their own time is not known.
* If less than half of a longer segment is recognisable, it was written anew. It has no word times then, and neither has
  one whose words were never timed: its captions follow the times of the segment.

A word the user wrote is marked ``edited``. Its probability is 1, since that rates the word and not the sound.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .caption_text import as_written

PHRASE = 6  # so many words, or Chinese characters, are corrected one by one; more of them are a new text
MAX_COMPARED = 1_000_000  # comparing two texts takes the product of their lengths; a segment stays far below
SECONDS_PER_COLUMN = 0.05  # nobody speaks faster; a Chinese character is two columns wide
LONG_ADDITION = 12  # columns that can be added to a word without giving them time
_SPACELESS = ("CJK ", "HIRAGANA ", "KATAKANA", "HALFWIDTH KATAKANA", "IDEOGRAPHIC ", "BOPOMOFO ", "THAI ", "LAO ", "KHMER ", "MYANMAR ", "TIBETAN ")


@dataclass(slots=True)
class _Word:
    """A saved word with the text it has in its segment, including the space before it."""

    text: str
    saved: dict[str, Any]
    start: float | None  # ``None``: it was never timed
    end: float | None


@dataclass(frozen=True, slots=True)
class _Atom:
    """The least that can be recognised again: a word written with letters, one Chinese character, or a lone symbol."""

    text: str
    start: int
    end: int


@dataclass(slots=True)
class _Cell:
    """Saved words that can only be taken together, and the atoms they consist of (first and last of each)."""

    first: int
    last: int
    first_atom: int
    last_atom: int


@dataclass(slots=True)
class _Entry:
    text: str
    words: list[_Word]
    was: str  # the text of ``words`` before the edit


def transcript_version(transcript: Any) -> str:
    """Names the text and the times of a transcript, so an edit can say which one it was made in."""
    content = [[*_times(segment), _text(segment)] for segment in _segments(transcript)]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode("utf-8")).hexdigest()


def with_word_times(rows: list[dict[str, Any]], saved: Any) -> list[dict[str, Any]]:
    """Return the edited segments ``rows`` with what the saved transcript knows about them (see above).

    ``rows`` are validated. A row that brings words which say the same as its text keeps its own: that is a transcript
    somebody saved before, such as a restored revision."""
    segments = sorted(_segments(saved), key=_times)
    starts = [_times(segment)[0] for segment in segments]
    longest = max((end - start for start, end in map(_times, segments)), default=0.0)
    same_times: dict[tuple[float, float], list[dict[str, Any]]] = {}
    for segment in segments:
        same_times.setdefault(_times(segment), []).append(segment)

    unchanged: dict[int, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        candidates = same_times.get(_times(row), [])
        match = next((segment for segment in candidates if _text(segment) == _text(row)), None)
        if match is not None:
            candidates.remove(match)
            unchanged[index] = match

    result = []
    for index, row in enumerate(rows):
        values = {key: value for key, value in row.items() if key != "words"}
        words = _own_words(row)
        if index in unchanged:
            result.append({**unchanged[index], **values, **({"words": words} if words else {})})
            continue
        if same := same_times.get(_times(row)):
            known = same.pop(0)
            words = words or _edited_words(row, _timed_words(known))
        else:
            near = segments[bisect_left(starts, row["start"] - longest):bisect_left(starts, row["end"])]
            near = [segment for segment in near if _shared(segment, row) > 0]
            known = _common_values(near)
            words = words or _edited_words(row, _words_within(row, near))
        result.append({**{key: value for key, value in known.items() if key != "words"}, **values, **({"words": words} if words else {})})
    return result


def _segments(transcript: Any) -> list[dict[str, Any]]:
    segments = transcript.get("segments") if isinstance(transcript, dict) else transcript
    return [segment for segment in segments if isinstance(segment, dict) and _times(segment)] if isinstance(segments, list) else []


def _times(segment: dict[str, Any]) -> tuple[float, float] | None:
    start, end = _second(segment.get("start")), _second(segment.get("end"))
    return None if start is None or end is None else (round(start, 3), round(end, 3))


def _second(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(segment: dict[str, Any]) -> str:
    return str(segment.get("text") or "").strip()


def _shared(segment: dict[str, Any], row: dict[str, Any]) -> float:
    start, end = _times(segment)
    return min(end, row["end"]) - max(start, row["start"])


def _common_values(segments: list[dict[str, Any]]) -> dict[str, Any]:
    """What is said of all the segments a row was made of, such as the speaker; numbers rate only the one they are in."""
    first = segments[0] if segments else {}
    return {key: value for key, value in first.items() if isinstance(value, str) and key != "text"
            and all(segment.get(key) == value for segment in segments)}


# The words of the saved transcript

def _word_text(word: dict[str, Any]) -> str:
    return str(word.get("word") or word.get("text") or "")


def _timed_words(segment: dict[str, Any]) -> list[_Word] | None:
    """The words of a saved segment, or ``None`` if they do not tell when its text is spoken."""
    raw = segment.get("words")
    words = [word for word in raw if isinstance(word, dict) and _word_text(word).strip()] if isinstance(raw, list) else []
    parts = as_written(_text(segment), [_word_text(word).strip() for word in words]) if words else None
    result, latest = [], -math.inf
    for word, text in zip(words, parts or [], strict=False):
        if not text:
            continue
        start, end = _second(word.get("start")), _second(word.get("end"))
        if start is None or end is None or end <= start:
            start = end = None
        else:
            if start < latest - 0.05:
                return None  # not in the order of the text
            latest = start
        result.append(_Word(text, word, start, end))
    return result if latest > -math.inf else None


def _words_within(row: dict[str, Any], segments: list[dict[str, Any]]) -> list[_Word] | None:
    """The words spoken within the times of a row that has not the times of a saved segment."""
    result: list[_Word] = []
    for segment in segments:
        words = _timed_words(segment)
        if words is None:
            if _text(segment) and _shared(segment, row) > 0.1:
                return None  # part of its text has no word times
            continue
        inside = [word for word in words if word.start is not None and row["start"] <= (word.start + word.end) / 2 <= row["end"]]
        if inside and result:
            inside[0] = _Word(" " + inside[0].text.lstrip(), inside[0].saved, inside[0].start, inside[0].end)
        result += inside
    return result or None


def _own_words(row: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The words a client sent with a row, if they are timed and say the same as its text."""
    words = row.get("words")
    if not isinstance(words, list) or not words or _letters("".join(_word_text(word) for word in words if isinstance(word, dict))) != _letters(_text(row)):
        return None
    timed = _timed_words(row)
    if timed is None or any(word.start is None or word.end < row["start"] - 0.5 or word.start > row["end"] + 0.5 for word in timed):
        return None
    return [_with_text(word.saved, word.text) for word in timed]


# The edited text

def _edited_words(row: dict[str, Any], words: list[_Word] | None) -> list[dict[str, Any]] | None:
    """Divide the edited text of a row among the words that were spoken in it, or ``None`` if that cannot be told."""
    text = " ".join(_text(row).split())
    if not words or not text:
        return None
    before, after = _atoms("".join(word.text for word in words)), _atoms(text)
    if not before or not after or len(before) * len(after) > MAX_COMPARED:
        return None
    partners, common = _recognised([atom.text for atom in before], [atom.text for atom in after])
    if max(len(before), len(after)) > PHRASE and 4 * common < len(before) + len(after):
        return None
    cells = _cells(words, before)
    kept = [(number, partners[cell.first_atom]) for number, cell in enumerate(cells) if _is_kept(cell, partners)]
    if not kept and len(cells) > 1 and max(len(before), len(after)) > PHRASE:
        return None

    entries: list[_Entry] = []
    next_cell, next_atom, position, lead = 0, 0, 0, ""
    for number, atom in [*kept, (len(cells), len(after))]:
        is_end = number == len(cells)
        until = len(text) if is_end else after[atom].start
        added, replaced = after[next_atom:atom], cells[next_cell:number]
        gap = text[position:until]
        if added and replaced:
            before_them, lead_in = _divide(text[position:added[0].start], bool(entries))
            tail, rest = _divide(text[added[-1].end:until], True, not is_end)
            _append(entries, before_them)
            entries += _replaced(words, replaced, lead + lead_in + text[added[0].start:added[-1].end] + tail, added, added[0].start - len(lead + lead_in))
            lead = rest
        else:
            left, right = _divide(gap, bool(entries), not is_end)
            _append(entries, left)
            lead += right
        if is_end:
            break
        cell = cells[number]
        last_atom = atom + cell.last_atom - cell.first_atom
        entries += _kept(words, cell, before, after, atom, text, lead)
        next_cell, next_atom, position, lead = number + 1, last_atom + 1, after[last_atom].end, ""
    if "".join(entry.text for entry in entries) != text:
        return None
    return _with_times(entries, row)


def _atoms(text: str) -> list[_Atom]:
    atoms: list[_Atom] = []
    for token in re.finditer(r"\S+", text):
        runs: list[tuple[str, int, int, bool]] = []  # letters, where they begin and end, whether another letter continues them
        for position in range(*token.span()):
            char = text[position]
            letters, begin, stop, is_open = runs[-1] if runs else ("", -1, -1, False)
            folded, alone = _folded(char), _is_spaceless(char)
            if folded and stop == position and (_is_mark(char) or (is_open and not alone)):
                runs[-1] = (letters + folded, begin, position + 1, is_open)
            elif folded:
                runs.append((folded, position, position + 1, not alone))
            elif char in "'’ʼ" and stop == position and is_open and text[position + 1:position + 2].isalnum():
                runs[-1] = (letters + "'", begin, position + 1, True)
        atoms += [_Atom(unicodedata.normalize("NFKC", letters), begin, stop) for letters, begin, stop, _ in runs]
        if not runs:
            atoms.append(_Atom(token.group(), *token.span()))
    return atoms


@lru_cache(maxsize=4096)
def _folded(char: str) -> str:
    """A letter, digit or mark without its case and width; nothing for punctuation and symbols."""
    return unicodedata.normalize("NFKC", char).casefold() if char.isalnum() or _is_mark(char) else ""


def _is_mark(char: str) -> bool:
    return unicodedata.category(char)[0] == "M"


@lru_cache(maxsize=4096)
def _is_spaceless(char: str) -> bool:
    """Whether a script is written without spaces, so that its words can only be told apart letter by letter."""
    return char.isalnum() and unicodedata.name(unicodedata.normalize("NFKC", char)[0], "").startswith(_SPACELESS)


def _recognised(before: list[str], after: list[str]) -> tuple[dict[int, int], int]:
    """Which atoms are still there, and how many can be at most. An atom only counts if there is no other way to match
    as many: which of two equal words was removed cannot be told."""
    rows, columns = len(before), len(after)
    ahead = [[0] * (columns + 1) for _ in range(rows + 1)]  # common atoms before a position of both texts
    behind = [[0] * (columns + 1) for _ in range(rows + 1)]  # and from it on
    for i, atom in enumerate(before):
        for j, other in enumerate(after):
            ahead[i + 1][j + 1] = ahead[i][j] + 1 if atom == other else max(ahead[i][j + 1], ahead[i + 1][j])
    for i in range(rows - 1, -1, -1):
        for j in range(columns - 1, -1, -1):
            behind[i][j] = behind[i + 1][j + 1] + 1 if before[i] == after[j] else max(behind[i + 1][j], behind[i][j + 1])
    common = ahead[rows][columns]
    ways: list[list[tuple[int, int]]] = [[] for _ in range(common)]
    for i, atom in enumerate(before):
        for j, other in enumerate(after):
            if atom == other and ahead[i][j] + 1 + behind[i + 1][j + 1] == common:
                ways[ahead[i][j]].append((i, j))
    return dict(pairs[0] for pairs in ways if len(pairs) == 1), common


def _cells(words: list[_Word], atoms: list[_Atom]) -> list[_Cell]:
    owners = [number for number, word in enumerate(words) for _ in word.text]
    cells: list[_Cell] = []
    for number, atom in enumerate(atoms):
        first, last = owners[atom.start], owners[atom.end - 1]
        if cells and first <= cells[-1].last:
            cells[-1].last, cells[-1].last_atom = last, number
        else:
            cells.append(_Cell(first, last, number, number))
    return cells


def _is_kept(cell: _Cell, partners: dict[int, int]) -> bool:
    atoms = range(cell.first_atom, cell.last_atom + 1)
    return all(partners.get(atom, -1) == partners.get(cell.first_atom, -2) + atom - cell.first_atom for atom in atoms)


def _kept(words: list[_Word], cell: _Cell, before: list[_Atom], after: list[_Atom], atom: int, text: str, lead: str) -> list[_Entry]:
    """The entries of words that are still there, written like in the edited text."""
    start, end = after[atom].start, after[atom + cell.last_atom - cell.first_atom].end
    group = words[cell.first:cell.last + 1]
    if len(group) == 1:
        return [_Entry(lead + text[start:end], group, group[0].text)]
    # Recognisers divide some words ("Auto", "mation"): find the same places in the new text.
    cuts, position = [start], sum(len(word.text) for word in words[:cell.first])
    for word in group[:-1]:
        position += len(word.text)
        number = next((number for number in range(cell.first_atom, cell.last_atom + 1) if before[number].end > position), cell.last_atom)
        old, new = before[number], after[atom + number - cell.first_atom]
        if old.end - old.start != new.end - new.start:
            return [_Entry(lead + text[start:end], group, "".join(word.text for word in group))]
        cuts.append(max(cuts[-1], new.start + max(0, position - old.start)))
    cuts.append(end)
    entries = [_Entry(text[a:b], [word], word.text) for word, a, b in zip(group, cuts, cuts[1:], strict=False) if b > a]
    entries[0].text = lead + entries[0].text
    return entries


def _replaced(words: list[_Word], cells: list[_Cell], text: str, added: list[_Atom], offset: int) -> list[_Entry]:
    """The entries for words that were written instead of others; ``offset`` is where ``text`` begins in the new text."""
    groups = [words[cell.first:cell.last + 1] for cell in cells]
    sizes = [cell.last_atom - cell.first_atom + 1 for cell in cells]
    if len(cells) > 1 and not sum(sizes) == len(added) <= PHRASE:
        groups, sizes = [words[cells[0].first:cells[-1].last + 1]], [len(added)]
    entries: list[_Entry] = []
    position, lead, taken = 0, "", 0
    for group, size in zip(groups, sizes if len(groups) > 1 else [len(added)], strict=True):
        taken += size
        if taken == len(added):
            part, rest, position = text[position:], "", len(text)
        else:
            end, until = added[taken - 1].end - offset, added[taken].start - offset
            tail, rest = _divide(text[end:until], True)
            part, position = text[position:end] + tail, until
        entries.append(_Entry(lead + part, group, "".join(word.text for word in group)))
        lead = rest
    return entries


def _divide(gap: str, has_before: bool, has_after: bool = True) -> tuple[str, str]:
    """What stands between two words belongs to the one it is written next to; an opening bracket to the one after it."""
    if not has_before or not has_after:
        return ("", gap) if has_after else (gap, "")
    spaces = [index for index, char in enumerate(gap) if char.isspace()]
    cut = spaces[-1] if spaces else len(gap)
    while not spaces and cut and unicodedata.category(gap[cut - 1]) in {"Ps", "Pi"}:
        cut -= 1
    return gap[:cut], gap[cut:]


def _append(entries: list[_Entry], text: str) -> None:
    if entries:
        entries[-1].text += text


def _with_times(entries: list[_Entry], row: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for number, entry in enumerate(entries):
        timed = [word for word in entry.words if word.start is not None]
        if len(entry.words) == 1 or not timed:
            word = dict(entry.words[0].saved)
        else:
            word = {"start": min(word.start for word in timed), "end": max(word.end for word in timed), "approximate": True}
        if _letters(entry.text) != _letters(entry.was):
            word.update(probability=1.0, edited=True)
        elif len(entry.words) > 1:
            known = [word.saved["probability"] for word in timed if isinstance(word.saved.get("probability"), (int, float))]
            word.update({"probability": min(known)} if known else {})
        if timed and _columns(entry.text) - _columns(entry.was) > LONG_ADDITION:
            # More text than could be said in its time: it may use the time next to it that belongs to no other word.
            start, end = float(word["start"]), float(word["end"])
            needed = SECONDS_PER_COLUMN * _columns(entry.text)
            if end - start < needed:
                earlier, later = _neighbour(entries, number, -1), _neighbour(entries, number, 1)
                first = min(start, earlier.end if earlier else float(row["start"]))
                last = max(end, later.start if later else float(row["end"]))
                end = min(last, start + needed)
                start = max(first, end - needed) if end - start < needed else start
                word.update(start=round(start, 3), end=round(end, 3), approximate=True)
        result.append(_with_text(word, entry.text))
    return result


def _neighbour(entries: list[_Entry], number: int, step: int) -> _Word | None:
    """The next timed word before or after an entry."""
    for entry in entries[number + step:: step] if 0 <= number + step < len(entries) else []:
        timed = [word for word in entry.words if word.start is not None]
        if timed:
            return timed[0 if step > 0 else -1]
    return None


def _with_text(word: dict[str, Any], text: str) -> dict[str, Any]:
    """A saved word with its text as it is written now, in the form the recogniser gave it."""
    key = "text" if "word" not in word and "text" in word else "word"
    old = _word_text(word)
    if old.split() == text.split():
        return dict(word)
    return {**word, key: text if old[:1].isspace() else text.strip()}


def _letters(text: str) -> str:
    return unicodedata.normalize("NFKC", "".join(_folded(char) for char in text))


def _columns(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in text.strip())
