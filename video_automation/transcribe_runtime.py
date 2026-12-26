from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import Settings
from .io_utils import read_json_file
from .process_tree import attach_process_tree, process_group_popen_kwargs, terminate_process_tree
from .task_queue import QueueControlRequested
from .transcribe_worker import WorkerInfrastructureError


MAX_TRANSCRIPTION_PROCESS_OUTPUT_BYTES = 256 * 1024
TRANSCRIPT_FILES = ("transcript.txt", "transcript.srt", "transcript.json")  # the JSON is written last
_CUE_TIMES = re.compile(r"\d+:\d\d:\d\d[,.]\d+\s*-->\s*\d+:\d\d:\d\d[,.]\d+")


def _run_transcription_process(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: float,
    heartbeat_path: Path | None = None,
    no_progress_timeout: float | None = None,
    control_callback: Callable[[], str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    initial_action = control_callback() if control_callback else None
    if initial_action in {"paused", "canceled"}:
        raise QueueControlRequested(initial_action)
    deadline = time.monotonic() + max(0.01, float(timeout))
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=stdout_file,
            stderr=stderr_file,
            **process_group_popen_kwargs(),
        )
        attach_process_tree(process)
        last_progress_at = time.monotonic()
        last_heartbeat_mtime_ns = 0
        last_phase = "process_started"
        try:
            while process.poll() is None:
                action = control_callback() if control_callback else None
                if action in {"paused", "canceled"}:
                    raise QueueControlRequested(action)
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
                if heartbeat_path is not None:
                    try:
                        heartbeat_mtime_ns = heartbeat_path.stat().st_mtime_ns
                    except OSError:
                        heartbeat_mtime_ns = 0
                    if heartbeat_mtime_ns and heartbeat_mtime_ns != last_heartbeat_mtime_ns:
                        last_heartbeat_mtime_ns = heartbeat_mtime_ns
                        last_progress_at = time.monotonic()
                        heartbeat = read_json_file(heartbeat_path)
                        if isinstance(heartbeat, dict):
                            last_phase = str(heartbeat.get("phase") or last_phase)
                    if no_progress_timeout is not None:
                        stalled_for = time.monotonic() - last_progress_at
                        if stalled_for >= max(0.01, float(no_progress_timeout)):
                            raise WorkerInfrastructureError(
                                "transcription subprocess made no progress "
                                f"for {stalled_for:.1f}s (last phase: {last_phase})"
                            )
                time.sleep(0.1)
        except BaseException:
            terminate_process_tree(process)
            raise
        return subprocess.CompletedProcess(
            command,
            process.returncode or 0,
            _read_transcription_output(stdout_file),
            _read_transcription_output(stderr_file),
        )


def _read_transcription_output(handle: Any) -> str:
    handle.flush()
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - MAX_TRANSCRIPTION_PROCESS_OUTPUT_BYTES))
    return handle.read().decode("utf-8", errors="replace")


def _remove_partial_transcripts(job_dir: Path) -> None:
    for name in TRANSCRIPT_FILES:
        try:
            (job_dir / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _transcript_outputs_complete(job_dir: Path) -> bool:
    txt_path = job_dir / "transcript.txt"
    srt_path = job_dir / "transcript.srt"
    payload = read_json_file(job_dir / "transcript.json")
    return (
        txt_path.is_file()
        and srt_path.is_file()
        and isinstance(payload, dict)
        and isinstance(payload.get("segments"), list)
    )


def _has_text(job_dir: Path, *, srt: bool = True) -> bool:
    """Whether the transcript in this folder says anything, complete or not (that is ``_transcript_outputs_complete``). A command
    that writes no JSON leaves its text in the TXT only, and a damaged JSON file does not hide the TXT. The SRT is read last, when
    neither has any; ``srt=False`` leaves it out, for a new transcript: cues without lines or a text are no whole one."""
    lines = (read_json_file(job_dir / "transcript.json") or {}).get("segments")
    if isinstance(lines, list) and any(isinstance(line, dict) and str(line.get("text") or "").strip() for line in lines):
        return True
    try:
        if (job_dir / "transcript.txt").read_text(encoding="utf-8", errors="replace").strip():
            return True
    except OSError:
        pass
    return srt and _srt_has_text(job_dir / "transcript.srt")


def _srt_has_text(path: Path) -> bool:
    """Whether a cue of this SRT file says anything; the first one that does ends the reading. Numbers and times of cues are no
    text. A number below the times of a cue is, unless the next cue follows at once: then it is the number of that one."""
    in_cue = number = False
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as lines:
            for line in map(str.strip, lines):
                if _CUE_TIMES.match(line):
                    in_cue, number = True, False
                elif number or (in_cue and line and not line.isdecimal()):
                    return True
                else:
                    number = in_cue and bool(line)
                    in_cue = number
    except OSError:
        return False
    return number


def _is_digital_silence(audio_path: Path) -> bool:
    """Whether every sample of the whole file is zero. This is no volume threshold: any sound, however quiet, is a sound, and
    ends the reading at once."""
    try:
        with wave.open(str(audio_path), "rb") as handle:
            if handle.getsampwidth() == 1 or not handle.getnframes():
                return False  # the middle of 8-bit samples is not zero; the app writes 16 bits
            while data := handle.readframes(1 << 19):
                if data.count(0) != len(data):
                    return False
        return True
    except (OSError, EOFError, wave.Error, RuntimeError):
        return False


def _project_python(settings: Settings) -> Path:
    candidates = [
        settings.root / "venv" / "Scripts" / "python.exe",
        settings.root / ".venv" / "Scripts" / "python.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path(sys.executable)


def _ensure_faster_whisper_cuda_ready(settings: Settings) -> None:
    if settings.faster_whisper_device.strip().lower() != "cuda":
        return
    if shutil.which("nvidia-smi") is None:
        raise RuntimeError("FASTER_WHISPER_DEVICE=cuda requires NVIDIA driver/nvidia-smi, but nvidia-smi was not found")
    try:
        import ctranslate2
    except ImportError as exc:
        raise RuntimeError("FASTER_WHISPER_DEVICE=cuda requires ctranslate2 from faster-whisper") from exc
    get_count = getattr(ctranslate2, "get_cuda_device_count", None)
    if callable(get_count) and get_count() <= 0:
        raise RuntimeError("FASTER_WHISPER_DEVICE=cuda is configured, but CTranslate2 reports no CUDA devices")


def _ensure_funasr_cuda_ready(settings: Settings) -> None:
    if not settings.funasr_device.strip().lower().startswith("cuda"):
        return
    try:
        import torch
    except ImportError as exc:
        raise RuntimeError("FUNASR_DEVICE=cuda requires torch with CUDA support") from exc
    if not torch.cuda.is_available():
        raise RuntimeError("FUNASR_DEVICE=cuda is configured, but torch.cuda.is_available() is false")


def _transcribe_timeout(settings: Settings, audio_path: Path) -> int:
    duration = _wav_duration_seconds(audio_path)
    minimum = int(getattr(settings, "whisper_timeout_min_seconds", 300))
    multiplier = float(getattr(settings, "whisper_timeout_multiplier", 10.0))
    return max(minimum, int(duration * multiplier))


def _backend_attempt_timeout(settings: Settings, audio_path: Path) -> int:
    legacy_timeout = _transcribe_timeout(settings, audio_path)
    hard_limit = max(30, int(getattr(settings, "transcribe_attempt_timeout_seconds", 1800)))
    return min(legacy_timeout, hard_limit)


def _wav_duration_seconds(audio_path: Path) -> float:
    """How long the audio is. An empty or cut off file is an error, before any model is started; one that this module cannot
    read is left to the engine."""
    try:
        with wave.open(str(audio_path), "rb") as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
            # The header says how much sound there should be, also when the rest of the file is missing. The last frame is
            # there only if all of them are.
            handle.setpos(max(0, frames - 1))
            if len(handle.readframes(1)) == handle.getnchannels() * handle.getsampwidth():
                return frames / float(rate or 1)
            what = "cut off" if frames else "empty"
    except EOFError:  # it ends before its sound begins
        what = "cut off" if audio_path.stat().st_size else "empty"
    except (OSError, wave.Error, RuntimeError):  # RuntimeError: the sizes in its header contradict each other
        return 0.0
    raise RuntimeError(f"The extracted audio file is {what}. Re-run audio extraction, then retry transcription.")


def _language_code(language: str) -> str | None:
    value = language.strip().lower()
    if not value or value == "auto":
        return None
    if value in {"chinese", "zh", "zh-cn", "cn"}:
        return "zh"
    if value in {"english", "en", "en-us", "en-gb"}:
        return "en"  # the page sends "English"; the whisper command knows "en" and "English", but not "english"
    return value
