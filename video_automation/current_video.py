"""Whether a job's rendered video still shows the clips its cut plan keeps.

A new plan does not remove the video of the last one: rerunning "Plan cuts", or stopping a run before its render begins,
leaves it in the job folder. What a video shows is proved only by its timeline map (``render_timeline_map``): the pieces of the recording it
plays, in their order. That the file exists, is new or has the right duration proves nothing. A video is refused when it is
known to show other clips. When that cannot be told it is used as before: videos of older versions and copied files have no
valid map, and imported jobs may have no plan.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .cuts_version import read_cuts_snapshot, require_kept_clips
from .render_timeline_map import read_timeline_map
from .timeline_mapping import kept_clips, timeline_spans

RENDER_OUTDATED_MESSAGE = "The video does not match the current clips. Render it again."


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


def preferred_video(job_dir: Path) -> Path | None:
    """The video a job delivers: final.mp4, or review.mp4 when there is none. A newer review.mp4 does not stand in for
    an outdated final.mp4, which is what people publish."""
    for name in ("final.mp4", "review.mp4"):
        path = job_dir / name
        if path.exists() and path.stat().st_size > 0:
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


def require_current_video(job_dir: Path) -> Path | None:
    """The video to deliver (None if nothing is rendered). Raises when the plan keeps nothing, or when the video is known
    to show other clips than it keeps."""
    require_kept_clips(job_dir)
    if video_is_outdated(job_dir):
        raise RuntimeError(RENDER_OUTDATED_MESSAGE)
    return preferred_video(job_dir)
