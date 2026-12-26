from __future__ import annotations

import re
from typing import Any


Advice = dict[str, Any]

# Stages that encode video, so an encoder (NVENC) failure can happen in any of them.
ENCODER_STAGES = frozenset({"render_review", "render_final", "render_platform_variants", "render_web_preview", "render_highlights"})


def advise_error(error: str | BaseException | None, stage: str | None = None) -> Advice:
    """Advice for a failed job; ``stage`` is the stage it failed in, when known."""
    text = str(error or "").strip()
    lowered = text.lower()
    for matcher, factory in _RULES:
        if matcher(lowered):
            advice = factory()
            _retarget_rerun(advice, stage)
            advice["raw_error"] = text
            return advice
    advice = _generic_advice()
    advice["raw_error"] = text
    return advice


def _retarget_rerun(advice: Advice, stage: str | None) -> None:
    """Point a render that is worth repeating, also the per-job CPU retry, at the render stage that failed; render_final
    stays the default."""
    for action in advice.get("actions", []):
        overrides = action.get("job_overrides")
        retry = isinstance(overrides, dict) and "render_video_encoder" in overrides
        if (action.pop("repeat_failed_stage", False) or retry) and stage in ENCODER_STAGES:
            action["stage"] = stage


# The page has the texts of each advice here in both languages (error_advice.<code>.* in web/js/i18n-*.js, an action by
# its type): change them together.
def _gpu_memory_advice() -> Advice:
    return {
        "code": "gpu_memory",
        "title": "显卡内存不足",
        "summary": "转写或渲染时显存不够，任务没有继续执行。",
        "next_steps": [
            "把 Whisper 模型切换到 medium 或更小模型。",
            "降低 faster-whisper batch size，或改用 CPU/int8。",
            "减少并行任务后重试当前阶段。",
        ],
        "actions": [
            {
                "type": "settings_patch_and_rerun",
                "label": "切换到 medium 模型并重试转写",
                "env": {
                    "WHISPER_MODEL": "medium",
                    "FASTER_WHISPER_BATCH_SIZE": "1",
                },
                "stage": "transcribe",
            },
            {
                "type": "open_settings",
                "label": "打开设置页",
                "target": "#/settings",
            },
        ],
    }


def _missing_ffmpeg_advice() -> Advice:
    return {
        "code": "missing_ffmpeg",
        "title": "缺少 FFmpeg 工具",
        "summary": "本地视频探测、音频提取或渲染需要 FFmpeg/FFprobe。",
        "next_steps": [
            "打开健康检查页。",
            "点击一键修复环境安装便携 FFmpeg。",
            "修复完成后重试失败任务。",
        ],
        "actions": [
            {
                "type": "open_health",
                "label": "去健康检查一键修复",
                "target": "#/health",
            },
        ],
    }


def _nvenc_unavailable_advice() -> Advice:
    return {
        "code": "nvenc_unavailable",
        "title": "NVIDIA 硬件编码不可用",
        "summary": "FFmpeg 找到了 NVENC 编码器，但当前驱动无法打开实际编码会话。",
        "next_steps": [
            "仅对本任务改用 libx264 CPU 编码，重跑失败的渲染阶段；全局编码设置不变。",
            "在健康检查页确认 NVENC 实际编码测试结果。",
            "需要恢复硬件编码时，再检查 NVIDIA 驱动与 FFmpeg 版本兼容性。",
        ],
        "actions": [
            {
                # Per-job override: the rerun of this job uses libx264; RENDER_VIDEO_ENCODER in .env is untouched.
                "type": "rerun_stage",
                "label": "仅本任务改用 CPU 编码并重跑成片",
                "stage": "render_final",
                "job_overrides": {"render_video_encoder": "libx264"},
            },
            {
                "type": "open_health",
                "label": "查看编码器健康检查",
                "target": "#/health",
            },
        ],
    }


def _empty_transcript_advice() -> Advice:
    return {
        "code": "empty_transcript",
        "title": "未检测到语音内容",
        "summary": "转写结果为空，可能是视频没有人声、音轨过小、音频提取失败或语言/模型选择不合适。",
        "next_steps": [
            "检查视频是否有可听见的人声。",
            "重跑提取音频阶段确认 audio.wav 正常。",
            "如果这是无语音素材，可以跳过转写继续生成画面剪辑。",
        ],
        "actions": [
            {
                "type": "rerun_stage",
                "label": "重跑提取音频",
                "stage": "extract_audio",
            },
            {
                "type": "skip_transcribe",
                "label": "跳过转写，先重跑静音检测",
                "stage": "detect_silence",
            },
        ],
    }


def _audio_damaged_advice() -> Advice:
    return {
        "code": "audio_damaged",
        "title": "提取的音频文件为空或不完整",
        "summary": "audio.wav 中没有可用的声音数据，因此没有开始转写。之前的转写文本和视频保持不变。",
        "next_steps": [
            "重跑提取音频。",
            "提取完成后，再重试转写。",
            "如果再次失败，请检查录像是否有声音，并确认磁盘有足够的可用空间。",
        ],
        "actions": [
            {
                "type": "rerun_stage",
                "label": "重跑提取音频",
                "stage": "extract_audio",
            },
        ],
    }


def _silent_retry_advice() -> Advice:
    return {
        "code": "silent_retry",
        "title": "录音完全没有声音",
        "summary": "提取的音频完全无声，因此没有开始转写。之前的转写文本和视频保持不变。",
        "next_steps": [
            "检查录像是否有声音，以及是否录到了正确的声音来源。",
            "如果录像有声音，先重跑提取音频，再重试转写。",
            "如果要去掉之前的文本，请在转写文本编辑器中清空各行并保存，然后重试。",
        ],
        "actions": [
            {
                "type": "rerun_stage",
                "label": "重跑提取音频",
                "stage": "extract_audio",
            },
        ],
    }


def _no_speech_retry_advice() -> Advice:
    return {
        "code": "no_speech_retry",
        "title": "这次没有识别到语音",
        "summary": "新的转写结果为空，因此没有使用。之前的转写文本和视频保持不变。",
        "next_steps": [
            "检查转写语言和模型是否合适，然后重试转写。",
            "检查录像中是否有可听见的人声。",
            "如果要去掉之前的文本，请在转写文本编辑器中清空各行并保存，然后重试。",
        ],
        "actions": [
            {
                "type": "open_settings",
                "label": "打开设置页",
                "target": "#/settings",
            },
        ],
    }


def _disk_space_advice() -> Advice:
    return {
        "code": "disk_space",
        "title": "磁盘空间不足",
        "summary": "生成中间文件、预览视频或成片时，磁盘剩余空间不够。",
        "next_steps": [
            "删除不需要的旧任务或成片产物。",
            "清理 processing/jobs、logs 和临时下载目录。",
            "确保目标磁盘至少有源视频数倍的可用空间。",
        ],
        "actions": [
            {
                "type": "open_cleanup",
                "label": "查看任务并清理旧项目",
                "target": "#/",
            },
        ],
    }


def _render_again(*, repeat_failed_stage: bool) -> Advice:
    return {"type": "rerun_stage", "label": "重新生成视频", "stage": "render_final", "repeat_failed_stage": repeat_failed_stage}


def _invalid_video_advice(*, repeat_failed_stage: bool = False) -> Advice:
    return {
        "code": "render_invalid",
        "title": "视频文件已损坏或不完整",
        "summary": "视频文件无法打开、没有画面，或比剪辑片段短，因此不能使用。之前完好的视频不会被它替换。",
        "next_steps": [
            "重新生成视频。",
            "确认磁盘有足够的可用空间。",
            "如果再次失败，请检查录像的结尾是否完好，或去掉剪辑单中最后的片段后重试。",
        ],
        "actions": [_render_again(repeat_failed_stage=repeat_failed_stage)],
    }


def _video_in_use_advice() -> Advice:
    return {
        "code": "video_in_use",
        "title": "视频正被其他程序使用",
        "summary": "新视频已经生成，但之前的视频正在其他程序中打开，无法替换。之前的视频保持不变。",
        "next_steps": [
            "关闭正在播放或编辑该视频的程序。",
            "重新生成视频。",
        ],
        "actions": [_render_again(repeat_failed_stage=True)],
    }


def _generic_advice() -> Advice:
    return {
        "code": "generic",
        "title": "任务失败",
        "summary": "系统遇到一个暂未识别的错误。原始错误已保留，方便进一步排查。",
        "next_steps": [
            "先重试失败阶段。",
            "打开健康检查页确认依赖状态。",
            "如果仍失败，查看 job.log 获取详细上下文。",
        ],
        "actions": [
            {
                "type": "open_health",
                "label": "打开健康检查",
                "target": "#/health",
            },
        ],
    }


def _contains_any(*tokens: str):
    return lambda text: any(token in text for token in tokens)


def _matches(pattern: str):
    regex = re.compile(pattern, re.IGNORECASE)
    return lambda text: bool(regex.search(text))


_RULES: list[tuple[Any, Any]] = [
    (_matches(r"(cuda out of memory|cublas|cudnn|vram|gpu memory|outofmemory|显存)"), _gpu_memory_advice),
    (_matches(r"(openencodesessionex|incompatible client key|no capable devices|nvenc.*(?:unavailable|failed))"), _nvenc_unavailable_advice),
    (_matches(r"(ffmpeg|ffprobe).*(not found|winerror 2|no such file|cannot find)|winerror 2.*(ffmpeg|ffprobe)"), _missing_ffmpeg_advice),
    # A retry that left the earlier transcript as it was (transcribe.EarlierTranscriptKept).
    (_contains_any("the extracted audio is completely silent"), _silent_retry_advice),
    (_contains_any("found no speech this time"), _no_speech_retry_advice),
    (_matches(r"(empty transcript|empty segments|no speech|未检测到语音|转写.*空|transcription returned empty)"), _empty_transcript_advice),
    (_contains_any("the extracted audio file is"), _audio_damaged_advice),
    (_contains_any("no space left", "not enough space", "disk full", "磁盘空间不足"), _disk_space_advice),
    (_contains_any("is open in another program"), _video_in_use_advice),
    (_contains_any("invalid or incomplete media file"), lambda: _invalid_video_advice(repeat_failed_stage=True)),
    (_contains_any("video file is damaged or incomplete"), _invalid_video_advice),
]
