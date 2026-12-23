"""The processing options of a job, kept for its later runs.

A job has one queue item, and its payload says what to do next: the whole run, one stage, or a command such as a publish
package. The options are kept beside that payload (``task_queue.process_options_json``), so that a command neither takes
them away from the next render nor adds anything to it. Only the names below are kept: no settings, no credentials and
nothing of a command's own payload.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .io_utils import read_json_file
from .profiles import PIPELINE_FLAG_NAMES, apply_profile_flags, job_vertical_mode, normalize_profile
from .render_timeline_map import final_video_is_vertical

OPTION_NAMES = (
    "profile",
    "recipe_id",
    *PIPELINE_FLAG_NAMES,
    "skip_transcribe",
    "whisper_language",
    "unattended_highlights",
    "source_integrity_scan",
    "render_video_encoder",
    "vertical_mode",
)
# The recipe as it was when the job was submitted; later changes to it do not change the job.
RECIPE_SNAPSHOT = "_recipe_snapshot"
# The flags a request named, when the job was submitted or rerun. A profile switches its flags on, so "off" has to be told
# apart from "not said".
EXPLICIT_FLAGS = "_explicit_flags"
# The other switches a job keeps. No profile switches them on, so they are not recorded as named.
SWITCH_NAMES = ("skip_transcribe", "source_integrity_scan")


def is_command(payload: Any) -> bool:
    return isinstance(payload, dict) and bool(str(payload.get("_command") or "").strip())


def submitted(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload of a new job as the server keeps it. A client does not set the server's own entries (names that start
    with "_"); the flags the request names are its choice, which no profile or recipe changes."""
    public = {name: value for name, value in payload.items() if not str(name).startswith("_")}
    check_switches(public)
    named = named_flags(public)
    if named:
        public[EXPLICIT_FLAGS] = sorted(named)
    return public


def named_flags(asked: dict[str, Any]) -> set[str]:
    """The flags a request names: true or false. ``null`` names none, so the profile, the recipe or the default decides.
    Anything else is refused: the text "false" is no false."""
    check_switches(asked, PIPELINE_FLAG_NAMES)
    return {name for name in PIPELINE_FLAG_NAMES if asked.get(name) is not None}


def check_switches(asked: dict[str, Any], names: Iterable[str] = SWITCH_NAMES) -> None:
    """Refuse a switch of a request that is not true, false or null (as if not given). Read as a switch, the text "false",
    a number or a list would turn it on or off against what was meant."""
    for name in names:
        if asked.get(name) is not None and type(asked[name]) is not bool:
            raise ValueError(f"{name} must be true, false or null")


def options_of_payload(payload: Any) -> dict[str, Any]:
    """The options a queue payload carries: none for a command, which has no say in how the job is processed."""
    if not isinstance(payload, dict) or is_command(payload):
        return {}
    return {name: payload[name] for name in (*OPTION_NAMES, RECIPE_SNAPSHOT, EXPLICIT_FLAGS) if name in payload}


def with_changes(options: dict[str, Any], asked: dict[str, Any]) -> dict[str, Any]:
    """The options of a rerun: the kept ones with those the request names. ``null`` takes one back, so the profile, the
    recipe or the default decides again."""
    changes = {name: asked[name] for name in OPTION_NAMES if name in asked}
    check_switches(changes)
    if changes.get("unattended_highlights") is not None and type(changes["unattended_highlights"]) is not bool:
        raise ValueError("unattended_highlights must be a JSON boolean")
    result = {name: value for name, value in {**options, **changes}.items() if value is not None or name not in changes}
    if (result.get("recipe_id") or "") != (options.get("recipe_id") or ""):
        result.pop(RECIPE_SNAPSHOT, None)
    # Another profile or recipe decides about the flags anew.
    chosen_again = any((result.get(name) or "") != (options.get(name) or "") for name in ("profile", "recipe_id"))
    explicit = set() if chosen_again else explicit_flags(options)
    explicit = (explicit - changes.keys()) | named_flags(changes)
    result.pop(EXPLICIT_FLAGS, None)
    if explicit:
        result[EXPLICIT_FLAGS] = sorted(explicit)
    return result


def explicit_flags(options: dict[str, Any]) -> set[str]:
    names = options.get(EXPLICIT_FLAGS)
    return {name for name in names if name in PIPELINE_FLAG_NAMES} if isinstance(names, list) else set()


def flags(options: dict[str, Any], recipe: dict[str, Any] | None = None) -> dict[str, bool]:
    """Every flag as a run of the job has it: what was named for the job, else what its recipe or its profile switches on."""
    chosen = _with_recipe(options, recipe)
    asked = {name: bool(chosen.get(name)) for name in PIPELINE_FLAG_NAMES}
    on = apply_profile_flags({PIPELINE_FLAG_NAMES[name]: value for name, value in asked.items()}, str(chosen.get("profile") or ""))
    named = explicit_flags(options)
    return {name: asked[name] if name in named else on[keyword] for name, keyword in PIPELINE_FLAG_NAMES.items()}


def _with_recipe(options: dict[str, Any], recipe: dict[str, Any] | None = None) -> dict[str, Any]:
    recipe = recipe or options.get(RECIPE_SNAPSHOT)
    return {**(recipe.get("options") or {}), **options} if isinstance(recipe, dict) else options


def picture(options: dict[str, Any]) -> dict[str, bool | None]:
    """The layout and the captions of the video the options make; ``None`` where they do not say."""
    says = options.get("profile") or options.get("recipe_id")
    on = flags(options)
    return {name: on[name] if says or options.get(name) is not None else None for name in ("vertical", "burn_subtitles")}


def preset(options: dict[str, Any]) -> str | None:
    """The preset the options are made with, "" for none of them, ``None`` where they do not say. Presets with the same layout
    and captions differ too: in the look of the captions and in the platform the video is exported for."""
    profile = _with_recipe(options).get("profile")
    return None if profile is None else normalize_profile(str(profile))


def makes_what_is_asked(options: dict[str, Any], asked: dict[str, Any], job: Any, planned_mode: str | None, default_mode: str) -> bool:
    """Whether the job with these options can answer a new submission of its file. Not when the submission says another
    layout, other captions or another preset than its video has. What it does not say, or nobody knows of the job, is no
    difference.
    Nor when one of them was given its own framing and the other has a different one: the job the one in its crop plan,
    the submission without a choice the default."""
    has, wanted = ({**picture(said), "preset": preset(said)} for said in (with_records(options, job), asked))
    if not all(None in (has[name], wanted[name]) or has[name] == wanted[name] for name in wanted):
        return False
    own, wanted_mode = job_vertical_mode(options.get("vertical_mode")), job_vertical_mode(asked.get("vertical_mode"))
    if not has["vertical"] or own is wanted_mode is None:
        return True
    return (planned_mode or own or default_mode) == (wanted_mode or default_mode)


def render_choices(options: dict[str, Any], job: Any, planned_mode: str | None) -> dict[str, Any]:
    """For the page: the layout and the captions of the job's video, the framing chosen for it and the one it has."""
    options = with_records(options, job)
    made = picture(options)
    return {
        **made,
        "vertical_mode": job_vertical_mode(options.get("vertical_mode")),
        "framing": planned_mode if made["vertical"] else None,
    }


def with_records(options: dict[str, Any], job: Any) -> dict[str, Any]:
    """Fill in the layout and the captions from the job's own records when its options do not say.

    Older versions lost the options of a job at its first command, and jobs made from the command line never had any in
    the queue. What its last final video was rendered with is written in the job folder; a job of the three-step path
    also has a layout by its step. Anything else that was lost (profile, language, encoder, highlights) is not recorded.
    """
    if options.get("profile") or options.get("recipe_id"):
        return options
    recorded = _recorded_layout(job)
    return {**{name: value for name, value in recorded.items() if value is not None}, **options}


def _recorded_layout(job: Any) -> dict[str, bool | None]:
    preview = read_json_file(Path(job.job_dir) / "final_render_preview.json")
    # The same file is written for translated videos and for other platforms: those do not tell about the final video.
    if not isinstance(preview, dict) or re.split(r"[\\/]", str(preview.get("output_path") or ""))[-1] != "final.mp4":
        preview = {}
    vertical, captions = (preview.get(name) if isinstance(preview.get(name), bool) else None for name in ("vertical", "burn_subtitles"))
    if vertical is None:
        vertical = final_video_is_vertical(job.job_dir)
    by_step = {1: False, 3: True}.get(getattr(job, "flow_stage", None))
    return {
        "vertical": by_step if vertical is None else vertical,
        "burn_subtitles": by_step if captions is None else captions,
    }
