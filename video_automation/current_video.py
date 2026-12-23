"""Whether a job's rendered video is whole, and still shows the clips its cut plan keeps.

A new plan does not remove the video of the last one: rerunning "Plan cuts", or stopping the render that follows it, leaves
it in the job folder. What a video shows is proved only by its timeline map (``render_timeline_map``): the pieces of the
recording it plays, in their order. That the file exists, is new or has the right duration proves nothing. A video is refused
when it is known to show other clips. When that cannot be told it is used as before: videos of older versions and copied
files have no valid map, and imported jobs may have no plan.

A damaged file is another matter (``video_check``): it is no video to deliver, whatever is known about its clips.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .cuts_version import read_cuts_snapshot, require_kept_clips
from .render_timeline_map import read_timeline_map
from .timeline_mapping import kept_clips, timeline_spans
from .video_check import is_too_short, picture_seconds, video_problem

RENDER_OUTDATED_MESSAGE = "The video does not match the current clips. Render it again."
RENDER_INVALID_MESSAGE = "The video file is damaged or incomplete. Render it again."


def source_spans(cuts: dict[str, Any]) -> list[tuple[float, float]]:
    """The pieces of the recording a plan keeps, in the order it plays them."""
    return [(span.source_start, span.source_end) for span in timeline_spans(kept_clips(cuts))]


def shows_plan(video: Path, cuts: dict[str, Any] | None) -> bool | None:
    """Whether the video shows the clips the plan keeps now, or None if that cannot be told: an older video has no
    record of its clips, and a missing, broken or empty plan has nothing to compare."""
    clips = cuts.get("clips") if isinstance(cuts, dict) else None
    if not isinstance(clips, list) or not clips:
        return None
    rendered = read_timeline_map(video)
    if rendered is None:
        return None
    return source_spans(cuts) == [(span["source_start"], span["source_end"]) for span in rendered["spans"]]


def damage_of(video: Path) -> str | None:
    """Why the video file is not whole (a key of ``video_check.PROBLEMS``), or None if nothing is known against it. The
    picture of a video with a record of its clips also has to last as long as they do; its sound does not count."""
    spans = (read_timeline_map(video) or {}).get("spans") or []
    return video_problem(video, seconds=spans[-1]["output_end"] if spans else None, clips=len(spans))


def preferred_video(job_dir: Path) -> Path | None:
    """The video a job delivers: final.mp4, or review.mp4 when there is none. A newer review.mp4 does not stand in for
    an outdated or damaged final.mp4, which is what people publish."""
    for name in ("final.mp4", "review.mp4"):
        path = job_dir / name
        if path.is_file():
            return path
    return None


def readable_plan(job_dir: Path) -> dict[str, Any] | None:
    """The job's cut plan, or None if there is none that can be read."""
    try:
        return read_cuts_snapshot(job_dir).cuts
    except (OSError, ValueError):
        return None


def video_is_outdated(job_dir: Path) -> bool:
    """Whether the video the job would deliver is known to show other clips than the plan keeps now."""
    video = preferred_video(job_dir)
    return video is not None and shows_plan(video, readable_plan(job_dir)) is False


def video_is_damaged(job_dir: Path) -> bool:
    """Whether the video the job would deliver is known to be broken or incomplete."""
    video = preferred_video(job_dir)
    return video is not None and damage_of(video) is not None


def require_current_video(job_dir: Path, settings: Any = None) -> Path | None:
    """The video to deliver (None if nothing is rendered). Raises when the plan keeps nothing, or when the video is known
    to be damaged or to show other clips than it keeps.

    Given ``settings``, where a video is handed over, a video whose index does not tell how long its picture lasts (a
    fragmented MP4) is measured by FFprobe if its record says how long it should last. Without such a record, or when
    FFprobe cannot tell either, it is used as before."""
    require_kept_clips(job_dir)
    if video_is_damaged(job_dir):
        raise RuntimeError(RENDER_INVALID_MESSAGE)
    if video_is_outdated(job_dir):
        raise RuntimeError(RENDER_OUTDATED_MESSAGE)
    video = preferred_video(job_dir)
    if settings is not None and video is not None and _picture_falls_short(settings, video):
        raise RuntimeError(RENDER_INVALID_MESSAGE)
    return video


def _picture_falls_short(settings: Any, video: Path) -> bool:
    spans = (read_timeline_map(video) or {}).get("spans") or []
    if not spans or picture_seconds(video) is not None:
        return False  # nothing to compare it with, or damage_of has compared it already
    from . import render  # it uses this module

    lasts = render._probed_picture_seconds(settings, video)
    return lasts is not None and is_too_short(lasts, spans[-1]["output_end"], len(spans))
