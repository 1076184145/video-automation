from __future__ import annotations

import hashlib
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .credentials import SystemCredentialStore
from .url_security import provider_origin


def _project_root() -> Path:
    override = os.environ.get("VIDEO_AUTOMATION_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


PROJECT_ROOT = _project_root()
_ENV_FILE_CACHE: dict[Path, tuple[tuple[int, int, str], dict[str, str]]] = {}
_ENV_SNAPSHOT: ContextVar[dict[str, str] | None] = ContextVar(
    "video_automation_env_snapshot",
    default=None,
)

DEFAULT_WHISPER_INITIAL_PROMPT = ""
DEFAULT_PROFANITY_WORDS = (
    "\u64cd,\u8279,\u5367\u69fd,\u6211\u64cd,\u50bb\u903c,"
    "\u725b\u903c,\u88c5\u903c,\u5988\u7684,\u4ed6\u5988\u7684,\u8349\u6ce5\u9a6c"
)
DEFAULT_SUBTITLE_CENSOR_REPLACEMENT = "[\u54d4]"


def _cached_env_file(path: Path) -> dict[str, str]:
    try:
        stat = path.stat()
    except OSError:
        _ENV_FILE_CACHE.pop(path, None)
        return {}
    try:
        content = path.read_bytes()
    except OSError:
        _ENV_FILE_CACHE.pop(path, None)
        return {}
    digest = hashlib.sha1(content).hexdigest()
    cache_key = (stat.st_mtime_ns, stat.st_size, digest)
    cached = _ENV_FILE_CACHE.get(path)
    if cached and cached[0] == cache_key:
        return dict(cached[1])
    values = _parse_env_text(content.decode("utf-8"))
    _ENV_FILE_CACHE[path] = (cache_key, values)
    return dict(values)


def _parse_env_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env(name: str, default: str = "") -> str:
    env_value = os.environ.get(name)
    if env_value is not None:
        return env_value
    file_values = _ENV_SNAPSHOT.get()
    if file_values is None:
        env_path = PROJECT_ROOT / ".env"
        example_path = PROJECT_ROOT / ".env.example"
        file_values = {**_cached_env_file(example_path), **_cached_env_file(env_path)}
    return file_values.get(name) or default


def _secret_env(name: str, default: str = "") -> str:
    environment_value = os.environ.get(name)
    if environment_value is not None:
        return environment_value
    reference = _env(f"{name}_REF", "").strip()
    if reference:
        try:
            stored = SystemCredentialStore().get(reference)
        except Exception:
            stored = None
        if stored is not None:
            return stored
    return _env(name, default)


def _portable_tool_path(root: Path, env_name: str, portable_name: str, fallback_name: str) -> Path:
    configured = _env(env_name, "")
    if configured:
        return Path(configured)
    portable = root / "tools" / "bin" / portable_name
    if portable.exists():
        return portable
    return Path(fallback_name)


def _float_env(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = _env(name, "1" if default else "0").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _int_env(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    root: Path
    input_recordings_dir: Path
    jobs_dir: Path
    logs_dir: Path
    ffmpeg_path: Path
    ffprobe_path: Path
    audiowaveform_path: Path
    native_waveform_enabled: bool
    native_cuts_enabled: bool
    high_quality_audio_enabled: bool
    whisper_bin: Path
    whisper_backend: str
    whisper_model: str
    whisper_model_fallbacks: tuple[str, ...]
    whisper_language: str
    whisper_initial_prompt: str
    whisper_timeout_min_seconds: int
    whisper_timeout_multiplier: float
    transcribe_attempt_timeout_seconds: int
    transcribe_no_progress_timeout_seconds: int
    transcribe_backend_cooldown_seconds: int
    transcribe_worker_log_max_bytes: int
    whisper_word_timestamps: bool
    whisper_vad_filter: bool
    whisper_condition_on_previous_text: bool
    whisper_no_speech_threshold: float
    whisper_log_prob_threshold: float
    whisper_repetition_scrub_enabled: bool
    whisper_drop_unreliable_segments: bool
    faster_whisper_device: str
    faster_whisper_compute_type: str
    faster_whisper_batch_size: int
    funasr_model: str
    funasr_vad_model: str
    funasr_punc_model: str
    funasr_device: str
    funasr_hotwords: str
    funasr_batch_size_s: int
    funasr_max_segment_ms: int
    funasr_persistent_worker: bool
    transcribe_audio_filter: str
    profanity_words: tuple[str, ...]
    subtitle_replacements: tuple[tuple[str, str], ...]
    subtitle_censor_replacement: str
    subtitle_min_duration_seconds: float
    subtitle_music_vocal_filter_enabled: bool
    subtitle_music_vocal_min_duration_seconds: float
    subtitle_music_vocal_min_chars_per_second: float
    subtitle_music_vocal_min_avg_probability: float
    subtitle_music_vocal_patterns: tuple[str, ...]
    file_stable_seconds: float
    poll_interval_seconds: float
    silence_min_length_seconds: float
    silence_min_gap_seconds: float
    cut_min_clip_seconds: float
    cut_merge_gap_seconds: float
    clip_refinement_enabled: bool
    clip_refinement_max_attempts: int
    clip_refinement_time_budget_seconds: float
    clip_refinement_boundary_tolerance_seconds: float
    clip_refinement_max_shift_seconds: float
    silence_threshold_db: float
    freeze_noise_db: float
    freeze_min_duration_seconds: float
    scene_threshold: float
    source_integrity_scan_enabled: bool
    source_integrity_scan_timeout_multiplier: float
    source_integrity_scan_max_errors: int
    visual_detect_keyframes_only: bool
    visual_detect_fps: float
    visual_detect_width: int
    ass_font_name: str
    ass_preset: str
    ass_font_size: int
    ass_primary_color: str
    ass_outline_color: str
    ass_back_color: str
    ass_alignment: int
    ass_margin_v: int
    ass_outline: float
    ass_shadow: float
    ass_max_lines: int
    ass_vertical_font_size: int
    api_host: str
    api_allow_remote: bool
    api_port: int
    api_parallel_jobs: int
    api_batch_limit: int
    api_allowed_origins: tuple[str, ...]
    recording_upload_max_bytes: int
    min_free_disk_bytes: int
    job_disk_multiplier: float
    llm_provider: str
    llm_model: str
    llm_fallback_provider: str
    llm_max_repair_retries: int
    local_models_dir: Path
    local_llm_server_path: Path
    local_llm_model_path: Path
    local_llm_base_url: str
    local_llm_context_size: int
    local_llm_gpu_layers: int
    local_llm_threads: int
    local_llm_startup_timeout_seconds: int
    local_llm_request_timeout_seconds: int
    llm_translation_batch_size: int
    llm_translation_batch_chars: int
    metadata_fallback_heuristic: bool
    google_api_key: str
    google_base_url: str
    publish_enabled: bool
    publish_providers: tuple[str, ...]
    bilibili_api_base_url: str
    bilibili_api_endpoints: dict[str, str]
    export_platforms: tuple[str, ...]
    render_video_encoder: str
    render_segment_parallel_enabled: bool
    render_segment_workers: int
    platform_variants_enabled: bool
    render_output_fps: int
    render_x264_preset: str
    render_x264_crf: int
    render_nvenc_preset: str
    render_nvenc_cq: int
    render_nvenc_preview_preset: str
    render_nvenc_preview_cq: int
    web_preview_enabled: bool
    web_preview_max_width: int
    web_preview_max_height: int
    web_preview_fps: int
    web_preview_video_bitrate: str
    bgm_path: Path | None
    bgm_volume: float
    source_audio_volume: float
    vertical_mode: str
    crop_anchor_x: float
    crop_anchor_y: float
    webhook_url: str
    cover_provider: str
    cover_model: str
    cover_fallback_local: bool
    cover_count: int
    cover_aspects: tuple[str, ...]
    cover_quality: str
    cover_output_format: str
    cover_title_font: str
    cover_base_url: str
    cover_api_key: str
    cover_http_referer: str
    cover_app_title: str
    cover_modalities: tuple[str, ...]
    local_cover_model_path: Path
    local_cover_device: str
    local_cover_quantization: str
    local_cover_max_side: int
    local_cover_steps: int
    local_cover_guidance_scale: float
    local_cover_seed: int
    local_cover_max_sequence_length: int
    openai_api_key: str
    audio_separation_engine: str
    demucs_path: Path
    demucs_model: str
    demucs_device: str
    audio_separation_timeout_seconds: int
    uvr_path: Path | None
    unattended_highlights_enabled: bool = False
    highlight_request_chars: int = 24000
    highlight_max_clips: int = 12
    llm_openai_base_url: str = ""
    llm_response_format: str = "json_schema"
    llm_request_timeout_seconds: int = 90
    highlight_llm_checker_enabled: bool = False
    highlight_graph_enabled: bool = False
    highlight_graph_concurrency: int = 2
    highlight_review_max_candidates: int = 36
    ai_remote_max_requests_per_day: int = 500
    ai_remote_max_concurrent: int = 4
    ai_limit_state_dir: Path | None = None
    ai_remote_max_output_tokens: int = 16384
    ai_compatible_output_token_param: str = "auto"

    def cover_routes_to_openrouter(self) -> bool:
        """Whether cover image requests use the OpenRouter route, exactly as covers._generate_images dispatches them.

        Local and Google providers never use COVER_BASE_URL; every other provider takes the OpenRouter route (its
        request format and the COVER_API_KEY-only rule) when it is selected by name or when COVER_BASE_URL points at
        openrouter.ai. The request still goes to COVER_BASE_URL; covers.cover_route_conflict_message rejects
        COVER_PROVIDER=openrouter on the OpenAI host before any request is made.
        """
        provider = self.cover_provider.strip().lower()
        if provider in {"local", "google"}:
            return False
        return provider == "openrouter" or "openrouter.ai" in self.cover_base_url.strip().lower()

    def cover_api_key_for_provider(self) -> str:
        if self.cover_api_key.strip():
            # Dedicated keys may be configured for a trusted custom endpoint.
            return self.cover_api_key.strip()
        try:
            if self.cover_provider.strip().lower() == "google":
                if provider_origin(self.google_base_url) == ("https", "generativelanguage.googleapis.com", 443):
                    return self.google_api_key.strip()
                return ""
            if self.cover_routes_to_openrouter() or self.cover_provider.strip().lower() == "local":
                return ""
            # A shared text key is only eligible for the official OpenAI image
            # route when the key's text route is also official OpenAI.
            official = ("https", "api.openai.com", 443)
            if (provider_origin(self.cover_base_url) == official
                    and provider_origin(self.llm_openai_base_url or "https://api.openai.com/v1") == official):
                return self.openai_api_key.strip()
        except ValueError:
            pass
        return ""

    @classmethod
    def load(cls) -> "Settings":
        env_path = PROJECT_ROOT / ".env"
        example_path = PROJECT_ROOT / ".env.example"
        snapshot = {**_cached_env_file(example_path), **_cached_env_file(env_path)}
        token = _ENV_SNAPSHOT.set(snapshot)
        try:
            return cls._load_inner()
        finally:
            _ENV_SNAPSHOT.reset(token)

    @classmethod
    def _load_inner(cls) -> "Settings":
        root = Path(_env("VIDEO_AUTOMATION_ROOT", str(PROJECT_ROOT))).expanduser()
        local_models_dir = Path(_env("LOCAL_MODELS_DIR", str(root / "models"))).expanduser()
        return cls(
            root=root,
            unattended_highlights_enabled=_bool_env("UNATTENDED_HIGHLIGHTS_ENABLED", False),
            highlight_llm_checker_enabled=_bool_env("HIGHLIGHT_LLM_CHECKER_ENABLED", False),
            highlight_graph_enabled=_bool_env("HIGHLIGHT_GRAPH_ENABLED", False),
            highlight_graph_concurrency=max(1, min(3, _int_env("HIGHLIGHT_GRAPH_CONCURRENCY", 2))),
            highlight_review_max_candidates=max(1, min(150, _int_env("HIGHLIGHT_REVIEW_MAX_CANDIDATES", 36))),
            highlight_request_chars=max(2000, _int_env("HIGHLIGHT_REQUEST_CHARS", 24000)),
            highlight_max_clips=max(1, min(50, _int_env("HIGHLIGHT_MAX_CLIPS", 12))),
            llm_openai_base_url=_env("LLM_OPENAI_BASE_URL", "").rstrip("/"),
            llm_response_format=_env("LLM_RESPONSE_FORMAT", "json_schema"),
            llm_request_timeout_seconds=max(5, min(600, _int_env("LLM_REQUEST_TIMEOUT_SECONDS", 90))),
            ai_remote_max_requests_per_day=max(1, min(100000, _int_env("AI_REMOTE_MAX_REQUESTS_PER_DAY", 500))),
            ai_remote_max_concurrent=max(1, min(16, _int_env("AI_REMOTE_MAX_CONCURRENT", 4))),
            ai_limit_state_dir=_optional_path("AI_LIMIT_STATE_DIR"),
            ai_remote_max_output_tokens=max(256, min(65536, _int_env("AI_REMOTE_MAX_OUTPUT_TOKENS", 16384))),
            ai_compatible_output_token_param=_env("AI_COMPATIBLE_OUTPUT_TOKEN_PARAM", "auto").strip().lower(),
            input_recordings_dir=Path(_env("INPUT_RECORDINGS_DIR", str(root / "input" / "recordings"))),
            jobs_dir=Path(_env("JOBS_DIR", str(root / "processing" / "jobs"))),
            logs_dir=Path(_env("LOGS_DIR", str(root / "logs"))),
            ffmpeg_path=_portable_tool_path(root, "FFMPEG_PATH", "ffmpeg.exe", "ffmpeg"),
            ffprobe_path=_portable_tool_path(root, "FFPROBE_PATH", "ffprobe.exe", "ffprobe"),
            audiowaveform_path=_portable_tool_path(root, "AUDIOWAVEFORM_PATH", "audiowaveform.exe", "audiowaveform"),
            native_waveform_enabled=_bool_env("NATIVE_WAVEFORM_ENABLED", True),
            native_cuts_enabled=_bool_env("NATIVE_CUTS_ENABLED", True),
            high_quality_audio_enabled=_bool_env("HIGH_QUALITY_AUDIO_ENABLED", True),
            whisper_bin=Path(_env("WHISPER_BIN", "whisper")),
            whisper_backend=_env("WHISPER_BACKEND", "faster-whisper"),
            whisper_model=_env("WHISPER_MODEL", "medium"),
            whisper_model_fallbacks=_words_env("WHISPER_MODEL_FALLBACKS", "small"),
            whisper_language=_env("WHISPER_LANGUAGE", "auto"),
            whisper_initial_prompt=_env("WHISPER_INITIAL_PROMPT", DEFAULT_WHISPER_INITIAL_PROMPT),
            whisper_timeout_min_seconds=_int_env("WHISPER_TIMEOUT_MIN_SECONDS", 300),
            whisper_timeout_multiplier=_float_env("WHISPER_TIMEOUT_MULTIPLIER", 10),
            transcribe_attempt_timeout_seconds=max(30, _int_env("TRANSCRIBE_ATTEMPT_TIMEOUT_SECONDS", 900)),
            transcribe_no_progress_timeout_seconds=max(15, _int_env("TRANSCRIBE_NO_PROGRESS_TIMEOUT_SECONDS", 300)),
            transcribe_backend_cooldown_seconds=max(0, _int_env("TRANSCRIBE_BACKEND_COOLDOWN_SECONDS", 1800)),
            transcribe_worker_log_max_bytes=max(1024, _int_env("TRANSCRIBE_WORKER_LOG_MAX_BYTES", 5 * 1024 * 1024)),
            whisper_word_timestamps=_bool_env("WHISPER_WORD_TIMESTAMPS", True),
            whisper_vad_filter=_bool_env("WHISPER_VAD_FILTER", True),
            whisper_condition_on_previous_text=_bool_env("WHISPER_CONDITION_ON_PREVIOUS_TEXT", False),
            whisper_no_speech_threshold=_float_env("WHISPER_NO_SPEECH_THRESHOLD", 0.6),
            whisper_log_prob_threshold=_float_env("WHISPER_LOG_PROB_THRESHOLD", -1.0),
            whisper_repetition_scrub_enabled=_bool_env("WHISPER_REPETITION_SCRUB_ENABLED", True),
            whisper_drop_unreliable_segments=_bool_env("WHISPER_DROP_UNRELIABLE_SEGMENTS", True),
            faster_whisper_device=_env("FASTER_WHISPER_DEVICE", "cuda"),
            faster_whisper_compute_type=_env("FASTER_WHISPER_COMPUTE_TYPE", "int8_float16"),
            faster_whisper_batch_size=max(1, _int_env("FASTER_WHISPER_BATCH_SIZE", 8)),
            funasr_model=_env("FUNASR_MODEL", "paraformer-zh"),
            funasr_vad_model=_env("FUNASR_VAD_MODEL", "fsmn-vad"),
            funasr_punc_model=_env("FUNASR_PUNC_MODEL", "ct-punc"),
            funasr_device=_env("FUNASR_DEVICE", "cuda:0"),
            funasr_hotwords=_env("FUNASR_HOTWORDS", ""),
            funasr_batch_size_s=_int_env("FUNASR_BATCH_SIZE_S", 300),
            funasr_max_segment_ms=_int_env("FUNASR_MAX_SEGMENT_MS", 60000),
            funasr_persistent_worker=_bool_env("FUNASR_PERSISTENT_WORKER", True),
            transcribe_audio_filter=_env("TRANSCRIBE_AUDIO_FILTER", ""),
            profanity_words=_words_env("PROFANITY_WORDS", DEFAULT_PROFANITY_WORDS),
            subtitle_replacements=_replacements_env("SUBTITLE_REPLACEMENTS"),
            subtitle_censor_replacement=_env("SUBTITLE_CENSOR_REPLACEMENT", DEFAULT_SUBTITLE_CENSOR_REPLACEMENT),
            subtitle_min_duration_seconds=_float_env("SUBTITLE_MIN_DURATION_SECONDS", 0.3),
            subtitle_music_vocal_filter_enabled=_bool_env("SUBTITLE_MUSIC_VOCAL_FILTER_ENABLED", True),
            subtitle_music_vocal_min_duration_seconds=_float_env("SUBTITLE_MUSIC_VOCAL_MIN_DURATION_SECONDS", 1.5),
            subtitle_music_vocal_min_chars_per_second=_float_env("SUBTITLE_MUSIC_VOCAL_MIN_CHARS_PER_SECOND", 1.8),
            subtitle_music_vocal_min_avg_probability=_float_env("SUBTITLE_MUSIC_VOCAL_MIN_AVG_PROBABILITY", 0.0),
            subtitle_music_vocal_patterns=_words_env("SUBTITLE_MUSIC_VOCAL_PATTERNS", ""),
            file_stable_seconds=_float_env("FILE_STABLE_SECONDS", 8),
            poll_interval_seconds=_float_env("POLL_INTERVAL_SECONDS", 5),
            silence_min_length_seconds=_float_env("SILENCE_MIN_LENGTH_SECONDS", 0.8),
            silence_min_gap_seconds=_float_env("SILENCE_MIN_GAP_SECONDS", 0.35),
            cut_min_clip_seconds=_float_env("CUT_MIN_CLIP_SECONDS", 2.0),
            cut_merge_gap_seconds=_float_env("CUT_MERGE_GAP_SECONDS", 1.5),
            clip_refinement_enabled=_bool_env("CLIP_REFINEMENT_ENABLED", True),
            clip_refinement_max_attempts=max(1, _int_env("CLIP_REFINEMENT_MAX_ATTEMPTS", 3)),
            clip_refinement_time_budget_seconds=max(
                0.05, _float_env("CLIP_REFINEMENT_TIME_BUDGET_SECONDS", 5.0)
            ),
            clip_refinement_boundary_tolerance_seconds=max(
                0.0, _float_env("CLIP_REFINEMENT_BOUNDARY_TOLERANCE_SECONDS", 0.08)
            ),
            clip_refinement_max_shift_seconds=max(
                0.0, _float_env("CLIP_REFINEMENT_MAX_SHIFT_SECONDS", 0.75)
            ),
            silence_threshold_db=_float_env("SILENCE_THRESHOLD_DB", -35),
            freeze_noise_db=_float_env("FREEZE_NOISE_DB", -60),
            freeze_min_duration_seconds=_float_env("FREEZE_MIN_DURATION_SECONDS", 2),
            scene_threshold=_float_env("SCENE_THRESHOLD", 0.3),
            source_integrity_scan_enabled=_bool_env("SOURCE_INTEGRITY_SCAN_ENABLED", True),
            source_integrity_scan_timeout_multiplier=_float_env("SOURCE_INTEGRITY_SCAN_TIMEOUT_MULTIPLIER", 3.0),
            source_integrity_scan_max_errors=max(1, _int_env("SOURCE_INTEGRITY_SCAN_MAX_ERRORS", 40)),
            visual_detect_keyframes_only=_bool_env("VISUAL_DETECT_KEYFRAMES_ONLY", True),
            visual_detect_fps=_float_env("VISUAL_DETECT_FPS", 2.0),
            visual_detect_width=_int_env("VISUAL_DETECT_WIDTH", 480),
            ass_font_name=_env("ASS_FONT_NAME", "Microsoft YaHei"),
            ass_preset=_env("ASS_PRESET", "classic"),
            ass_font_size=_int_env("ASS_FONT_SIZE", 56),
            ass_primary_color=_env("ASS_PRIMARY_COLOR", "&H00FFFFFF"),
            ass_outline_color=_env("ASS_OUTLINE_COLOR", "&H00000000"),
            ass_back_color=_env("ASS_BACK_COLOR", "&H64000000"),
            ass_alignment=_int_env("ASS_ALIGNMENT", 2),
            ass_margin_v=_int_env("ASS_MARGIN_V", 90),
            ass_outline=_float_env("ASS_OUTLINE", 3),
            ass_shadow=_float_env("ASS_SHADOW", 1),
            ass_max_lines=max(1, _int_env("ASS_MAX_LINES", 2)),
            ass_vertical_font_size=max(0, _int_env("ASS_VERTICAL_FONT_SIZE", 44)),
            api_host=_env("API_HOST", "127.0.0.1"),
            api_allow_remote=_bool_env("API_ALLOW_REMOTE", False),
            api_port=_int_env("API_PORT", 8765),
            api_parallel_jobs=max(1, _int_env("API_PARALLEL_JOBS", 2)),
            api_batch_limit=max(1, _int_env("API_BATCH_LIMIT", 30)),
            api_allowed_origins=_words_env("API_ALLOWED_ORIGINS", ""),
            recording_upload_max_bytes=max(0, _int_env("RECORDING_UPLOAD_MAX_BYTES", 20 * 1024 * 1024 * 1024)),
            min_free_disk_bytes=max(0, _int_env("MIN_FREE_DISK_BYTES", 1024 * 1024 * 1024)),
            job_disk_multiplier=max(1.0, _float_env("JOB_DISK_MULTIPLIER", 2.0)),
            llm_provider=_env("LLM_PROVIDER", "openai"),
            llm_model=_env("LLM_MODEL", ""),
            llm_fallback_provider=_env("LLM_FALLBACK_PROVIDER", ""),
            llm_max_repair_retries=max(0, _int_env("LLM_MAX_REPAIR_RETRIES", 2)),
            local_models_dir=local_models_dir,
            local_llm_server_path=Path(_env("LOCAL_LLM_SERVER_PATH", "llama-server")).expanduser(),
            local_llm_model_path=Path(
                _env(
                    "LOCAL_LLM_MODEL_PATH",
                    str(local_models_dir / "local-text" / "model.gguf"),
                )
            ).expanduser(),
            local_llm_base_url=_env("LOCAL_LLM_BASE_URL", "http://127.0.0.1:8766/v1"),
            local_llm_context_size=max(4096, _int_env("LOCAL_LLM_CONTEXT_SIZE", 16384)),
            local_llm_gpu_layers=max(0, _int_env("LOCAL_LLM_GPU_LAYERS", 99)),
            local_llm_threads=max(1, _int_env("LOCAL_LLM_THREADS", 12)),
            local_llm_startup_timeout_seconds=max(
                30, _int_env("LOCAL_LLM_STARTUP_TIMEOUT_SECONDS", 300)
            ),
            local_llm_request_timeout_seconds=max(
                30, _int_env("LOCAL_LLM_REQUEST_TIMEOUT_SECONDS", 900)
            ),
            llm_translation_batch_size=max(1, _int_env("LLM_TRANSLATION_BATCH_SIZE", 24)),
            llm_translation_batch_chars=max(500, _int_env("LLM_TRANSLATION_BATCH_CHARS", 6000)),
            metadata_fallback_heuristic=_bool_env("METADATA_FALLBACK_HEURISTIC", True),
            google_api_key=_secret_env("GOOGLE_API_KEY", ""),
            google_base_url=_env("GOOGLE_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
            publish_enabled=_bool_env("PUBLISH_ENABLED", False),
            publish_providers=_words_env("PUBLISH_PROVIDERS", ""),
            bilibili_api_base_url=_env("BILIBILI_API_BASE_URL", ""),
            bilibili_api_endpoints={
                "validate": _env("BILIBILI_VALIDATE_PATH", ""),
                "create_upload": _env("BILIBILI_CREATE_UPLOAD_PATH", ""),
                "complete_upload": _env("BILIBILI_COMPLETE_UPLOAD_PATH", ""),
                "publish": _env("BILIBILI_PUBLISH_PATH", ""),
                "query": _env("BILIBILI_QUERY_PATH", ""),
            },
            export_platforms=_words_env("EXPORT_PLATFORMS", "douyin,bilibili,youtube_shorts"),
            render_video_encoder=_env("RENDER_VIDEO_ENCODER", "libx264"),
            render_segment_parallel_enabled=_bool_env("RENDER_SEGMENT_PARALLEL_ENABLED", False),
            render_segment_workers=max(1, min(8, _int_env("RENDER_SEGMENT_WORKERS", 2))),
            platform_variants_enabled=_bool_env("PLATFORM_VARIANTS_ENABLED", False),
            render_output_fps=max(0, _int_env("RENDER_OUTPUT_FPS", 30)),
            render_x264_preset=_env("RENDER_X264_PRESET", "medium"),
            render_x264_crf=max(0, _int_env("RENDER_X264_CRF", 0)),
            render_nvenc_preset=_env("RENDER_NVENC_PRESET", "p5"),
            render_nvenc_cq=max(1, _int_env("RENDER_NVENC_CQ", 21)),
            render_nvenc_preview_preset=_env("RENDER_NVENC_PREVIEW_PRESET", "p4"),
            render_nvenc_preview_cq=max(1, _int_env("RENDER_NVENC_PREVIEW_CQ", 25)),
            web_preview_enabled=_bool_env("WEB_PREVIEW_ENABLED", True),
            web_preview_max_width=max(320, _int_env("WEB_PREVIEW_MAX_WIDTH", 960)),
            web_preview_max_height=max(320, _int_env("WEB_PREVIEW_MAX_HEIGHT", 960)),
            web_preview_fps=max(1, _int_env("WEB_PREVIEW_FPS", 24)),
            web_preview_video_bitrate=_env("WEB_PREVIEW_VIDEO_BITRATE", "1200k"),
            bgm_path=_optional_path("BGM_PATH"),
            bgm_volume=_float_env("BGM_VOLUME", 0.16),
            source_audio_volume=_float_env("SOURCE_AUDIO_VOLUME", 1.0),
            vertical_mode=_env("VERTICAL_MODE", "blur"),
            crop_anchor_x=_float_env("CROP_ANCHOR_X", 0.5),
            crop_anchor_y=_float_env("CROP_ANCHOR_Y", 0.5),
            webhook_url=_env("WEBHOOK_URL", ""),
            cover_provider=_env("COVER_PROVIDER", "openai"),
            cover_model=_env("COVER_MODEL", "gpt-image-2"),
            cover_fallback_local=_bool_env("COVER_FALLBACK_LOCAL", True),
            cover_count=_int_env("COVER_COUNT", 3),
            cover_aspects=_words_env("COVER_ASPECTS", "9:16,16:9"),
            cover_quality=_env("COVER_QUALITY", "medium"),
            cover_output_format=_env("COVER_OUTPUT_FORMAT", "jpeg"),
            cover_title_font=_env("COVER_TITLE_FONT", "Microsoft YaHei"),
            cover_base_url=_env("COVER_BASE_URL", "https://api.openai.com/v1"),
            cover_api_key=_secret_env("COVER_API_KEY", ""),
            cover_http_referer=_env("COVER_HTTP_REFERER", ""),
            cover_app_title=_env("COVER_APP_TITLE", "Video Automation"),
            cover_modalities=_words_env("COVER_MODALITIES", "image,text"),
            local_cover_model_path=Path(
                _env(
                    "LOCAL_COVER_MODEL_PATH",
                    str(local_models_dir / "local-cover"),
                )
            ).expanduser(),
            local_cover_device=_env("LOCAL_COVER_DEVICE", "cuda"),
            local_cover_quantization=_env("LOCAL_COVER_QUANTIZATION", "nf4"),
            local_cover_max_side=max(512, _int_env("LOCAL_COVER_MAX_SIDE", 1024)),
            local_cover_steps=max(1, _int_env("LOCAL_COVER_STEPS", 4)),
            local_cover_guidance_scale=max(
                0.0, _float_env("LOCAL_COVER_GUIDANCE_SCALE", 1.0)
            ),
            local_cover_seed=_int_env("LOCAL_COVER_SEED", 42),
            local_cover_max_sequence_length=max(
                64, _int_env("LOCAL_COVER_MAX_SEQUENCE_LENGTH", 512)
            ),
            openai_api_key=_secret_env("OPENAI_API_KEY", ""),
            audio_separation_engine=_env("AUDIO_SEPARATION_ENGINE", "plan"),
            demucs_path=_portable_tool_path(root, "DEMUCS_PATH", "demucs.exe", "demucs"),
            demucs_model=_env("DEMUCS_MODEL", "htdemucs"),
            demucs_device=_env("DEMUCS_DEVICE", "auto"),
            audio_separation_timeout_seconds=max(60, _int_env("AUDIO_SEPARATION_TIMEOUT_SECONDS", 7200)),
            uvr_path=_optional_path("UVR_PATH"),
        )


def _optional_path(name: str) -> Path | None:
    raw = _env(name, "")
    return Path(raw) if raw else None


def _words_env(name: str, default: str) -> tuple[str, ...]:
    raw = _env(name, default)
    words = []
    for item in raw.replace("\n", ",").replace("\uff0c", ",").split(","):
        value = item.strip()
        if value:
            words.append(value)
    return tuple(dict.fromkeys(words))


def _replacements_env(name: str) -> tuple[tuple[str, str], ...]:
    raw = _env(name, "")
    pairs: list[tuple[str, str]] = []
    for item in raw.replace("\n", ",").replace("\uff0c", ",").split(","):
        value = item.strip()
        if not value or "=>" not in value:
            continue
        source, target = value.split("=>", 1)
        source = source.strip()
        target = target.strip()
        if source:
            pairs.append((source, target))
    return tuple(dict.fromkeys(pairs))
