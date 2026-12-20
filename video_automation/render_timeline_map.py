from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable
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


def media_identity(media: Path) -> dict | None:
    media = Path(media)
    if _sidecar(media) is None:
        return None
    try:
        stat = media.stat()
    except (OSError, ValueError):
        return None
    if not S_ISREG(stat.st_mode) or stat.st_size <= 0:
        return None
    return {
        'name': media.name,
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


def _publish(media: Path, payload: dict) -> Path | None:
    path = timeline_map_path(media)
    try:
        write_json_atomic(path, payload)
    except OSError:
        _LOG.warning('unable to write timeline map %s', path, exc_info=True)
        return None
    return path


def read_timeline_map(media: Path) -> dict | None:
    identity = media_identity(media)
    if identity is None:
        return None
    try:
        payload = read_json_file(timeline_map_path(media))
    except (OSError, ValueError, TypeError):
        return None
    return payload if _is_valid_payload(payload, identity) else None


def final_video_is_vertical(job_dir: Path) -> bool | None:
    """The layout the final video was last rendered in, also after saved edits removed that video; None if not recorded."""
    vertical = (read_json_file(timeline_map_path(Path(job_dir) / 'final.mp4')) or {}).get('vertical')
    return vertical if isinstance(vertical, bool) else None


def write_clip_timeline_map(media: Path, clips: Iterable[dict[str, Any]], *, vertical: bool | None = None) -> Path | None:
    identity = media_identity(media)
    if identity is None:
        return None
    try:
        spans = [_span_to_dict(span) for span in timeline_spans(clips)]
        if not spans:
            return None
        payload = {'version': 1, 'media': identity, 'spans': spans}
        if vertical is not None:
            payload['vertical'] = vertical
        return _publish(media, payload)
    except (OSError, TypeError, ValueError, AttributeError, KeyError):
        _LOG.warning('unable to build timeline map for %s', media, exc_info=True)
        return None


def copy_proxy_timeline_map(
    source: Path, output: Path, source_map: dict | None
) -> Path | None:
    source = Path(source)
    output = Path(output)
    if output.name != 'web_preview.mp4' or source.name not in {'review.mp4', 'final.mp4'}:
        return None
    if source.parent.resolve() != output.parent.resolve():
        return None
    source_identity = media_identity(source)
    output_identity = media_identity(output)
    if source_identity is None or output_identity is None:
        return None
    if not _is_valid_payload(source_map, source_identity):
        return None
    payload = {
        'version': 1,
        'media': output_identity,
        'spans': source_map['spans'],
    }
    return _publish(output, payload)
