"""The record beside a rendered video: which pieces of the recording it plays, and when.

A record names its video by size and time, so it never speaks for another file with the same name. A new video takes the
place of the last one only when it is complete, and its record with it (``put_in_place``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from stat import S_ISREG
from typing import Any

from .io_utils import read_json_file, write_json_atomic
from .timeline_mapping import TimelineSpan, timeline_spans

_LOG = logging.getLogger(__name__)

_SIDECARS = {
    'review.mp4': 'review_timeline_map.json',
    'final.mp4': 'final_timeline_map.json',
    'web_preview.mp4': 'web_preview_timeline_map.json',
}
# Other renders of the cut plan: translated videos, and one video for each further platform.
_TRANSLATED = re.compile(r'final_translated_\w+\.mp4')
_TIMING_FIELDS = ('source_start', 'source_end', 'output_start', 'output_end')
# How long a finished video waits for another program, such as a player, to let go of the one it replaces.
REPLACE_WAIT_SECONDS = 20.0
# How long it waits for one that has the record of the last video open, such as a backup or a virus scanner.
RECORD_WAIT_SECONDS = 5.0
# File times to try, in ms from its own, for a finished video that has the size and time of another one. Some file systems
# count in steps of 2 s. Previews, packages and segments are made from the final or the review video, and packages and
# segments of older versions note its time in whole seconds: it gets a later one, so that what was made from the last video
# is outdated. Any other video gets an earlier one, so that it never looks newer than a video that is rendered next.
_LATER, _EARLIER = (1000, 2000, 4000), (-1, -20, -1000, -2000, -4000)


def _sidecar(media: Path) -> str | None:
    if media.name in _SIDECARS:
        return _SIDECARS[media.name]
    if _TRANSLATED.fullmatch(media.name) or (media.parent.name == 'variants' and media.suffix == '.mp4'):
        return f'{media.stem}_timeline_map.json'
    return None


def timeline_map_path(media: Path) -> Path:
    media = Path(media)
    sidecar = _sidecar(media)
    if sidecar is None:
        raise ValueError(f'unsupported media name: {media.name}')
    return media.with_name(sidecar)


def media_identity(media: Path, *, name: str | None = None) -> dict | None:
    """How a record names its video. ``name`` is the one the file is going to have, if it has another one now."""
    media = Path(media)
    name = name or media.name
    if _sidecar(media.with_name(name)) is None:
        return None
    try:
        stat = media.stat()
    except (OSError, ValueError):
        return None
    if not S_ISREG(stat.st_mode) or stat.st_size <= 0:
        return None
    return {
        'name': name,
        'size_bytes': stat.st_size,
        'modified_at_ns': str(stat.st_mtime_ns),
    }


def _span_to_dict(span: TimelineSpan) -> dict[str, float]:
    return {field: getattr(span, field) for field in _TIMING_FIELDS}


def _is_valid_payload(payload: Any, identity: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get('version') != 1 or payload.get('media') != identity:
        return False
    spans = payload.get('spans')
    if not isinstance(spans, list) or not spans:
        return False
    for span in spans:
        if not isinstance(span, dict) or set(span) != set(_TIMING_FIELDS):
            return False
        if not all(
            isinstance(span[field], (int, float))
            and not isinstance(span[field], bool)
            and math.isfinite(span[field])
            for field in _TIMING_FIELDS
        ):
            return False
    return True


def read_timeline_map(media: Path) -> dict | None:
    identity = media_identity(media)
    if identity is None:
        return None
    try:
        payload = read_json_file(timeline_map_path(media))
    except (OSError, ValueError, TypeError):
        return None
    return _record_of(identity, payload)


def _record_of(identity: dict, payload: dict | None) -> dict | None:
    """What the content of a record file says about the video of this identity."""
    # While one video replaces another, and after a program that ended in that moment, the file holds the records of both.
    for record in (payload, (payload or {}).get('previous')):
        if _is_valid_payload(record, identity):
            return {key: value for key, value in record.items() if key != 'previous'}
    return None


def final_video_is_vertical(job_dir: Path) -> bool | None:
    """The layout the final video was last rendered in, also after saved edits removed that video; None if not recorded."""
    final = Path(job_dir) / 'final.mp4'
    vertical = (read_timeline_map(final) or read_json_file(timeline_map_path(final)) or {}).get('vertical')
    return vertical if isinstance(vertical, bool) else None


def clip_record(clips: Iterable[dict[str, Any]], *, vertical: bool | None = None) -> dict[str, Any]:
    """What the record of a video made from these clips says about them."""
    record: dict[str, Any] = {'spans': [_span_to_dict(span) for span in timeline_spans(clips)]}
    return record if vertical is None else {**record, 'vertical': vertical}


def put_in_place(finished: Path, output: Path, record: dict[str, Any] | None, *, check: Callable[[], None] = lambda: None) -> None:
    """Make a finished video the one named ``output``, and ``record`` the record of its clips (None if they are not known).

    Two files cannot be replaced in one step. The new record is written first and keeps the one of the video that is still
    there, so the video in place is described by its own record at any moment. If the video cannot be replaced, the last
    one stays, with its record. ``check`` is called while waiting and can raise to give up."""
    before = None if record is None and _sidecar(output) is None else _content_before(output, check)
    _tell_apart(finished, output, record, before)
    with suppress(PermissionError), finished.open('r+b') as handle:
        os.fsync(handle.fileno())  # its content is on the disk before it takes the place of a good video
    if record is None:
        _replace(finished, output, check)  # the record of the last video does not fit this one, so nothing is claimed
        return
    path = timeline_map_path(output)
    payload = {'version': 1, 'media': media_identity(finished, name=output.name), **record}
    in_place = media_identity(output)
    previous = in_place and _record_of(in_place, before)
    try:
        write_json_atomic(path, {**payload, 'previous': previous} if previous else payload)
        _replace(finished, output, check)
    except BaseException as exc:
        with suppress(OSError):
            if before is None:
                path.unlink(missing_ok=True)
            else:  # in one step: on a full disk the new record stays, which knows the last video too
                write_json_atomic(path, before)
        if isinstance(exc, OSError):
            raise RuntimeError(f'The finished {output.name} could not be saved: {exc.strerror}. The last video was kept.') from exc
        raise
    identity = media_identity(output)  # some network drives round the time of a file
    if identity is not None and (previous or identity != payload['media']):
        try:
            write_json_atomic(path, {**payload, 'media': identity})
        except OSError:
            _LOG.warning('unable to update timeline map %s', path, exc_info=True)


def _content_before(output: Path, check: Callable[[], None]) -> dict | None:
    """What the record file of ``output`` holds before anything changes; None if there is none, or if it is broken. One that
    cannot be read now may still know the last video, or fit the new one: it is waited for, and then this raises."""
    path = timeline_map_path(output)
    deadline = time.monotonic() + RECORD_WAIT_SECONDS
    while True:
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
            return payload if isinstance(payload, dict) else None
        except (FileNotFoundError, ValueError):
            return None
        except OSError as exc:
            if time.monotonic() >= deadline:
                problem = 'is open in another program' if isinstance(exc, PermissionError) else f'cannot be read ({exc.strerror})'
                raise RuntimeError(
                    f'{path.name} {problem}, so the new {output.name} did not replace the last one. '
                    'The last video was kept. Render it again when that file can be read.'
                ) from exc
        check()
        time.sleep(0.1)


def _tell_apart(finished: Path, output: Path, record: dict[str, Any] | None, before: dict | None) -> None:
    """Give a finished video another file time if a record would take it for another video, because both have the same size
    and time: for the one still in place or, when nothing is known about its own clips, for any the record file knew before.
    Raises if it cannot get another time; nothing in the job has changed then."""
    def is_mistaken() -> bool:
        identity = media_identity(finished, name=output.name)
        if identity is None:
            return False
        return _record_of(identity, before) is not None if record is None else identity == media_identity(output)

    if not is_mistaken():
        return
    stat = finished.stat()
    with suppress(OSError):
        for step in _LATER if output.name in ('final.mp4', 'review.mp4') else _EARLIER:
            os.utime(finished, ns=(stat.st_atime_ns, stat.st_mtime_ns + step * 1_000_000))
            if not is_mistaken():  # asked again, as the file system may have rounded it
                return
    raise RuntimeError(
        f'The finished {output.name} has the same size and time as an earlier video and could not be given another time. '
        'The last video was kept. Render it again.'
    )


def _replace(finished: Path, output: Path, check: Callable[[], None]) -> None:
    deadline = time.monotonic() + REPLACE_WAIT_SECONDS
    while True:
        try:
            os.replace(finished, output)
            return
        except PermissionError as exc:  # on Windows, as long as another program has the last video open
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f'{output.name} is open in another program, so the new video could not replace it. '
                    'The last video was kept. Close that program and render again.'
                ) from exc
        check()
        time.sleep(0.2)
