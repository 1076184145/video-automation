from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from .clip_refinement import refine_clip_boundaries
from .config import Settings
from .crop import generate_vertical_crop_plan
from .cuts import generate_cuts
from .cuts_version import has_empty_cut_plan
from .hooks import generate_uvr_plan
from .io_utils import write_text_atomic
from .jobs import Job, close_job_logger, configure_job_logger
from .library_api import library_database_path
from .media import (
    detect_silence,
    detect_visual_events,
    extract_audio_outputs,
    generate_thumbnail,
    generate_waveform,
    probe_media,
)
from .pipeline_scheduler import PipelineStage, ProgressReporter, expand_stage_selection, run_pipeline
from .pipeline_context import PipelineContext
from .pipeline_spec import PIPELINE_STAGE_DEPENDENCIES, PIPELINE_STAGE_SPECS
from .plans import generate_bgm_mix_plan, generate_platform_export_plan, generate_webhook_plan
from .render import (
    generate_render_preview,
    platform_variant_targets,
    render_final_video,
    render_platform_variants,
    render_resolution,
    render_review_video,
    render_web_preview,
)
from .resources import job_gpu_status_callbacks, rendering_uses_gpu, transcription_uses_gpu
from .stage_runs import StageRunRepository
from .subtitles import generate_ass_subtitles, generate_clipped_ass_subtitles
from .task_queue import QueueControlRequested
from .transcribe import transcribe_audio
from .unattended_highlights import UnattendedHighlights


def _transcription_backend_label(backend: str) -> str:
    normalized = str(backend or "").strip().lower()
    if normalized in {"funasr", "funasr-whisper", "funasr-faster-whisper"}:
        return "FunASR"
    if normalized == "faster-whisper":
        return "Faster-Whisper"
    if normalized == "cli":
        return "Whisper CLI"
    return normalized or "Transcription backend"


def _raise_for_severe_source_corruption(settings: Settings, payload: dict[str, Any] | None) -> None:
    if not isinstance(payload, dict) or payload.get("status") != "corrupt":
        return
    error_count = max(0, int(payload.get("error_count") or 0))
    limit = max(1, int(settings.source_integrity_scan_max_errors))
    if error_count < limit:
        return
    raise RuntimeError(
        f"source integrity scan found {error_count} decode errors, exceeding the limit of {limit}; "
        "normalize or replace the source before transcription and rendering"
    )


class _StageMonitor:
    """Heartbeat and GPU-wait accounting for a long-running stage (transcription, renders).

    Use it as a context manager around the stage's work. While the work runs, ``beat(elapsed)`` is
    called every 5 seconds unless the stage is waiting for the GPU. On exit, also when the work
    raises (the exception is never suppressed), the heartbeat is stopped and joined first, then a
    GPU wait that is still open is closed and the stage's wait and execution seconds are recorded.
    """

    def __init__(
        self,
        job: Job,
        gpu_label: str,
        stage_context: PipelineContext,
        stage_name: str,
        beat: Callable[[float], None],
    ) -> None:
        self._stage_context = stage_context
        self._stage_name = stage_name
        self._beat = beat
        self._waiting_callback, self._acquired_callback = job_gpu_status_callbacks(job, gpu_label)
        self._stop = threading.Event()
        self._waiting = threading.Event()
        self._wait_started: float | None = None
        self._wait_seconds = 0.0
        self._thread: threading.Thread | None = None
        self.started_at = time.monotonic()

    def on_resource_wait(self) -> None:
        self._waiting.set()
        if self._wait_started is None:
            self._wait_started = time.monotonic()
        self._waiting_callback()

    def on_resource_acquired(self) -> None:
        self._waiting.clear()
        if self._wait_started is not None:
            self._wait_seconds += time.monotonic() - self._wait_started
            self._wait_started = None
        self._acquired_callback()

    def heartbeat(self) -> None:
        while not self._stop.wait(5):
            if self._waiting.is_set():
                continue
            self._beat(time.monotonic() - self.started_at)

    def __enter__(self) -> _StageMonitor:
        # Named after its target, like every heartbeat thread before: "Thread-N (heartbeat)".
        self._thread = threading.Thread(target=self.heartbeat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
        if self._wait_started is not None:
            self._wait_seconds += time.monotonic() - self._wait_started
        elapsed = time.monotonic() - self.started_at
        self._stage_context.record_stage_metrics(
            self._stage_name,
            resource_wait_seconds=float(self._wait_seconds),
            execution_seconds=max(0.0, elapsed - float(self._wait_seconds)),
        )


def process_job(
    settings: Settings,
    job: Job,
    *,
    force: bool,
    detect_silence_enabled: bool,
    detect_freeze_enabled: bool,
    detect_scenes_enabled: bool,
    render_review_enabled: bool,
    render_final_enabled: bool,
    vertical_enabled: bool,
    burn_subtitles_enabled: bool,
    plan_crop_enabled: bool,
    plan_uvr_enabled: bool,
    skip_transcribe: bool,
    progress_enabled: bool,
    whisper_language: str | None = None,
    selected_stages: list[str] | None = None,
    expand_selected_dependencies: bool = True,
    completion_status: str | None = None,
    control_callback: Callable[[], str | None] | None = None,
) -> Job:
    logger = configure_job_logger(job)
    # The pipeline's try/finally below closes the logger. Until control reaches it, this block does,
    # so the early return and a failed status reset cannot keep job.log open (Windows then refuses
    # to delete the job folder). Exceptions keep propagating unchanged.
    pipeline_owns_logger = False
    try:
        progress = ProgressReporter(progress_enabled)
        if job.status in {"needs_review", "done"} and not force:
            logger.info("Skipping completed job %s", job.job_dir)
            progress.emit(
                "pipeline:skip",
                job_dir=str(job.job_dir),
                source_path=str(job.source_path),
                status=job.status,
                reason="already_complete",
            )
            return job
        if job.status in {"failed", "canceled", "paused"}:
            job.set_status("queued")
        pipeline_owns_logger = True
    finally:
        if not pipeline_owns_logger:
            close_job_logger(logger)

    try:
        logger.info("Processing %s", job.source_path)
        audio_path = job.job_dir / "audio.wav"
        audio_hq_path = _high_quality_audio_path(settings, job, plan_uvr_enabled=plan_uvr_enabled)
        context = PipelineContext(
            audio_path=audio_path,
            high_quality_audio_path=audio_hq_path,
            manifest=_rerun_manifest(job.job_dir, selected_stages),
        )
        unattended = bool(getattr(settings, "unattended_highlights_enabled", False))
        _validate_unattended_run(unattended, skip_transcribe=skip_transcribe, selected_stages=selected_stages)
        automatic = UnattendedHighlights(settings, job.job_dir, job.source_path, force=force, control_callback=control_callback)

        def probe_stage(stage_context: PipelineContext) -> None:
            manifest = probe_media(settings, job.source_path, job.job_dir / "manifest.json", force=force)
            if manifest["audio_stream_count"] < 1:
                raise RuntimeError("source has no audio stream")
            if unattended and manifest.get("video_stream_count", 0) < 1:
                raise ValueError("Unattended highlights require a video stream.")
            stage_context.manifest = manifest
            if manifest.get("video_stream_count", 0) > 0:
                generate_thumbnail(settings, job.source_path, job.job_dir / "thumbnail.jpg", manifest["duration_seconds"], force=force)

        def extract_audio_stage(stage_context: PipelineContext) -> None:
            if not stage_context.media_outputs_prepared:
                extract_audio_outputs(
                    settings,
                    job.source_path,
                    stage_context.audio_path,
                    stage_context.high_quality_audio_path,
                    force=force,
                )
            generate_waveform(settings, stage_context.audio_path, job.job_dir / "waveform.json", force=force)

        def corruption_stage(stage_context: PipelineContext) -> None:
            manifest = _require_manifest(stage_context)
            if manifest.get("video_stream_count", 0) < 1:
                return
            integrity = extract_audio_outputs(
                settings,
                job.source_path,
                stage_context.audio_path,
                stage_context.high_quality_audio_path,
                integrity_output_path=job.job_dir / "corrupt.json",
                duration=manifest["duration_seconds"],
                force=force,
            )
            stage_context.media_outputs_prepared = True
            _raise_for_severe_source_corruption(settings, integrity)

        def transcribe_stage(stage_context: PipelineContext) -> None:
            if skip_transcribe:
                create_empty_transcripts(job.job_dir, force=force)
                return
            manifest = stage_context.manifest or {}
            duration = float(manifest.get("duration_seconds") or 0)
            estimated_seconds = max(settings.whisper_timeout_min_seconds, duration * settings.whisper_timeout_multiplier)
            backend_label = _transcription_backend_label(settings.whisper_backend)
            logger.info("Transcribing with %s", backend_label)
            job.stage_estimate_seconds = round(estimated_seconds, 2)

            def beat(elapsed: float) -> None:
                percent = min(95.0, elapsed / estimated_seconds * 100) if estimated_seconds > 0 else None
                job.update_stage_progress(
                    percent,
                    message=f"{backend_label} transcribing, elapsed {int(elapsed)}s. Percent is estimated.",
                )

            with _StageMonitor(job, "transcription", stage_context, "transcribe", beat) as monitor:
                transcribe_settings = replace(settings, whisper_language=whisper_language) if whisper_language else settings
                transcribe_audio(
                    transcribe_settings,
                    stage_context.audio_path,
                    job.job_dir,
                    force=force,
                    resource_wait_callback=monitor.on_resource_wait,
                    resource_acquired_callback=monitor.on_resource_acquired,
                    control_callback=control_callback,
                )

        def silence_stage(stage_context: PipelineContext) -> None:
            logger.info("Detecting silence")
            manifest = _require_manifest(stage_context)
            detect_silence(settings, stage_context.audio_path, manifest["duration_seconds"], job.job_dir / "silence.json", force=force)

        def freeze_stage(stage_context: PipelineContext) -> None:
            logger.info("Detecting freeze")
            manifest = _require_manifest(stage_context)
            detect_visual_events(
                settings,
                job.source_path,
                manifest["duration_seconds"],
                job.job_dir / "freeze.json",
                job.job_dir / "scene.json" if detect_scenes_enabled else None,
                force=force,
            )
            stage_context.visual_events_prepared = True

        def scenes_stage(stage_context: PipelineContext) -> None:
            logger.info("Detecting scene changes")
            if stage_context.visual_events_prepared:
                return
            manifest = _require_manifest(stage_context)
            detect_visual_events(
                settings,
                job.source_path,
                manifest["duration_seconds"],
                None,
                job.job_dir / "scene.json",
                force=force,
            )

        def cuts_stage(stage_context: PipelineContext) -> None:
            manifest = _require_manifest(stage_context)
            generate_cuts(
                job.job_dir,
                manifest["duration_seconds"],
                force=force,
                min_clip_seconds=settings.cut_min_clip_seconds,
                merge_gap_seconds=settings.cut_merge_gap_seconds,
            )

        def has_clip_windows(stage_context: PipelineContext) -> bool:
            """False (and review required) when cuts.json keeps no clip: nothing downstream can refine or render."""
            if not has_empty_cut_plan(job.job_dir):
                return True
            stage_context.require_review("cuts.json has no clip windows")
            return False

        def refine_cuts_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            result = refine_clip_boundaries(
                settings,
                job.job_dir,
                force=force,
                control_callback=control_callback,
            )
            if result.get("status") != "accepted":
                stage_context.require_review(
                    str(result.get("stop_reason") or "clip_refinement_required")
                )

        def subtitles_stage(stage_context: PipelineContext) -> None:
            # For the video this job renders. Its layout may differ from that of its last video or crop plan.
            play_res = render_resolution(job.job_dir, vertical=vertical_enabled) if render_final_enabled else None
            generate_ass_subtitles(settings, job.job_dir, force=force, play_res=play_res)
            generate_clipped_ass_subtitles(settings, job.job_dir, force=force, play_res=play_res)

        def crop_stage(stage_context: PipelineContext) -> None:
            generate_vertical_crop_plan(settings, job.job_dir, force=force)

        def uvr_stage(stage_context: PipelineContext) -> None:
            generate_uvr_plan(settings, job.job_dir, force=force)

        def render_preview_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            generate_render_preview(settings, job.job_dir, job.source_path, force=force)
            generate_platform_export_plan(settings, job.job_dir, force=force)
            generate_bgm_mix_plan(settings, job.job_dir, force=force)
            generate_webhook_plan(settings, job.job_dir, force=force)

        def run_render_stage(
            stage_name: str,
            stage_context: PipelineContext,
            render: Callable[[Callable[[float], None], Callable[[], None], Callable[[], None]], None],
        ) -> None:
            state = {"percent": 0.0}
            label = stage_name.replace("_", " ")

            def callback(percent: float) -> None:
                state["percent"] = round(max(0.0, min(100.0, percent)), 2)
                job.update_stage_progress(
                    state["percent"],
                    message=f"{label} progress {state['percent']:.1f}%.",
                )
                progress.emit("stage:progress", stage=stage_name, percent=state["percent"], job_dir=str(job.job_dir))

            def beat(elapsed: float) -> None:
                job.update_stage_progress(
                    state["percent"],
                    message=f"{label} running, elapsed {int(elapsed)}s. Last parsed progress {state['percent']:.1f}%.",
                )

            with _StageMonitor(job, label, stage_context, stage_name, beat) as monitor:
                render(callback, monitor.on_resource_wait, monitor.on_resource_acquired)

        def render_review_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            run_render_stage(
                "render_review",
                stage_context,
                lambda callback, on_wait, on_acquired: render_review_video(
                    settings,
                    job.job_dir,
                    job.source_path,
                    force=force,
                    progress_callback=callback,
                    resource_wait_callback=on_wait,
                    resource_acquired_callback=on_acquired,
                    control_callback=control_callback,
                    # A review-only rerun skips the separate web preview stage.
                    refresh_web_preview=(
                        not expand_selected_dependencies and stage_selection == {"render_review"}
                    ),
                ),
            )

        def render_final_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            run_render_stage(
                "render_final",
                stage_context,
                lambda callback, on_wait, on_acquired: render_final_video(
                    settings,
                    job.job_dir,
                    job.source_path,
                    force=force,
                    vertical=vertical_enabled,
                    burn_subtitles=burn_subtitles_enabled,
                    progress_callback=callback,
                    resource_wait_callback=on_wait,
                    resource_acquired_callback=on_acquired,
                    control_callback=control_callback,
                    refresh_web_preview=False,
                ),
            )

        def render_platform_variants_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            run_render_stage(
                "render_platform_variants",
                stage_context,
                lambda callback, on_wait, on_acquired: render_platform_variants(
                    settings,
                    job.job_dir,
                    job.source_path,
                    primary_vertical=vertical_enabled,
                    burn_subtitles=burn_subtitles_enabled,
                    force=force,
                    progress_callback=callback,
                    resource_wait_callback=on_wait,
                    resource_acquired_callback=on_acquired,
                    control_callback=control_callback,
                ),
            )

        def render_web_preview_stage(stage_context: PipelineContext) -> None:
            if not has_clip_windows(stage_context):
                return
            final_source = job.job_dir / "final.mp4"
            source = final_source if render_final_enabled or final_source.is_file() else job.job_dir / "review.mp4"
            run_render_stage(
                "render_web_preview",
                stage_context,
                lambda callback, on_wait, on_acquired: render_web_preview(
                    settings,
                    job.job_dir,
                    source_path=source,
                    force=force,
                    progress_callback=callback,
                    resource_wait_callback=on_wait,
                    resource_acquired_callback=on_acquired,
                    control_callback=control_callback,
                ),
            )

        def evaluate_highlights_stage(stage_context: PipelineContext) -> None:
            automatic.evaluate()

        def plan_highlights_stage(stage_context: PipelineContext) -> None:
            automatic.plan()

        def render_highlights_stage(stage_context: PipelineContext) -> None:
            def render(callback: Callable[[float], None], on_wait: Callable[[], None],
                       on_acquired: Callable[[], None]) -> None:
                result = automatic.render(progress_callback=callback, resource_wait_callback=on_wait,
                                          resource_acquired_callback=on_acquired)
                if result["status"] != "done":
                    stage_context.require_review(f"Automatic highlights: {result['status']}; see auto_clips/index.json.")
            run_render_stage("render_highlights", stage_context, render)

        # Assigned here, after the stage closures: render_review_stage reads it when it runs.
        stage_selection = _stage_selection(selected_stages, expand=expand_selected_dependencies)

        def enabled(stage_name: str, default: bool) -> bool:
            return _stage_enabled(
                stage_name,
                default,
                unattended=unattended,
                stage_selection=stage_selection,
                expand=expand_selected_dependencies,
            )

        # Keep execution order and enablement beside each stage's implementation.
        stage_definitions = [
            ("probe", True, probe_stage),
            ("detect_corruption", settings.source_integrity_scan_enabled, corruption_stage),
            ("extract_audio", True, extract_audio_stage),
            ("transcribe", True, transcribe_stage),
            ("detect_silence", detect_silence_enabled or unattended, silence_stage),
            ("detect_freeze", detect_freeze_enabled, freeze_stage),
            ("detect_scenes", detect_scenes_enabled, scenes_stage),
            ("plan_cuts", True, cuts_stage),
            ("refine_cuts", getattr(settings, "clip_refinement_enabled", True), refine_cuts_stage),
            ("plan_crop", plan_crop_enabled or vertical_enabled, crop_stage),
            ("style_subtitles", (not skip_transcribe) or burn_subtitles_enabled, subtitles_stage),
            ("plan_uvr", plan_uvr_enabled, uvr_stage),
            ("plan_render", True, render_preview_stage),
            ("render_review", render_review_enabled, render_review_stage),
            ("render_final", render_final_enabled, render_final_stage),
            (
                "render_platform_variants",
                render_final_enabled
                and getattr(settings, "platform_variants_enabled", False)
                and bool(platform_variant_targets(settings, primary_vertical=vertical_enabled)),
                render_platform_variants_stage,
            ),
            (
                "render_web_preview",
                getattr(settings, "web_preview_enabled", True)
                and (render_review_enabled or render_final_enabled),
                render_web_preview_stage,
            ),
            ("evaluate_highlights", unattended, evaluate_highlights_stage),
            ("plan_highlights", unattended, plan_highlights_stage),
            ("render_highlights", unattended, render_highlights_stage),
        ]
        stages = _pipeline_stages(settings, stage_definitions, enabled, render_final_enabled=render_final_enabled)
        database_path = (
            library_database_path(settings)
            if hasattr(settings, "jobs_dir")
            else Path(job.job_dir).parent.parent / "library.sqlite3"
        )
        context.stage_repository = StageRunRepository(database_path)
        context.max_parallel_stages = 3
        if control_callback is None:
            run_pipeline(progress, job, stages, context)
        else:
            run_pipeline(progress, job, stages, context, control_callback=control_callback, logger=logger)
        final_status = completion_status or (
            "done" if (enabled("render_highlights", unattended) if unattended else render_final_enabled) else "needs_review"
        )
        if context.requires_review:
            final_status = "needs_review"
        job.set_status(final_status)
        progress.emit(
            "pipeline:complete",
            job_dir=str(job.job_dir),
            source_path=str(job.source_path),
            status=job.status,
        )
        logger.info("Job complete: %s", job.job_dir)
        return job
    except QueueControlRequested as exc:
        logger.info("Queue control requested: %s", exc.action)
        if exc.action == "paused":
            job.set_status("paused")
        else:
            job.cancel()
        raise
    except Exception as exc:
        logger.exception("Job failed")
        job.fail(str(exc))
        progress.emit(
            "pipeline:error",
            job_dir=str(job.job_dir),
            source_path=str(job.source_path),
            status=job.status,
            error=str(exc),
        )
        return job
    finally:
        close_job_logger(logger)


def _rerun_manifest(job_dir: Path, selected_stages: list[str] | None) -> dict[str, Any] | None:
    """The saved probe result, for a selective run that may skip the probe stage. A full run
    probes again, so it starts without one."""
    manifest_path = job_dir / "manifest.json"
    if not selected_stages or not manifest_path.is_file():
        return None
    try:
        candidate = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return candidate if isinstance(candidate, dict) else None


def _pipeline_stages(
    settings: Settings,
    stage_definitions: list[tuple[str, bool, Callable[[PipelineContext], None]]],
    enabled: Callable[[str, bool], bool],
    *,
    render_final_enabled: bool,
) -> list[PipelineStage]:
    """PipelineStages in definition order. The web preview waits for render_final when the run
    renders the final video, otherwise for render_review."""
    web_preview_dependencies = {"render_final"} if render_final_enabled else {"render_review"}
    return [
        PipelineStage(
            name,
            PIPELINE_STAGE_SPECS[name].status,
            enabled(name, default),
            run,
            dependencies=frozenset(
                web_preview_dependencies
                if name == "render_web_preview"
                else PIPELINE_STAGE_DEPENDENCIES[name]
            ),
            exclusive_resources=_stage_exclusive_resources(settings, name),
        )
        for name, default, run in stage_definitions
    ]


# Unattended highlight mode runs its own stages on top of these inputs, and nothing else.
_AUTO_STAGES = frozenset({"evaluate_highlights", "plan_highlights", "render_highlights"})
_AUTO_INPUTS = frozenset({"probe", "detect_corruption", "extract_audio", "transcribe", "detect_silence"})


def _validate_unattended_run(unattended: bool, *, skip_transcribe: bool, selected_stages: list[str] | None) -> None:
    if unattended and skip_transcribe:
        raise ValueError("Unattended highlights require transcription; skip_transcribe is incompatible.")
    if selected_stages and set(selected_stages) & _AUTO_STAGES and not unattended:
        raise ValueError("Enable unattended_highlights explicitly before running automatic highlight stages.")
    if unattended and selected_stages and set(selected_stages) - _AUTO_STAGES - _AUTO_INPUTS:
        raise ValueError("Unattended highlight mode cannot be mixed with legacy cut/render stages in one run.")


def _stage_selection(selected_stages: list[str] | None, *, expand: bool) -> set[str] | None:
    """The stages a selective run asks for: with their dependencies when expanding, else exactly
    the named ones. None means a full run."""
    if expand:
        return expand_stage_selection(selected_stages)
    return {str(stage).strip() for stage in selected_stages if str(stage).strip()} if selected_stages else None


def _stage_enabled(
    stage_name: str,
    default: bool,
    *,
    unattended: bool,
    stage_selection: set[str] | None,
    expand: bool,
) -> bool:
    """Whether a stage runs. ``default`` is its flag in a full run.

    Unattended mode runs only its own stages and their inputs, and its stages never run outside it.
    An exact (unexpanded) selection runs the named stages whatever their flags; an expanded one
    still respects them.
    """
    if stage_name in _AUTO_STAGES and not unattended:
        return False
    if unattended and stage_name not in _AUTO_STAGES | _AUTO_INPUTS:
        return False
    if stage_selection is not None and not expand:
        return stage_name in stage_selection
    return default and (stage_selection is None or stage_name in stage_selection)


def _stage_exclusive_resources(settings: Settings, stage_name: str) -> frozenset[str]:
    if stage_name == "transcribe" and transcription_uses_gpu(settings):
        return frozenset({"gpu"})
    if stage_name == "render_highlights" or (stage_name in {"render_review", "render_final", "render_platform_variants", "render_web_preview"} and rendering_uses_gpu(settings)):
        return frozenset({"gpu"})
    if stage_name == "plan_uvr" and str(getattr(settings, "demucs_device", "")).lower().startswith("cuda"):
        return frozenset({"gpu"})
    return frozenset()


def _require_manifest(context: PipelineContext) -> dict[str, Any]:
    if not isinstance(context.manifest, dict):
        raise RuntimeError("pipeline manifest is unavailable")
    return context.manifest


def _high_quality_audio_path(settings: Settings, job: Job, *, plan_uvr_enabled: bool) -> Path | None:
    if plan_uvr_enabled or getattr(settings, "high_quality_audio_enabled", True):
        return job.job_dir / "audio_hq.flac"
    return None


def create_empty_transcripts(job_dir: Path, *, force: bool) -> None:
    outputs = {
        "transcript.txt": "",
        "transcript.srt": "",
        "transcript.json": json.dumps({"segments": []}, ensure_ascii=False, indent=2),
    }
    for name, content in outputs.items():
        path = job_dir / name
        if path.exists() and not force:
            continue
        write_text_atomic(path, content)
