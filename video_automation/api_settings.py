from __future__ import annotations

import os
import re
import threading
import tempfile
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from .credentials import CONFIG_SECRET_REFERENCES, SystemCredentialStore
from .io_utils import write_text_atomic
from .url_security import provider_origin, require_http_url


EDITABLE_ENV_KEYS = {
    "INPUT_RECORDINGS_DIR",
    "JOBS_DIR",
    "LOGS_DIR",
    "FFMPEG_PATH",
    "FFPROBE_PATH",
    "AUDIOWAVEFORM_PATH",
    "WHISPER_BIN",
    "WHISPER_BACKEND",
    "WHISPER_MODEL",
    "WHISPER_MODEL_FALLBACKS",
    "WHISPER_LANGUAGE",
    "WHISPER_INITIAL_PROMPT",
    "FASTER_WHISPER_DEVICE",
    "FASTER_WHISPER_COMPUTE_TYPE",
    "FASTER_WHISPER_BATCH_SIZE",
    "WHISPER_WORD_TIMESTAMPS",
    "WHISPER_VAD_FILTER",
    "TRANSCRIBE_AUDIO_FILTER",
    "SILENCE_THRESHOLD_DB",
    "SILENCE_MIN_LENGTH_SECONDS",
    "SILENCE_MIN_GAP_SECONDS",
    "CUT_MIN_CLIP_SECONDS",
    "CUT_MERGE_GAP_SECONDS",
    "CLIP_REFINEMENT_ENABLED",
    "CLIP_REFINEMENT_MAX_ATTEMPTS",
    "CLIP_REFINEMENT_TIME_BUDGET_SECONDS",
    "CLIP_REFINEMENT_BOUNDARY_TOLERANCE_SECONDS",
    "CLIP_REFINEMENT_MAX_SHIFT_SECONDS",
    "SCENE_THRESHOLD",
    "SOURCE_INTEGRITY_SCAN_ENABLED",
    "ASS_PRESET",
    "ASS_FONT_NAME",
    "ASS_FONT_SIZE",
    "ASS_VERTICAL_FONT_SIZE",
    "ASS_MAX_LINES",
    "ASS_MARGIN_V",
    "ASS_OUTLINE",
    "ASS_SHADOW",
    "SUBTITLE_CENSOR_REPLACEMENT",
    "SUBTITLE_MIN_DURATION_SECONDS",
    "RENDER_VIDEO_ENCODER",
    "RENDER_OUTPUT_FPS",
    "RENDER_X264_PRESET",
    "RENDER_X264_CRF",
    "RENDER_NVENC_PRESET",
    "RENDER_NVENC_CQ",
    "RENDER_NVENC_PREVIEW_PRESET",
    "RENDER_NVENC_PREVIEW_CQ",
    "WEB_PREVIEW_ENABLED",
    "WEB_PREVIEW_MAX_WIDTH",
    "WEB_PREVIEW_MAX_HEIGHT",
    "WEB_PREVIEW_FPS",
    "WEB_PREVIEW_VIDEO_BITRATE",
    "BGM_VOLUME",
    "SOURCE_AUDIO_VOLUME",
    "COVER_PROVIDER",
    "COVER_BASE_URL",
    "COVER_MODEL",
    "COVER_API_KEY",
    "COVER_HTTP_REFERER",
    "COVER_APP_TITLE",
    "COVER_COUNT",
    "COVER_QUALITY",
    "COVER_OUTPUT_FORMAT",
    "COVER_MODALITIES",
    "LOCAL_COVER_MODEL_PATH",
    "LOCAL_COVER_DEVICE",
    "LOCAL_COVER_QUANTIZATION",
    "LOCAL_COVER_MAX_SIDE",
    "LOCAL_COVER_STEPS",
    "LOCAL_COVER_GUIDANCE_SCALE",
    "LOCAL_COVER_SEED",
    "LOCAL_COVER_MAX_SEQUENCE_LENGTH",
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LOCAL_MODELS_DIR",
    "LOCAL_LLM_SERVER_PATH",
    "LOCAL_LLM_MODEL_PATH",
    "LOCAL_LLM_BASE_URL",
    "LOCAL_LLM_CONTEXT_SIZE",
    "LOCAL_LLM_GPU_LAYERS",
    "LOCAL_LLM_THREADS",
    "LOCAL_LLM_STARTUP_TIMEOUT_SECONDS",
    "LOCAL_LLM_REQUEST_TIMEOUT_SECONDS",
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_BASE_URL",
    "API_BATCH_LIMIT",
    "RECORDING_UPLOAD_MAX_BYTES",
    "NATIVE_WAVEFORM_ENABLED",
    "NATIVE_CUTS_ENABLED",
    "HIGH_QUALITY_AUDIO_ENABLED",
    "AUDIO_SEPARATION_ENGINE",
    "DEMUCS_PATH",
    "DEMUCS_MODEL",
    "DEMUCS_DEVICE",
    "AUDIO_SEPARATION_TIMEOUT_SECONDS",
}

# These settings control the executable launched by the Python process, not
# merely a model or media filename. A browser session is not OS-level consent
# to start another executable.
WEB_TOOL_PATH_SETTINGS = {
    "FFMPEG_PATH": "ffmpeg_path",
    "FFPROBE_PATH": "ffprobe_path",
    "AUDIOWAVEFORM_PATH": "audiowaveform_path",
    "WHISPER_BIN": "whisper_bin",
    "DEMUCS_PATH": "demucs_path",
    "LOCAL_LLM_SERVER_PATH": "local_llm_server_path",
}
# These roots, local model bundles and raw filter graphs can exercise file or
# subprocess authority independently of an executable path. They are always
# owner-only .env configuration, even when the legacy executable opt-in is set.
WEB_TRUSTED_CONFIG_SETTINGS = {
    "INPUT_RECORDINGS_DIR": "input_recordings_dir",
    "JOBS_DIR": "jobs_dir",
    "LOGS_DIR": "logs_dir",
    "LOCAL_MODELS_DIR": "local_models_dir",
    "LOCAL_COVER_MODEL_PATH": "local_cover_model_path",
    "LOCAL_LLM_MODEL_PATH": "local_llm_model_path",
    "TRANSCRIBE_AUDIO_FILTER": "transcribe_audio_filter",
}
WEB_TOOL_PATH_OPT_IN = "VIDEO_AUTOMATION_ALLOW_WEB_TOOL_PATHS"

# Preserve ordinary bundled model choices but never accept browser-provided
# model paths, repository URLs or arbitrary code/model loading identifiers.
_WEB_WHISPER_MODEL = re.compile(r"(?:tiny|base|small|medium)(?:\.en)?|large(?:-v[123])?|large-v3-turbo|turbo|distil-(?:small\.en|medium\.en|large-v[23])")
_WEB_DEMUCS_MODEL = re.compile(r"htdemucs(?:_ft|_6s)?|hdemucs_mmi|mdx(?:_extra)?(?:_q)?|demucs(?:_extra)?|tasnet(?:_extra)?")



def safe_builtin_model_selection(field: str, value: Any) -> bool:
    """Allow only the same bundled names trusted by Web Settings."""
    if field == "whisper_model_fallbacks":
        return isinstance(value, (list, tuple)) and all(
            isinstance(name, str) and _WEB_WHISPER_MODEL.fullmatch(name) for name in value
        )
    pattern = {"whisper_model": _WEB_WHISPER_MODEL, "demucs_model": _WEB_DEMUCS_MODEL}.get(field)
    return bool(pattern and isinstance(value, str) and pattern.fullmatch(value))


def web_tool_paths_allowed() -> bool:
    # Only the actual parent process environment is consulted. Never .env,
    # a web request, or the regular configuration values returned to clients.
    return os.environ.get(WEB_TOOL_PATH_OPT_IN) == "1"


class WebToolPathForbidden(ValueError):
    def __init__(self, keys: list[str]):
        self.keys = keys
        super().__init__(
            "Trusted paths and advanced local configuration are read-only in Web Settings: "
            + ", ".join(keys)
            + ". Edit them in .env and restart the application."
        )


def restrict_web_tool_path_updates(settings: Any, updates: dict[str, str]) -> dict[str, str]:
    """Refuse all changed protected paths before any write or executable probe."""
    protected = dict(WEB_TRUSTED_CONFIG_SETTINGS)
    if not web_tool_paths_allowed():
        protected.update(WEB_TOOL_PATH_SETTINGS)
    changed = {
        key for key, attr in protected.items()
        if key in updates and updates[key] != str(getattr(settings, attr))
    }
    # Existing owner-specified models/paths remain functional and an unchanged
    # full form may be submitted. New choices through the web are built-in IDs.
    for key, attr, pattern in (
        ("WHISPER_MODEL", "whisper_model", _WEB_WHISPER_MODEL),
        ("WHISPER_MODEL_FALLBACKS", "whisper_model_fallbacks", _WEB_WHISPER_MODEL),
        ("DEMUCS_MODEL", "demucs_model", _WEB_DEMUCS_MODEL),
    ):
        if key not in updates:
            continue
        value = updates[key]
        if key == "WHISPER_MODEL_FALLBACKS":
            values = tuple(part.strip() for part in re.split(r"[,，]", value) if part.strip())
            unchanged = values == getattr(settings, attr)
        else:
            values = (value,)
            unchanged = value == str(getattr(settings, attr))
        if all(pattern.fullmatch(name) for name in values):
            continue
        if unchanged:
            protected[key] = attr
        else:
            changed.add(key)
    if changed:
        raise WebToolPathForbidden(sorted(changed))
    # Unchanged protected values are not persisted back to .env.
    return {key: value for key, value in updates.items() if key not in protected}


SETTINGS_UPDATE_LOCK = threading.RLock()


def _safe_origin(url: str) -> tuple[str, str, int] | None:
    try:
        return provider_origin(url)
    except ValueError:
        return None


def restrict_web_provider_route_updates(settings: Any, updates: dict[str, str]) -> dict[str, str]:
    """Do not silently transfer an existing or newly supplied key to a new origin.

    The credential store and .env are distinct stores; requiring separate
    successful clear, route-change and key-entry operations prevents a partial
    write from binding an existing key to a different provider. This check must
    precede every Web Settings write, while holding SETTINGS_UPDATE_LOCK.
    """
    def candidate(name: str, attr: str, default: str) -> str:
        if name in updates:
            return updates[name] or default
        return str(getattr(settings, attr) or default)

    openai_default = "https://api.openai.com/v1"
    google_default = "https://generativelanguage.googleapis.com/v1beta"
    old_text = _safe_origin(settings.llm_openai_base_url or openai_default)
    new_text = _safe_origin(candidate("LLM_OPENAI_BASE_URL", "llm_openai_base_url", openai_default))
    old_google = _safe_origin(settings.google_base_url)
    new_google = _safe_origin(candidate("GOOGLE_BASE_URL", "google_base_url", google_default))
    old_cover_provider = settings.cover_provider.strip().lower()
    new_cover_provider = candidate("COVER_PROVIDER", "cover_provider", "openai").strip().lower()

    def cover_target(provider: str, google_origin, base: str):
        if provider == "local":
            return None
        if provider == "google":
            return google_origin
        return _safe_origin(base)

    old_cover = cover_target(old_cover_provider, old_google, settings.cover_base_url)
    new_cover = cover_target(new_cover_provider, new_google, candidate("COVER_BASE_URL", "cover_base_url", openai_default))
    for name, old, new, secret in (
        ("OPENAI_API_KEY", old_text, new_text, settings.openai_api_key),
        ("GOOGLE_API_KEY", old_google, new_google, settings.google_api_key),
        ("COVER_API_KEY", old_cover, new_cover, settings.cover_api_key),
    ):
        if old != new and (secret.strip() or updates.get(name, "").strip()):
            raise ValueError(
                f"Changing the provider origin requires a separate successful clear of {name}, "
                "then save the endpoint, then enter the endpoint-specific key. "
                "Alternatively configure the trusted endpoint and key in the local .env and restart."
            )
    return updates


SECRET_ENV_KEYS = frozenset(CONFIG_SECRET_REFERENCES)
_ENV_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


class CredentialBackend(Protocol):
    def get(self, reference: str) -> str | None: ...
    def set(self, reference: str, secret: str) -> None: ...
    def delete(self, reference: str) -> None: ...


class CredentialUpdateError(RuntimeError):
    """Raised when a secret cannot be committed to the OS credential store."""

    def __init__(self, key: str, reason: str):
        self.key = key
        self.reason = reason
        super().__init__(f"{reason}: {key}")


def _store_verified_secret(
    store: CredentialBackend,
    *,
    key: str,
    reference: str,
    secret: str,
) -> None:
    try:
        store.set(reference, secret)
    except Exception:
        raise CredentialUpdateError(key, "credential write failed") from None
    try:
        committed = store.get(reference)
    except Exception:
        raise CredentialUpdateError(key, "credential verification failed") from None
    if committed != secret:
        raise CredentialUpdateError(key, "credential verification failed")


def _delete_verified_secret(
    store: CredentialBackend,
    *,
    key: str,
    reference: str,
) -> None:
    try:
        store.delete(reference)
        committed = store.get(reference)
    except Exception:
        raise CredentialUpdateError(key, "credential deletion failed") from None
    if committed is not None:
        raise CredentialUpdateError(key, "credential deletion failed")


def normalize_env_updates(raw_updates: dict[str, Any]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for raw_key, raw_value in raw_updates.items():
        key = str(raw_key).strip().upper()
        if key not in EDITABLE_ENV_KEYS:
            raise ValueError(f"setting is not editable: {key}")
        if raw_value is None:
            value = ""
        elif isinstance(raw_value, bool):
            value = "true" if raw_value else "false"
        else:
            value = str(raw_value)
        # The .env parser uses splitlines(), which includes Unicode separators.
        # Reject them all before writing to avoid injecting additional keys.
        if any(separator in value for separator in ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")):
            raise ValueError(f"setting cannot contain newlines: {key}")
        if any(ord(char) < 32 and char != "\t" for char in value):
            raise ValueError(f"setting contains invalid control characters: {key}")
        if key in {"COVER_BASE_URL", "GOOGLE_BASE_URL", "LOCAL_LLM_BASE_URL"} and value.strip():
            valid_url = require_http_url(value)
            if urlsplit(valid_url).query:
                raise ValueError(f"provider base URL cannot contain a query: {key}")
        updates[key] = value.strip()
    if not updates:
        raise ValueError("no editable settings provided")
    return updates


def update_env_file(
    root: Path,
    updates: dict[str, str],
    *,
    remove_keys: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    env_path = root / ".env"
    existing_lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    pending = {str(key).upper(): str(value) for key, value in updates.items()}
    removals = {str(key).upper() for key in remove_keys}
    for key in removals:
        pending.pop(key, None)
    changed: set[str] = set()
    output_lines: list[str] = []
    for line in existing_lines:
        match = _ENV_LINE_RE.match(line)
        if not match:
            output_lines.append(line)
            continue
        key = match.group(1).upper()
        if key in removals:
            changed.add(key)
            continue
        if key not in pending:
            output_lines.append(line)
            continue
        output_lines.append(f"{key}={pending.pop(key)}")
        changed.add(key)
    if pending:
        if output_lines and output_lines[-1].strip():
            output_lines.append("")
        output_lines.append("# Updated from Web Settings")
        for key in sorted(pending):
            output_lines.append(f"{key}={pending[key]}")
            changed.add(key)
    write_text_atomic(env_path, "\n".join(output_lines).rstrip() + "\n")
    return changed


def normalize_web_secret_intent(raw_updates: dict[str, Any], clear_secret: Any = None) -> str | None:
    """A clear is a separate explicit request, not the blank password in a form."""
    if clear_secret is None:
        return None
    if (not isinstance(clear_secret, str) or clear_secret not in SECRET_ENV_KEYS
            or set(raw_updates) != {clear_secret} or raw_updates[clear_secret] != ""):
        raise ValueError("Clearing a key requires one explicit empty secret field and its matching clear_secret.")
    return clear_secret


def _credential_reference(root: Path, key: str, values: dict[str, str]) -> str:
    reference_key = f"{key}_REF"
    if key in os.environ or reference_key in os.environ:
        raise ValueError(f"{key} is controlled by the process environment. Change it locally and restart.")
    reference = (values.get(reference_key) or CONFIG_SECRET_REFERENCES[key]).strip()
    # A custom reference may intentionally be shared by a local OS owner, but
    # mutating it through Web Settings could silently rebind a different route.
    for other in SECRET_ENV_KEYS - {key}:
        other_ref = (os.environ.get(f"{other}_REF") or values.get(f"{other}_REF")
                     or CONFIG_SECRET_REFERENCES[other]).strip()
        if reference == other_ref:
            raise ValueError("Shared credential references must be changed in the local configuration and restarted.")
    return reference


def _previous_secret(store: CredentialBackend, key: str, reference: str) -> str | None:
    try:
        return store.get(reference)
    except Exception:
        raise CredentialUpdateError(key, "credential read failed") from None


def _restore_credentials(store: CredentialBackend, backups: list[tuple[str, str, str | None]]) -> None:
    failed: list[str] = []
    for key, reference, value in reversed(backups):
        try:
            if store.get(reference) == value:
                continue
            if value is None:
                _delete_verified_secret(store, key=key, reference=reference)
            else:
                _store_verified_secret(store, key=key, reference=reference, secret=value)
        except Exception:
            failed.append(key)
    if failed:
        raise CredentialUpdateError(", ".join(failed), "credential rollback could not be verified; check the local credential store") from None


def _env_snapshot(root: Path) -> bytes | None:
    try:
        return (root / ".env").read_bytes()
    except FileNotFoundError:
        return None


def _restore_env(root: Path, previous: bytes | None) -> None:
    if _env_snapshot(root) == previous:
        return
    path = root / ".env"
    if previous is None:
        path.unlink(missing_ok=True)
        return
    # Roll back exact bytes (including original line endings) if a write failed
    # after replacement. A private same-directory temp prevents partial restore.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=root, prefix=".env.rollback-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(previous)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def clear_settings_secret(root: Path, key: str, *, credential_store: CredentialBackend | None = None) -> set[str]:
    if key not in SECRET_ENV_KEYS:
        raise ValueError("Unknown secret setting.")
    values = env_file_values(root)
    reference_key = f"{key}_REF"
    reference = _credential_reference(root, key, values)
    if key not in values and reference_key not in values:
        return set()
    previous_env = _env_snapshot(root)
    backups: list[tuple[str, str, str | None]] = []
    store = credential_store
    try:
        if values.get(reference_key, "").strip():
            store = store or SystemCredentialStore()
            previous = _previous_secret(store, key, reference)
            backups.append((key, reference, previous))
            if previous is not None:
                _delete_verified_secret(store, key=key, reference=reference)
        update_env_file(root, {}, remove_keys={key, reference_key})
    except Exception:
        try:
            if store is not None:
                _restore_credentials(store, backups)
        finally:
            _restore_env(root, previous_env)
        raise
    return {key}


def apply_settings_updates(
    root: Path,
    updates: dict[str, str],
    *,
    credential_store: CredentialBackend | None = None,
) -> set[str]:
    # Empty password fields always mean keep the existing credential. The
    # explicit clear endpoint calls clear_settings_secret separately.
    updates = {key: value for key, value in updates.items() if key not in SECRET_ENV_KEYS or value.strip()}
    if not updates:
        return set()
    regular_updates = {key: value for key, value in updates.items() if key not in SECRET_ENV_KEYS}
    secret_updates = {key: value for key, value in updates.items() if key in SECRET_ENV_KEYS}
    reference_updates: dict[str, str] = {}
    removed_keys: set[str] = set()
    backups: list[tuple[str, str, str | None]] = []
    store = credential_store
    previous_env = _env_snapshot(root)
    values = env_file_values(root) if secret_updates else {}
    references = {key: _credential_reference(root, key, values) for key in secret_updates}
    try:
        if secret_updates:
            store = store or SystemCredentialStore()
            for key, secret in secret_updates.items():
                reference = references[key]
                backups.append((key, reference, _previous_secret(store, key, reference)))
                _store_verified_secret(store, key=key, reference=reference, secret=secret)
                reference_updates[f"{key}_REF"] = reference
                removed_keys.add(key)
        update_env_file(root, {**regular_updates, **reference_updates}, remove_keys=removed_keys)
    except Exception:
        try:
            if store is not None:
                _restore_credentials(store, backups)
        finally:
            _restore_env(root, previous_env)
        raise
    return set(updates)


def legacy_secret_keys(root: Path) -> set[str]:
    values = env_file_values(root)
    return {key for key in SECRET_ENV_KEYS if values.get(key, "").strip()}


def migrate_legacy_secrets(
    root: Path,
    *,
    credential_store: CredentialBackend | None = None,
) -> set[str]:
    values = env_file_values(root)
    secrets = {key: values[key] for key in SECRET_ENV_KEYS if values.get(key, "").strip()}
    if not secrets:
        return set()
    store = credential_store or SystemCredentialStore()
    reference_updates: dict[str, str] = {}
    for key, secret in secrets.items():
        reference_key = f"{key}_REF"
        reference = (
            os.environ.get(reference_key)
            or values.get(reference_key)
            or CONFIG_SECRET_REFERENCES[key]
        ).strip()
        _store_verified_secret(
            store,
            key=key,
            reference=reference,
            secret=secret,
        )
        reference_updates[reference_key] = reference
    try:
        update_env_file(root, reference_updates, remove_keys=set(secrets))
    except OSError as exc:
        raise CredentialUpdateError(".env", "credential references could not be saved") from exc
    return set(secrets)


def env_file_values(root: Path) -> dict[str, str]:
    path = root / ".env"
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().upper()] = value.strip().strip('"').strip("'")
    return values
