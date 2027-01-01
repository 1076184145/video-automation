from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import Settings
from .current_video import damage_of, preferred_video, shows_plan, source_spans
from .cuts import summarize_words
from .cuts_version import read_cuts_snapshot
from .events import publish_event
from .io_utils import read_json_file, write_json_atomic, write_text_atomic
from .jobs import Job, load_job
from .path_security import nofollow_stat, public_webhook_plan, walk_regular_files, require_regular_artifacts
from .kept_text import KeptText
from .project_exports import MANIFEST_NAME, TARGETS, export_is_current
from .publish import package_is_of_current_video
from .queue_worker import process_is_alive
from .segments import current_segments
from .subtitle_translation import translation_problem
from .timeline_mapping import _coerce_seconds
from .transcript_edits import with_word_times
from .video_check import is_unfinished


TERMINAL_JOB_STATUSES = frozenset({"needs_review", "done", "failed", "canceled"})


def job_is_terminal(job: Job) -> bool:
    return job.status in TERMINAL_JOB_STATUSES


def job_runtime_state(
    job_status: str,
    queue_item: dict[str, Any] | None,
    pipeline_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    queue_status = str((queue_item or {}).get("status") or "")
    # Queue ownership remains authoritative until cancellation is acknowledged.
    queue_active = queue_status in {"pending", "paused", "running"}
    latest_run = pipeline_runs[0] if pipeline_runs else None
    pipeline_pid = safe_int((latest_run or {}).get("worker_pid"))
    pipeline_active = bool(
        latest_run
        and latest_run.get("status") == "running"
        and pid_is_alive(pipeline_pid)
    )
    terminal = job_status in TERMINAL_JOB_STATUSES
    # Queue ownership is authoritative even if job.json temporarily contains
    # a terminal projection while the worker finishes its acknowledgement.
    active = queue_active or (not terminal and pipeline_active)
    stale = not terminal and not active
    queue_summary = None
    if queue_item is not None:
        payload = queue_item.get("payload") if isinstance(queue_item.get("payload"), dict) else {}
        queue_summary = {
            "id": queue_item.get("id"),
            "status": queue_status,
            "worker_pid": queue_item.get("worker_pid"),
            "heartbeat_at": queue_item.get("heartbeat_at"),
            "cancel_requested": bool(queue_item.get("cancel_requested")),
            # A command (a package, segments, a translated video) that failed leaves the job as it was: its reason is
            # shown with the job, and not only in the queue.
            "command": str(payload.get("_command") or ""),
            "error": str(queue_item.get("error") or "") if queue_status == "failed" else "",
        }
    return {
        "active": active,
        "stale": stale,
        "can_cancel": not terminal
        and not bool((queue_item or {}).get("cancel_requested"))
        and (active or stale),
        "can_delete": not active and (terminal or stale),
        "queue": queue_summary,
        "pipeline": {
            "id": latest_run.get("id"),
            "status": latest_run.get("status"),
            "worker_pid": latest_run.get("worker_pid"),
        }
        if latest_run
        else None,
    }


def pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    return process_is_alive(pid)


def job_feedback(job_dir: Path) -> dict[str, Any]:
    try:
        require_regular_artifacts(job_dir, ("feedback.json",))
    except (OSError, ValueError):
        return {"items": [], "warning": "Feedback artifact is not a regular local file."}
    return read_json_file(job_dir / "feedback.json") or {"items": []}


def save_clip_feedback(job_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    action = bounded_text(payload.get("action"), 20)
    if action not in {"accepted", "rejected", "clear"}:
        raise ValueError("action must be accepted, rejected, or clear")
    clip_key = bounded_text(payload.get("clip_key"), 120)
    if not clip_key:
        raise ValueError("clip_key is required")
    require_regular_artifacts(job_dir, ("feedback.json",))
    current = job_feedback(job_dir)
    items = current.get("items") if isinstance(current.get("items"), list) else []
    items = [item for item in items if isinstance(item, dict) and item.get("clip_key") != clip_key]
    if action != "clear":
        items.append({
            "clip_key": clip_key,
            "action": action,
            "index": safe_int(payload.get("index")),
            "start": safe_float(payload.get("start")),
            "end": safe_float(payload.get("end")),
            "reason": bounded_text(payload.get("reason"), 200),
            "text": bounded_text(payload.get("text"), 500),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
    result = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "items": items[-1000:],
    }
    write_json_atomic(job_dir / "feedback.json", result)
    return result


def record_transcript_preferences(
    repository: Any,
    job_name: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> int:
    """Record explicit text edits only; timing changes are not preference signals. Segments with the same times belong
    together: one that was divided or removed moves the others in the list."""
    before_segments = before.get("segments") if isinstance(before.get("segments"), list) else []
    after_segments = after.get("segments") if isinstance(after.get("segments"), list) else []
    earlier = {_segment_times(segment): segment for segment in before_segments if isinstance(segment, dict)}
    recorded = 0
    for current in after_segments:
        previous = earlier.get(_segment_times(current)) if isinstance(current, dict) else None
        if previous is None:
            continue
        previous_text = str(previous.get("text") or "").strip()
        current_text = str(current.get("text") or "").strip()
        if not previous_text or not current_text or previous_text == current_text:
            continue
        repository.record(
            "subtitle_correction",
            {"before": previous_text[:500], "after": current_text[:500]},
            job_name=job_name,
        )
        recorded += 1
    return recorded


def _segment_times(segment: dict[str, Any]) -> tuple[float | None, float | None]:
    return safe_float(segment.get("start")), safe_float(segment.get("end"))


def bounded_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def safe_float(value: Any) -> float | None:
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Everything made from the cut plan. The rest comes from the recording or its transcript, or has a plan of its own
# (highlight.mp4).
_CUT_PLAN_OUTPUT = re.compile(
    r"(final|review|web_preview|final_translated_\w+)(\.mp4|_timeline_map\.json)|web_preview\.json"
    r"|(final_)?render_preview\.json|render_review\.ps1|subtitles_clipped(_\w+)?\.ass|subtitles_translated_\w+_clipped\.ass"
    r"|segments_manifest\.json|publish_package\.json|publish_extension_manifest\.json|project_export_manifest\.json"
    r"|(segments|variants|publish_packages|project_exports)/.+"
)
# What that output is made from, and the one rendered video that is not.
_OUTPUT_SOURCES = ("cuts.json", "transcript.json", "highlight.mp4")
_VIDEO_OF_THE_PLAN = re.compile(r"((?:final|review|web_preview|final_translated_\w+|variants/\w+))(?:\.mp4|_timeline_map\.json)")
_TRANSLATED_FILE = re.compile(r"(final|transcript|subtitles)_translated_(zh|en|ko|ja)(?:_clipped|_timeline_map)?\.\w+")
_SAVED_TRANSLATION = re.compile(r"transcript_translated_(zh|en|ko|ja)\.json")
LISTED_WARNINGS = 12  # lines of a translation named in a job; more are only counted
_EXPORT_FILE = re.compile(r"project_exports/(premiere|jianying)(?:_package)?/.+")
_SEGMENT_FILE = re.compile(r"segments_manifest\.json|segments/.+")
_PACKAGE_FILE = re.compile(r"publish_package\.json|publish_extension_manifest\.json|publish_packages/.+")
FileId = tuple[int, int]  # inode and ctime: when the file was last changed or moved (on Windows: when it was created)
FileIdentity = tuple[str, int, int, FileId]


def _identity(file: dict[str, Any], file_ids: dict[str, FileId]) -> FileIdentity:
    """What tells one file of ``job_files`` from another: name, time, size and file id. The app replaces these files and
    does not write into them, so other content has another id, also when its size and time are the same. The inode alone
    is not enough for an id: Linux soon gives the one of a deleted file to a new file. Its ctime is another one then."""
    return file["name"], int(file["modified_at_ns"]), file["size_bytes"], file_ids[file["name"]]


def _content_hash(path: Path) -> str:
    """Names the content of a small file; empty if there is none, or if it cannot be read at the moment."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


@lru_cache(maxsize=4096)
def _earlier_output(job_dir: Path, outputs: tuple[FileIdentity, ...], _exports: str) -> dict[str, str]:
    """Which output does not belong to the clips the cut plan keeps now, and why: ``cut_plan_empty``, ``render_outdated``,
    or ``export_outdated`` for a project folder of another plan, transcript or video while the job's video is current.
    A video file that is damaged is ``render_invalid``, also when there is no plan.

    ``outputs`` holds the identity of the files in _OUTPUT_SOURCES and of every file made from the plan, and
    ``_exports`` the hash of the export manifest. Listings ask for every job each time; the files are read again only
    after one of them changed. Two exports in a row can leave manifests of the same size and time (Linux counts file times
    in steps of a few milliseconds), and then only the file id or the content tells them apart.
    """
    written = {name: modified_at_ns for name, modified_at_ns, _, _ in outputs}
    damaged = {name: "render_invalid" for name in written if name.endswith(".mp4") and damage_of(job_dir / name)}
    try:
        cuts = read_cuts_snapshot(job_dir).cuts
    except ValueError:
        return damaged
    if cuts is None or "cuts.json" not in written:
        return damaged
    output = [name for name in written if name not in _OUTPUT_SOURCES]
    if cuts.get("clips") == []:
        return {**damaged, **dict.fromkeys(output, "cut_plan_empty")}
    video = preferred_video(job_dir)
    outdated = video is not None and (video.name in damaged or shows_plan(video, cuts) is False)

    def after_the_plan(name: str) -> bool:
        return written[name] >= written["cuts.json"]

    def made_from_video(manifest: str, check: Callable[[Path], bool]) -> bool | None:
        if manifest not in written:
            return None
        return after_the_plan(manifest) if video is None else not outdated and check(video)

    segments = made_from_video("segments_manifest.json", lambda video: bool(current_segments(job_dir, video)))
    package = made_from_video("publish_package.json", lambda _video: package_is_of_current_video(job_dir))

    exports = {target: export_is_current(job_dir, target) for target in TARGETS} if MANIFEST_NAME in written else {}

    def is_current(name: str) -> bool:
        known = segments if _SEGMENT_FILE.fullmatch(name) else package if _PACKAGE_FILE.fullmatch(name) else None
        if match := _EXPORT_FILE.fullmatch(name):
            known = exports.get(match[1])
        elif name == MANIFEST_NAME:  # it lists both folders
            known = True if True in exports.values() else False if None not in exports.values() else None
        if match := _VIDEO_OF_THE_PLAN.fullmatch(name):
            known = shows_plan(job_dir / f"{match[1]}.mp4", cuts)
            # Saving the clips or the transcript removes final.mp4 and review.mp4, but not the copies and versions of them,
            # which show the words from before the save. (A translated video is compared with its translation.)
            if video is None and not match[1].startswith("final_translated_"):
                known = known is not False and after_the_plan(name)
        # Without a record of its own, only what was written after the clips changed can belong to them.
        return known if known is not None else (video is not None and not outdated) or after_the_plan(name)

    if not source_spans(cuts):
        return {**damaged, **{name: "cut_plan_empty" for name in output if not is_current(name)}}

    def reason(name: str) -> str:
        return "render_outdated" if outdated or not name.startswith("project_export") else "export_outdated"

    return {**{name: reason(name) for name in output if not is_current(name)}, **damaged}


@lru_cache(maxsize=4096)
def _outdated_translations(job_dir: Path, files: tuple[FileIdentity, ...]) -> dict[str, str]:
    """Which translated captions and videos do not belong to the present transcript and translation, and why (a key of
    TRANSLATION_PROBLEMS). ``files`` holds the identity of those files and of transcript.json."""
    written = {name: modified_at_ns for name, modified_at_ns, _, _ in files}
    result: dict[str, str] = {}
    for language in ("zh", "en", "ko", "ja"):
        translated = written.get(f"transcript_translated_{language}.json")
        if translated is None:  # nothing is known about the text of files without their translation
            continue
        problem = translation_problem(job_dir, language)
        for name, modified_at_ns in written.items():
            match = _TRANSLATED_FILE.fullmatch(name)
            if not match or match[2] != language:
                continue
            if problem:
                result[name] = problem
            elif match[1] == "final" and modified_at_ns < translated:  # translated again after this video was rendered
                result[name] = "translation_outdated"
    return result


def job_files(job_dir: Path, file_ids: dict[str, FileId] | None = None) -> list[dict[str, Any]]:
    """The files of a job, without videos that are still being written. Output that was made from other clips than the plan
    keeps now, or from another text, and damaged videos have ``from_earlier_plan`` set, and ``earlier_reason`` (see
    ``_earlier_output`` and ``_outdated_translations``). ``file_ids`` is filled with the id of every file, for
    ``translation_warnings``; the answers of the API do not carry it."""
    if not job_dir.exists():
        return []
    files: list[dict[str, Any]] = []
    file_ids = {} if file_ids is None else file_ids
    # Jobs change while they are listed: atomic writes rename their temp files into place and renders
    # remove their work folders. os.walk skips a folder that is gone by the time it is read, and an
    # entry that vanished after it was listed is skipped, instead of failing the whole listing.
    # Review screenshots, archives and exports have their own exact-file
    # capability requests. Never scan or bulk grant these potentially large trees.
    review_dirs = frozenset({"review_exports"} | {
        f"{stem}.review.{suffix}"
        for stem in ("final", "review", "web_preview")
        for suffix in ("frames", "history")
    })
    listed = walk_regular_files(job_dir, exclude_root_dirs=review_dirs)
    for path in sorted(listed):
        relative_name = str(path.relative_to(job_dir)).replace("\\", "/")
        if is_unfinished(relative_name):
            continue
        if path.name.casefold() == "webhook_plan.json" and not public_webhook_plan(path):
            continue
        try:
            stat = nofollow_stat(path)
        except (OSError, ValueError):
            continue
        files.append({
            "name": relative_name,
            "path": str(path),
            "size_bytes": stat.st_size,
            "modified_at": int(stat.st_mtime),
            "modified_at_ns": str(stat.st_mtime_ns),
        })
        file_ids[relative_name] = stat.st_ino, stat.st_ctime_ns
    outputs = tuple(
        _identity(file, file_ids) for file in files
        if file["name"] in _OUTPUT_SOURCES or _CUT_PLAN_OUTPUT.fullmatch(file["name"])
    )
    translations = tuple(
        _identity(file, file_ids) for file in files
        if file["name"] == "transcript.json" or _TRANSLATED_FILE.fullmatch(file["name"])
    )
    try:
        earlier = {
            **_outdated_translations(job_dir, translations),
            **_earlier_output(job_dir, outputs, _content_hash(job_dir / MANIFEST_NAME)),
        }
    except OSError:  # an input is being replaced; the next listing tells
        earlier = {}
    for file in files:
        if file["name"] in earlier:
            file.update(from_earlier_plan=True, earlier_reason=earlier[file["name"]])
    return files


def translation_warnings(
    job_dir: Path, files: list[dict[str, Any]], file_ids: dict[str, FileId], settings: Settings,
) -> dict[str, dict[str, Any]]:
    """For each language, the lines of the saved translation to check in the video, because nobody can tell which of their
    words were cut out (see ``kept_text``). ``files`` and ``file_ids`` come from ``job_files``; a translation of an earlier
    transcript is not used and says nothing."""
    sources = tuple(
        _identity(file, file_ids) for file in files
        if (file["name"] == "cuts.json" or _SAVED_TRANSLATION.fullmatch(file["name"])) and not file.get("from_earlier_plan")
    )
    return _translation_warnings(job_dir, sources, settings.subtitle_min_duration_seconds) if len(sources) > 1 else {}


@lru_cache(maxsize=1024)
def _translation_warnings(job_dir: Path, sources: tuple[FileIdentity, ...], min_duration: float) -> dict[str, dict[str, Any]]:
    kept = KeptText(read_json_file(job_dir / "cuts.json") or {})
    result = {}
    for name, *_ in sources:
        language = _SAVED_TRANSLATION.fullmatch(name)
        segments = (read_json_file(job_dir / name) or {}).get("segments") if language else None
        lines = kept.uncertain_lines(segments, min_duration=min_duration) if isinstance(segments, list) else []
        if language and lines:
            result[language[1]] = {"count": len(lines), "lines": lines[:LISTED_WARNINGS]}
    return result


def speech_was_removed(job_dir: Path, cuts: dict[str, Any] | None) -> bool:
    """Whether the edited video leaves out speech. A title written before may tell what was said there, so the page does not
    offer it. ``covers`` decides the same way which saved texts it uses."""
    if not cuts:
        return False
    # The plan says how long the recording is. Only one that does not needs the end of the transcript.
    transcript = None if _coerce_seconds(cuts.get("duration_seconds")) else read_json_file(job_dir / "transcript.json")
    try:
        kept = KeptText(cuts, transcript)
        return bool(kept.clips and kept.speech_cut)
    except (OverflowError, ValueError):  # times that are no times, in a damaged plan: nobody can tell
        return True


def string_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return None


def publish_job_dir_event(job_dir: Path) -> None:
    job = load_job(job_dir / "job.json")
    if job is not None:
        publish_event("job", job.to_dict())


def update_transcript_from_editor(job_dir: Path, segments: list[dict[str, Any]]) -> dict[str, Any]:
    """Write the edited segments. The editor sends their times and text; word times and the rest stay, see
    ``transcript_edits``. A save that changes nothing leaves the transcript as it was."""
    if not isinstance(segments, list):
        raise RuntimeError("segments must be a list")
    current = read_json_file(job_dir / "transcript.json") or {}
    payload = dict(current) if isinstance(current, dict) else {}
    normalized = with_word_times(validate_transcript_segments(segments), payload.get("segments"))
    if normalized != payload.get("segments"):
        payload["segments"] = normalized
        payload["edited_in_web"] = True
        if isinstance(payload.get("text"), str):
            payload["text"] = "\n".join(segment["text"] for segment in normalized if segment["text"])
    write_json_atomic(job_dir / "transcript.json", payload)
    write_text_atomic(
        job_dir / "transcript.txt",
        "\n".join(segment["text"] for segment in normalized if segment["text"]).strip() + "\n",
    )
    write_text_atomic(job_dir / "transcript.srt", segments_to_srt(normalized))
    return payload


def validate_transcript_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for index, segment in enumerate(segments, start=1):
        if not isinstance(segment, dict):
            raise RuntimeError(f"transcript segment {index} is invalid")
        try:
            start = round(max(0.0, float(segment["start"])), 3)
            end = round(max(start, float(segment["end"])), 3)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"transcript segment {index} start/end is invalid") from exc
        value = dict(segment)
        value["start"] = start
        value["end"] = end
        value["text"] = str(segment.get("text") or "").strip()
        normalized.append(value)
    return sorted(normalized, key=lambda item: (float(item["start"]), float(item["end"])))


def transcript_summary(transcript: dict[str, Any]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    segments = transcript.get("segments") if isinstance(transcript, dict) else []
    if not isinstance(segments, list):
        return summary
    for segment in segments[:200]:
        if not isinstance(segment, dict):
            continue
        words = segment.get("words")
        summary.append({
            "start": segment.get("start"),
            "end": segment.get("end"),
            "text": str(segment.get("text", "")).strip(),
            **({"words": summarize_words(words)} if isinstance(words, list) and words else {}),
        })
    return summary


def segments_to_srt(segments: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for index, segment in enumerate(segments, start=1):
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        blocks.append(
            f"{index}\n"
            f"{srt_time(float(segment['start']))} --> {srt_time(float(segment['end']))}\n"
            f"{text}\n"
        )
    return "\n".join(blocks)


def srt_time(seconds: float) -> str:
    milliseconds = int(round(max(0.0, seconds) * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def remove_render_outputs(job_dir: Path) -> None:
    for name in [
        "review.mp4",
        "final.mp4",
        "render_preview.json",
        "render_review.ps1",
        "final_render_preview.json",
    ]:
        path = job_dir / name
        if path.exists():
            path.unlink()
