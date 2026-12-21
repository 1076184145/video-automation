"""Small MP4 files for tests: whole by their structure, which is what the app reads of a video without FFmpeg.

Every part says its size, the index ("moov") lists a picture track and a sound track with their duration and number of
samples, and the media data holds a text, so that tests can tell two files apart. Nothing in them can be decoded; a test
that needs real frames uses FFmpeg. A file that is not whole is written as such: the app checks every video it delivers.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any


def box(kind: bytes, *content: bytes) -> bytes:
    body = b"".join(content)
    return struct.pack(">I4s", len(body) + 8, kind) + body


def track(handler: bytes, seconds: float, samples: int) -> bytes:
    times = box(b"mdhd", bytes(12), struct.pack(">II", 1000, round(seconds * 1000)), bytes(4))
    sizes = box(b"stbl", box(b"stsz", bytes(4), struct.pack(">II", 100, samples)))
    # QuickTime files name a second handler, for the data.
    return box(b"trak", box(b"mdia", times, box(b"hdlr", bytes(8), handler, bytes(13)), box(b"minf", box(b"hdlr", bytes(8), b"url ", bytes(13)), sizes)))


START = box(b"ftyp", b"isom\0\0\2\0")


def index(seconds: float = 8.0, *, picture: float | None = None, sound: float | None = None, samples: int = 240) -> bytes:
    """The index of a video whose picture lasts ``picture`` and whose sound lasts ``sound`` seconds (both ``seconds`` if
    not given; a sound of 0 seconds is none)."""
    tracks = [track(b"vide", seconds if picture is None else picture, samples)]
    if sound != 0:
        tracks.append(track(b"soun", seconds if sound is None else sound, 400))
    return box(b"moov", *tracks)


def mp4(seconds: float = 8.0, text: str = "", *, pad: int = 4000, **lengths: Any) -> bytes:
    """A whole video of ``seconds``, with ``text`` in its media data, filled up to ``pad`` bytes; ``picture=``, ``sound=``
    and ``samples=`` as for ``index``."""
    return START + index(seconds, **lengths) + box(b"mdat", text.encode().ljust(pad, b"\0"))


def mp4_of(clips: Iterable[dict[str, Any]], text: str = "", **options: Any) -> bytes:
    """A whole video of the kept clips, as long as they are together; ``options`` as for ``mp4``."""
    return mp4(round(sum(float(clip["end"]) - float(clip["start"]) for clip in clips if clip.get("keep", True)), 3), text, **options)


def rendered(command: Sequence[Any], text: str = "") -> bytes:
    """What a fake FFmpeg writes for a command of the app: a whole video as long as the one the command makes."""
    return mp4(seconds_made_by(command), text)


def seconds_made_by(command: Sequence[Any]) -> float:
    """How long the video lasts that an FFmpeg command of the app makes: the clips it cuts (picture trims, or ``-t``), or
    else the videos it reads, joined (``-f concat``) or one (another pass over a video)."""
    words = [str(word) for word in command]
    trims = re.findall(r"(?<![a-z])trim=start=([\d.]+):end=([\d.]+)", " ".join(words))
    if trims:
        return round(sum(float(end) - float(start) for start, end in trims), 3)
    if "-t" in words:
        return float(words[words.index("-t") + 1])
    read = Path(words[words.index("-i") + 1])
    parts = re.findall(r"^file '(.+)'$", read.read_text(encoding="utf-8"), re.M) if "concat" in words else [read]
    return round(sum(picture_seconds_of(Path(part).read_bytes()) for part in parts), 3)


def picture_seconds_of(data: bytes) -> float:
    """How long the picture of a video from ``mp4`` lasts (its first track)."""
    at = data.index(b"mdhd") + 4
    scale, duration = struct.unpack(">II", data[at + 12:at + 20])
    return duration / scale


def text_of(data: bytes) -> str:
    """The text in the media data of a video from ``mp4``."""
    return data[data.index(b"mdat") + 4:].rstrip(b"\0").decode()
