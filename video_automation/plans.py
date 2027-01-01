from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import Settings
from .current_video import damage_of, preferred_video
from .io_utils import read_json_file, write_json_atomic


PLATFORM_PRESETS: dict[str, dict[str, Any]] = {
    "douyin": {"resolution": "1080x1920", "max_seconds": 180, "caption_safe_margin": "bottom_220px"},
    "bilibili": {"resolution": "1920x1080", "max_seconds": 600, "caption_safe_margin": "bottom_120px"},
    "youtube_shorts": {"resolution": "1080x1920", "max_seconds": 60, "caption_safe_margin": "bottom_220px"},
}


def _rendered_video(job_dir: Path) -> Path | None:
    video = preferred_video(job_dir)
    return None if video is None or damage_of(video) else video


def generate_platform_export_plan(settings: Settings, job_dir: Path, *, force: bool = False) -> dict[str, Any]:
    output_path = job_dir / "platform_export_plan.json"
    if output_path.exists() and not force:
        cached = read_json_file(output_path)
        if cached is not None:
            return cached
    media = _rendered_video(job_dir)
    payload = {
        "status": "ready" if media else "waiting_for_render",
        "source_video": str(media) if media else "",
        "platforms": [
            {"name": name, **PLATFORM_PRESETS.get(name, {"resolution": "source", "max_seconds": None})}
            for name in settings.export_platforms
        ],
        "notes": [
            "This is an export contract. Platform-specific rendering can consume this plan later.",
            "Use final.mp4 when available; otherwise review.mp4 is the preview source.",
        ],
    }
    write_json_atomic(output_path, payload)
    return payload


def generate_bgm_mix_plan(settings: Settings, job_dir: Path, *, force: bool = False) -> dict[str, Any]:
    output_path = job_dir / "bgm_mix_plan.json"
    if output_path.exists() and not force:
        cached = read_json_file(output_path)
        if cached is not None:
            return cached
    media = _rendered_video(job_dir)
    payload = {
        "status": "ready" if settings.bgm_path and media else "not_configured",
        "source_video": str(media) if media else "",
        "bgm_path": str(settings.bgm_path) if settings.bgm_path else "",
        "output_path": str(job_dir / "bgm_mix.mp4"),
        "default_mix": {
            "video_audio_volume": settings.source_audio_volume,
            "bgm_volume": settings.bgm_volume,
            "ducking": "none",
        },
        "notes": [
            "Set BGM_PATH in .env to enable automatic final-render BGM mixing.",
            "When BGM_PATH exists, render_final uses the BGM as a looped second audio input and mixes it under source audio.",
        ],
    }
    write_json_atomic(output_path, payload)
    return payload


def generate_webhook_plan(settings: Settings, job_dir: Path, *, force: bool = False) -> dict[str, Any]:
    output_path = job_dir / "webhook_plan.json"
    # This is a plan, not the outbound dispatcher. Never persist the webhook's
    # credential-bearing URL, including on reuse of an older cached plan.
    payload = {
        "status": "ready" if settings.webhook_url else "not_configured",
        "webhook_configured": bool(settings.webhook_url),
        "redacted": True,
        "events": ["job.done", "job.failed", "job.needs_review"],
        "payload_fields": ["job_dir", "source_path", "status", "files"],
        "notes": ["Set WEBHOOK_URL in .env to enable outbound notification in a later execution step."],
    }
    if force or read_json_file(output_path) != payload:
        write_json_atomic(output_path, payload)
    return payload


def file_record(path: Path) -> dict[str, Any]:
    """What output made from a file notes down, to tell that file later from a newer one with the same name."""
    stat = path.stat()
    return {"name": path.name, "size_bytes": stat.st_size, "modified_at": int(stat.st_mtime)}


def video_record(video: Path) -> dict[str, Any]:
    """The ``file_record`` of a video, with its exact time: two renders can end within one second and have the same size."""
    stat = video.stat()
    return {"name": video.name, "size_bytes": stat.st_size, "modified_at": int(stat.st_mtime), "modified_at_ns": str(stat.st_mtime_ns)}


def made_from(record: Any, video: Path) -> bool:
    """Whether a ``video_record`` describes this video. Records of older versions know its time in whole seconds only."""
    if not isinstance(record, dict):
        return False
    return all(record.get(key) == value for key, value in video_record(video).items() if key != "modified_at_ns" or key in record)
