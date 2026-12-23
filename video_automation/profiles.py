from __future__ import annotations

from dataclasses import replace
from typing import Any

from .config import Settings


# Public CLI/API flag names mapped to the pipeline's keyword arguments.
PIPELINE_FLAG_NAMES = {
    "detect_silence": "detect_silence_enabled",
    "detect_freeze": "detect_freeze_enabled",
    "detect_scenes": "detect_scenes_enabled",
    "render_review": "render_review_enabled",
    "render_final": "render_final_enabled",
    "vertical": "vertical_enabled",
    "burn_subtitles": "burn_subtitles_enabled",
    "plan_crop": "plan_crop_enabled",
    "plan_uvr": "plan_uvr_enabled",
}


PROFILE_PRESETS: dict[str, dict[str, Any]] = {
    "fast": {
        "detect_silence": True,
        "detect_freeze": False,
        "detect_scenes": True,
        "plan_crop": False,
        "render_review": False,
        "render_final": True,
        "vertical": False,
        "burn_subtitles": True,
    },
    "analysis": {
        "detect_silence": True,
        "detect_freeze": True,
        "detect_scenes": True,
        "plan_crop": True,
        "render_review": False,
        "render_final": False,
        "vertical": False,
        "burn_subtitles": False,
    },
    "douyin": {
        "detect_silence": True,
        "detect_freeze": True,
        "detect_scenes": True,
        "plan_crop": True,
        "render_review": False,
        "render_final": True,
        "vertical": True,
        "burn_subtitles": True,
    },
    "bilibili": {
        "detect_silence": True,
        "detect_freeze": True,
        "detect_scenes": True,
        "plan_crop": True,
        "render_review": False,
        "render_final": True,
        "vertical": False,
        "burn_subtitles": True,
    },
    "youtube_shorts": {
        "detect_silence": True,
        "detect_freeze": True,
        "detect_scenes": True,
        "plan_crop": True,
        "render_review": False,
        "render_final": True,
        "vertical": True,
        "burn_subtitles": True,
    },
}


# Encoders one job may be told to use instead of RENDER_VIDEO_ENCODER (the "retry on the CPU" fallback after a
# GPU encoder failure). The override lives in that job's queue payload only; .env and other jobs keep theirs.
JOB_ENCODER_OVERRIDES = frozenset({"libx264"})


def job_encoder_override(value: Any) -> str | None:
    """The validated per-job encoder override: None when absent or cleared, else one of JOB_ENCODER_OVERRIDES."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value.strip().lower() not in JOB_ENCODER_OVERRIDES:
        allowed = ", ".join(sorted(JOB_ENCODER_OVERRIDES))
        raise ValueError(f"render_video_encoder must be one of: {allowed}")
    return value.strip().lower()


# The framings one vertical video may be given instead of VERTICAL_MODE. The choice lives with that job's options.
JOB_VERTICAL_MODES = ("crop", "blur", "pad")


def job_vertical_mode(value: Any) -> str | None:
    """The validated framing of one job: None when absent or cleared, else one of JOB_VERTICAL_MODES."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value.strip().lower() not in JOB_VERTICAL_MODES:
        raise ValueError(f"vertical_mode must be one of: {', '.join(JOB_VERTICAL_MODES)}")
    return value.strip().lower()


def normalize_profile(profile: str | None) -> str:
    value = (profile or "").strip().lower().replace("-", "_")
    return value if value in PROFILE_PRESETS else ""


def profile_flags(profile: str | None) -> dict[str, bool]:
    value = normalize_profile(profile)
    return dict(PROFILE_PRESETS.get(value, {}))


def apply_profile_flags(options: dict[str, Any], profile: str | None) -> dict[str, Any]:
    merged = dict(options)
    for name, enabled in profile_flags(profile).items():
        if enabled:
            merged[PIPELINE_FLAG_NAMES.get(name, name)] = True
    return merged


def apply_profile_settings(settings: Settings, profile: str | None) -> Settings:
    value = normalize_profile(profile)
    if not value:
        return settings
    if value == "fast":
        return replace(
            settings,
            source_integrity_scan_enabled=False,
            high_quality_audio_enabled=False,
            web_preview_enabled=False,
            render_x264_preset="veryfast",
            render_x264_crf=23,
        )
    updates: dict[str, Any] = {"export_platforms": (value,)}
    if value in {"douyin", "bilibili"}:
        updates["ass_preset"] = value
    return replace(settings, **updates)
