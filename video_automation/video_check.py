"""Whether a video file is whole, and names for videos that are not finished yet.

A stopped program, a full disk or a broken copy leave files that look like a video by their name. The MP4 container tells a
whole file from such a one without decoding anything: every part says how long it is, and the index ("moov") lists the tracks,
their samples and their duration. That takes a few small reads also in a file of many gigabytes, so listings can ask for
every file; they read it again only after it changed. Whether the picture itself can be decoded is checked once, when a
render ends.

How long a video lasts is how long its picture lasts. An encoder that stops early can still write a whole file whose sound
goes on, and a cover picture or a still "thumbnail" track can last as long as the sound: neither says the picture is there.
The picture is the video track with the most samples (a moving picture has many, a still one a few). Its length cannot be
told from the index of a fragmented MP4, which lists its samples in the fragments, nor when the index gives none: then it
is unknown (None). The check at the end of a render asks FFprobe in that case, and refuses a video whose picture length no
one can tell; a saved video is not judged by an unknown length.

Only MP4 is read here. Nothing is said against a file in another known container.
"""

from __future__ import annotations

import os
import struct
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

# Reasons, as ``video_problem`` returns them, and how an error message says them.
PROBLEMS = {
    "empty": "the file is empty",
    "unreadable": "it cannot be opened",
    "cut_off": "the end of the file is missing",
    "no_picture": "it has no picture",
    "too_short": "its picture is shorter than its clips",
}

_PARTS = frozenset({b"ftyp", b"styp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot", b"moof", b"mfra", b"sidx", b"uuid", b"meta", b"udta"})
_OTHER_CONTAINERS = (b"\x1aE\xdf\xa3", b"RIFF", b"FLV", b"\x00\x00\x01\xba", b"OggS", b"0&\xb2u")  # mkv/webm, avi, flv, mpg, ogg, asf

_UNFINISHED = ".rendering-"


# ----- finished or not -----

def video_problem(path: Path, *, seconds: float | None = None, clips: int = 1) -> str | None:
    """Why the file is not a whole video (a key of PROBLEMS), or None if nothing is known against it.

    ``seconds`` is how long its picture should last, when that is known, and ``clips`` from how many pieces it was put
    together. When the length of the picture cannot be told, nothing is said against it for that."""
    try:
        stat = path.stat()
        problem, lasts = _inspected(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino)
    except OSError:  # gone, or held by another program for the moment
        return None
    if problem is None and seconds and lasts and is_too_short(lasts, seconds, clips):
        return "too_short"
    return problem


def picture_seconds(path: Path) -> float | None:
    """How long the picture of the video lasts, or None if that cannot be told (see the top of this module)."""
    try:
        stat = path.stat()
        return _inspected(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino)[1]
    except OSError:
        return None


def picture_size(path: Path) -> tuple[int, int] | None:
    """The width and height at which an MP4 shows its picture (the header of its first video track), or None if that is
    not told. Read when a video is handed over, not when it is listed."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            index = next(((begin, end) for kind, begin, end in _boxes(handle, 0, size) if kind == b"moov"), None)
            for kind, begin, end in _boxes(handle, *index) if index else ():
                if kind != b"trak" or _track(handle, begin, end)[0] != b"vide":
                    continue
                header = next(((start, stop) for inner, start, stop in _boxes(handle, begin, end) if inner == b"tkhd"), None)
                if header is None:
                    return None
                handle.seek(header[0])
                content = handle.read(min(header[1] - header[0], 96))
                at = 88 if content[:1] == b"\x01" else 76  # width and height, 16.16 fixed point
                if len(content) < at + 8:
                    return None
                width, height = (value >> 16 for value in struct.unpack(">II", content[at:at + 8]))
                return (width, height) if width and height else None
    except OSError:
        return None
    return None


def is_too_short(lasts: float, seconds: float, clips: int = 1) -> bool:
    """Whole frames and audio blocks never add up to the plan exactly: up to a frame is lost with every clip, and a recording
    can end a little before the time its header names. A stopped render lacks more than that."""
    allowed = min(seconds / 4, 0.5 + 0.04 * clips) + seconds * 0.01
    return lasts + allowed < seconds


def piece_seconds(source: Path, start: float, end: float, lasts: float) -> float:
    """How long the picture of a piece copied from ``source`` (from ``start`` to ``end``) has to last. A copy holds the
    picture of its whole range. The picture of a recording can end a little before the length its header names (``lasts``),
    and the picture of a piece from its end then ends there too. A picture that ends far earlier is not taken as the
    measure: a copy of it lacks what the range asks for."""
    picture = picture_seconds(source)
    if picture and not is_too_short(picture, lasts):
        end = min(end, picture)
    return max(0.0, end - start)


@lru_cache(maxsize=4096)
def _inspected(path: str, size: int, modified_at_ns: int, inode: int) -> tuple[str | None, float | None]:
    """The problem of the file, and how long its picture lasts. The other values say which file it is: one that takes its
    place can have the same size, and on Linux also the same time if both were written within a few milliseconds."""
    if size == 0:
        return "empty", None
    with open(path, "rb") as handle:
        start = handle.read(189)
        if start.startswith(_OTHER_CONTAINERS) or (start[:1], start[188:]) == (b"\x47", b"\x47"):  # the last one is ts
            return None, None
        index = None
        media = fragmented = False
        for kind, begin, end in _boxes(handle, 0, size):
            if kind not in _PARTS:
                if begin <= 16:  # the file does not even start like an MP4
                    return "unreadable", None
                break  # other data after the video
            if end > size:
                return "cut_off", None
            if kind == b"moov":
                index = (begin, end)
            media = media or kind == b"mdat"
            fragmented = fragmented or kind == b"moof"
        if index is None:  # it is written last, when everything else is complete
            return "unreadable", None
        if not media:
            return "cut_off", None
        pictures = []  # (samples, seconds) of each video track, in the order of the index
        for kind, begin, end in _boxes(handle, *index):
            if kind != b"trak":
                continue
            handler, samples, lasts = _track(handle, begin, end)
            if handler == b"vide" and (samples or fragmented):
                pictures.append((samples, lasts))
        if not pictures:
            return "no_picture", None
        if fragmented:
            return None, None
        lasts = max(pictures, key=lambda track: track[0])[1]  # the first of those with the most samples
        return None, lasts or None


def _boxes(handle: BinaryIO, position: int, limit: int) -> Iterator[tuple[bytes, int, int]]:
    """The parts between two places of the file: their kind, and where their content begins and ends. Only the last one can
    end behind ``limit``."""
    while position + 8 <= limit:
        handle.seek(position)
        header = handle.read(16)
        if len(header) < 8:
            return
        length, kind = struct.unpack(">I4s", header[:8])
        begin = position + 8
        if length == 1 and len(header) == 16:
            length, begin = struct.unpack(">Q", header[8:])[0], position + 16
        elif length == 0:  # up to the end of the file
            length = limit - position
        if position + length < begin:
            yield b"", begin, begin  # no MP4 has this
            return
        yield kind, begin, position + length
        position += length


def _track(handle: BinaryIO, begin: int, end: int) -> tuple[bytes, int, float | None]:
    """What a track holds (``vide``, ``soun``, ...), how many samples, and for how many seconds."""
    handler, samples, lasts = b"", 0, None
    places = [(begin, end)]
    while places:
        for kind, begin, end in _boxes(handle, *places.pop()):
            if kind in (b"mdia", b"minf", b"stbl"):
                places.append((begin, end))
            elif kind in (b"mdhd", b"hdlr", b"stsz", b"stz2"):
                handle.seek(begin)
                content = handle.read(min(end - begin, 36))
                if kind == b"hdlr":
                    handler = handler or content[8:12]  # a second one belongs to a part of the track
                elif kind in (b"stsz", b"stz2") and len(content) >= 12:
                    samples = int.from_bytes(content[8:12], "big")
                elif kind == b"mdhd":
                    lasts = _seconds(content)
    return handler, samples, lasts


def _seconds(mdhd: bytes) -> float | None:
    wide = mdhd[:1] == b"\x01"
    scale, duration = (mdhd[20:24], mdhd[24:32]) if wide else (mdhd[12:16], mdhd[16:20])
    if len(duration) < (8 if wide else 4) or not any(scale) or set(duration) == {0xFF}:
        return None
    return int.from_bytes(duration, "big") / int.from_bytes(scale, "big")


# ----- names of unfinished videos -----

def is_unfinished(relative_name: str) -> bool:
    """Whether a file of a job is one that a render or an export is still writing, or had to leave behind."""
    parts = relative_name.split("/")
    name = parts[-1]
    return name.startswith((_UNFINISHED, ".partial-")) or name == "rendering.mp4" or any(part.startswith(".render_segments") for part in parts[:-1])


@contextmanager
def unfinished(output: Path) -> Iterator[Path]:
    """A name of its own beside ``output`` to write a video to, for this attempt only. Whoever finishes it moves it to
    ``output``; whatever is still there at the end is removed, and no other file is touched."""
    path = output.with_name(f"{_UNFINISHED}{uuid.uuid4().hex[:8]}-{output.name}")
    try:
        yield path
    finally:
        remove_file(path)


def remove_file(path: Path) -> bool:
    """Remove a file of one's own. On Windows a program that was just stopped can hold it for a moment."""
    for attempt in range(10):
        try:
            path.unlink(missing_ok=True)
            return True
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
        except OSError:
            break
    return not os.path.lexists(path)
