from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .clip_evaluator import clip_windows_fingerprint
from .clip_operations import clip_windows_from_payload
from .clip_state import ClipQualityReport
from .cuts_version import has_empty_cut_plan
from .render_timeline_map import read_timeline_map
from .timeline_mapping import kept_clips, timeline_spans


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _item(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _subtitle_line_counts(path: Path) -> list[int]:
    """Return the rendered line count for every Dialogue event in an ASS file."""
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []

    counts: list[int] = []
    for raw_line in content.splitlines():
        if not raw_line.lstrip().lower().startswith("dialogue:"):
            continue
        fields = raw_line.split(",", 9)
        if len(fields) < 10:
            continue
        # ASS uses \N for a hard line break and \n for a soft line break.
        counts.append(len(re.split(r"\\[Nn]", fields[9])))
    return counts


def _rendered_subtitle_lines(root: Path) -> tuple[Path | None, list[int]]:
    """Read the subtitle track used by the edited render, falling back to source timing."""
    for name in ("subtitles_clipped.ass", "subtitles.ass"):
        path = root / name
        if not path.is_file():
            continue
        counts = _subtitle_line_counts(path)
        if counts:
            return path, counts
    return None, []


@dataclass
class _GateContext:
    root: Path
    policy: dict[str, Any]
    manifest: dict[str, Any]
    transcript: dict[str, Any]
    cuts: dict[str, Any]
    confirm_short_clips: str
    blocking: list[dict[str, Any]]
    advisory: list[dict[str, Any]]
    passed: list[dict[str, Any]]
    short_clips_confirmed: bool = False


def _short_clips(context: _GateContext, final_report: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The short clips a boundary check reported, and whether that is all it reported. Empty when the check is not
    about the current plan."""
    try:
        windows = {window.index: window for window in clip_windows_from_payload(context.cuts)}
        report = ClipQualityReport.from_dict(final_report)
        if report.fingerprint != clip_windows_fingerprint(windows.values()):
            return [], False
        issues = [issue for issue in report.issues if issue.code == "clip_too_short"]
        short = [windows[issue.clip_index] for issue in issues]
    except (KeyError, RuntimeError, TypeError, ValueError):
        return [], False
    clips = [{"clip_index": window.index, "start": window.start, "end": window.end} for window in short]
    return clips, len(issues) == len(report.issues)


def _check_refinement(context: _GateContext) -> None:
    refinement_path = context.root / "clip_refinement.json"
    if not refinement_path.is_file():
        return
    refinement = _read_json(refinement_path)
    refinement_status = str(refinement.get("status") or "invalid")
    final_report = (
        refinement.get("final_report")
        if isinstance(refinement.get("final_report"), dict)
        else {}
    )
    try:
        refinement_score = float(final_report.get("score") or 0.0)
    except (TypeError, ValueError):
        refinement_score = 0.0
    details = {
        "status": refinement_status,
        "stop_reason": str(refinement.get("stop_reason") or ""),
        "score": refinement_score,
    }
    short_clips, nothing_else = _short_clips(context, final_report)
    if refinement_status == "accepted":
        context.passed.append(_item(
            "clip_refinement_passed", "Clip-boundary checks passed.", **details,
        ))
        if short_clips:
            context.advisory.append(_item(
                "short_speech_clips", "Some clips are very short because each holds a short spoken word between two pauses.",
                clips=short_clips,
            ))
    elif short_clips and nothing_else and details["stop_reason"] == "manual_review_required":
        # Only a person can tell whether these clips belong in the video. Their answer holds for this plan and, see
        # _check_render, for a video that is known to be made from it.
        token = str(final_report.get("fingerprint") or "")
        if context.confirm_short_clips == token:
            context.short_clips_confirmed = True
            context.advisory.append(_item("short_clips_confirmed", "The short clips were confirmed.", clips=short_clips))
        else:
            context.blocking.append(_item(
                "short_clips_unconfirmed",
                "Some clips are very short and no speech was confirmed in them. Check that they belong in the video, then confirm them.",
                clips=short_clips, confirm_token=token,
            ))
    else:
        context.blocking.append(_item(
            "clip_refinement_required", "Clip-boundary checks require manual review.", **details,
        ))


def _check_cut_plan(context: _GateContext) -> None:
    # Nothing is rendered from an empty plan, so a video in the folder is from an earlier one.
    if has_empty_cut_plan(context.root):
        context.blocking.append(_item("cut_plan_empty", "The cut plan keeps no clips, so there is no current video to approve."))


def _rendered_from_plan(output: Path, cuts: dict[str, Any]) -> bool | None:
    """Whether the video shows the clips the plan keeps now, or None if that cannot be told: an older video has no
    record of its clips, and a missing, broken or empty plan has nothing to compare."""
    rendered = read_timeline_map(output)
    if rendered is None or not isinstance(cuts.get("clips"), list) or not cuts["clips"]:
        return None
    planned = [(span.source_start, span.source_end) for span in timeline_spans(kept_clips(cuts))]
    return planned == [(span["source_start"], span["source_end"]) for span in rendered["spans"]]


def _check_render(context: _GateContext) -> None:
    output = context.root / "final.mp4"
    if not output.is_file():
        output = context.root / "review.mp4"
    if not output.is_file() or output.stat().st_size < 1:
        context.blocking.append(_item("render_missing", "A final or review video is required."))
        return
    current = _rendered_from_plan(output, context.cuts)
    if current is False or (current is None and context.short_clips_confirmed):
        context.blocking.append(_item("render_outdated", "The video does not match the current clips. Render it again."))
    else:
        context.passed.append(_item("render_ready", "Rendered video is available.", path=str(output)))


def _check_duration(context: _GateContext) -> None:
    duration = float(context.manifest.get("duration_seconds") or 0)
    minimum = float(context.policy.get("duration_min_seconds") or 0)
    maximum = float(context.policy.get("duration_max_seconds") or 0)
    if duration <= 0:
        context.blocking.append(_item("duration_invalid", "Video duration could not be verified."))
    elif (minimum and duration < minimum) or (maximum and duration > maximum):
        context.blocking.append(_item(
            "duration_limit", "Video duration is outside the configured platform range.",
            duration_seconds=duration,
        ))
    else:
        context.passed.append(_item(
            "duration_ok", "Video duration is within the configured range.", duration_seconds=duration,
        ))


def _check_aspect(context: _GateContext) -> None:
    expected_aspect = str(context.policy.get("aspect") or "").strip()
    width = int(context.manifest.get("width") or 0)
    height = int(context.manifest.get("height") or 0)
    if not expected_aspect:
        return
    try:
        expected_width, expected_height = [float(value) for value in expected_aspect.split(":", 1)]
        expected_ratio = expected_width / expected_height
    except (TypeError, ValueError, ZeroDivisionError):
        expected_ratio = 0
    actual_ratio = width / height if width > 0 and height > 0 else 0
    if not actual_ratio or not expected_ratio or abs(actual_ratio - expected_ratio) / expected_ratio > 0.03:
        context.blocking.append(_item(
            "aspect_ratio", "Video aspect ratio does not match the creator kit.",
            expected=expected_aspect,
            actual=f"{width}:{height}" if width and height else "unknown",
        ))
    else:
        context.passed.append(_item("aspect_ratio_ok", "Video aspect ratio matches the creator kit."))


def _check_subtitles(context: _GateContext) -> None:
    max_lines = max(1, int(context.policy.get("subtitle_max_lines") or 2))
    segments = context.transcript.get("segments") if isinstance(context.transcript.get("segments"), list) else []
    subtitle_path, rendered_line_counts = _rendered_subtitle_lines(context.root)
    overflowing = [index for index, count in enumerate(rendered_line_counts) if count > max_lines]
    if overflowing:
        context.blocking.append(_item(
            "subtitle_overflow", "One or more subtitles exceed the configured line limit.",
            event_indexes=overflowing[:50],
            count=len(overflowing),
            maximum_lines=max(rendered_line_counts),
            allowed_lines=max_lines,
            path=str(subtitle_path) if subtitle_path else "",
        ))
    elif rendered_line_counts:
        context.passed.append(_item(
            "subtitles_fit", "Subtitle lines fit the configured limit.",
            maximum_lines=max(rendered_line_counts),
            allowed_lines=max_lines,
            path=str(subtitle_path) if subtitle_path else "",
        ))
    elif segments:
        context.advisory.append(_item(
            "subtitles_unverified",
            "Rendered subtitle lines are unavailable; regenerate the preview before publishing.",
        ))


def _check_cover(context: _GateContext) -> None:
    if not bool(context.policy.get("cover_required", False)):
        return
    cover_names = [
        "cover_selected.jpg", "cover_vertical.jpg", "cover_landscape.jpg",
        "cover_selected.png", "cover_vertical.png", "cover_landscape.png",
    ]
    if not any((context.root / name).is_file() for name in cover_names):
        context.blocking.append(_item("cover_missing", "A selected platform cover is required."))
    else:
        context.passed.append(_item("cover_ready", "Platform cover is available."))


def _check_loudness(context: _GateContext) -> None:
    loudness_min = context.policy.get("loudness_min_lufs")
    loudness_max = context.policy.get("loudness_max_lufs")
    if loudness_min is None and loudness_max is None:
        return
    raw_loudness = context.manifest.get("audio_loudness_lufs")
    if raw_loudness is None:
        context.advisory.append(_item(
            "audio_loudness_missing", "Audio loudness metadata is unavailable; listen before publishing.",
        ))
        return
    loudness = float(raw_loudness)
    below = loudness_min is not None and loudness < float(loudness_min)
    above = loudness_max is not None and loudness > float(loudness_max)
    if below or above:
        context.blocking.append(_item(
            "audio_loudness", "Audio loudness is outside the configured range.", loudness_lufs=loudness,
        ))
    else:
        context.passed.append(_item(
            "audio_loudness_ok", "Audio loudness is within the configured range.", loudness_lufs=loudness,
        ))


def evaluate_quality_gate(
    job_dir: Path | str, policy: dict[str, Any] | None = None, *, confirm_short_clips: str = ""
) -> dict[str, Any]:
    """``confirm_short_clips`` is the ``confirm_token`` of a ``short_clips_unconfirmed`` item the reviewer accepted."""
    root = Path(job_dir)
    context = _GateContext(
        root=root,
        policy=policy if isinstance(policy, dict) else {},
        manifest=_read_json(root / "manifest.json"),
        transcript=_read_json(root / "transcript.json"),
        cuts=_read_json(root / "cuts.json"),
        confirm_short_clips=confirm_short_clips,
        blocking=[],
        advisory=[],
        passed=[],
    )
    for check in (
        _check_cut_plan, _check_refinement, _check_render, _check_duration, _check_aspect,
        _check_subtitles, _check_cover, _check_loudness,
    ):
        check(context)
    status = "blocked" if context.blocking else "advisory" if context.advisory else "passed"
    return {
        "status": status,
        "blocking": context.blocking,
        "advisory": context.advisory,
        "passed": context.passed,
        "checked_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
    }
