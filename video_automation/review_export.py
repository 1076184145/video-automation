"""Local, output-clock review exports. Never treat mutable render-preview data as proof of subtitles."""
from __future__ import annotations

import bisect
import json
import math
import os
import re
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .current_video import source_spans
from .jobs import load_job, valid_job_name
from .path_security import checked_descendant, checked_local_directory, nofollow_stat
from .render_timeline_map import _record_of, timeline_map_path

_MAX_ARTIFACT = 32 * 1024 * 1024
_MAX_SCREENSHOT = 2 * 1024 * 1024
_MAX_EXPORTS = 32
_MAX_EXPORT_BYTES = 16 * 1024 * 1024
_MAX_CUES = 10_000
_MAX_RANGES = 10_000
_MAX_CUE_BYTES = 4 * 1024 * 1024
_VIDEO_NAMES = frozenset({"final.mp4", "review.mp4", "web_preview.mp4"})
_ASS_FORMAT = "layer,start,end,style,name,marginl,marginr,marginv,effect,text".split(",")
_ASS_TIME = re.compile(r"(\d+):([0-5]\d):([0-5]\d)\.(\d{1,3})\Z")
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_CATEGORY = {"subtitle": "字幕", "visual": "画面", "voiceover": "配音", "music": "配乐", "pacing": "节奏", "other": "其他"}
_STATUS = {"pending": "待改", "fixed": "已改", "keep": "保留"}


def _plain_stamp(info: os.stat_result, limit: int) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError("unsafe or oversized review artifact")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stamp(path: Path, limit: int = _MAX_ARTIFACT) -> tuple[int, ...]:
    return _plain_stamp(nofollow_stat(path), limit)


def _artifact_text(job_dir: Path, name: str, encoding: str = "utf-8-sig") -> str | None:
    """Only fixed, caller-selected job artifacts; no external source paths."""
    try:
        path = checked_descendant(job_dir, (name,))
        before = _stamp(path)
        with path.open("rb") as file:
            opened = _plain_stamp(os.fstat(file.fileno()), _MAX_ARTIFACT)
            # Windows lstat/fstat ctime semantics differ; compare matching views
            # in full and use dev/ino/size/mtime across views.
            if opened[:4] != before[:4]:
                return None
            raw = file.read(_MAX_ARTIFACT + 1)
            if _plain_stamp(os.fstat(file.fileno()), _MAX_ARTIFACT) != opened:
                return None
        if len(raw) > _MAX_ARTIFACT or _stamp(path) != before:
            return None
        return raw.decode(encoding)
    except (OSError, ValueError, UnicodeError):
        return None


def _artifact_json(job_dir: Path, name: str) -> dict | None:
    raw = _artifact_text(job_dir, name)
    try:
        data = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _time_ms(raw: str) -> int:
    match = _ASS_TIME.fullmatch(raw.strip())
    if not match:
        raise ValueError("invalid ASS time")
    hour, minute, second, decimal = match.groups()
    return ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000 + int(decimal.ljust(3, "0"))


def _ass_plain(raw: str) -> str:
    # Ignore drawing commands and formatting overrides (colors, fonts, karaoke,
    # position, etc.). Keep visible text, commas, and explicit ASS line breaks.
    drawing = False
    chunks: list[str] = []
    cursor = 0
    for match in re.finditer(r"(?<!\\)\{[^{}]*\}", raw):
        if not drawing:
            chunks.append(raw[cursor:match.start()])
        modes = re.findall(r"\\p(\d+)(?![A-Za-z])", match.group())
        if modes:
            drawing = int(modes[-1]) > 0
        cursor = match.end()
    if not drawing:
        chunks.append(raw[cursor:])
    return re.sub(r"\\([Nnh{}\\])", lambda m: "\n" if m[1] in "Nn" else " " if m[1] == "h" else m[1], "".join(chunks)).strip()


def parse_ass_dialogue(content: str) -> list[dict[str, Any]]:
    """Decode Dialogue events with the declared Format order, retaining text commas.

    A malformed event makes the candidate unreliable, rather than incorrectly
    claiming that a time interval contains no subtitles.
    """
    fmt = list(_ASS_FORMAT)
    section = ""
    events = False
    cues: list[dict[str, Any]] = []
    for raw in content.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            events = events or section == "events"
            continue
        if section not in {"", "events"}:
            continue
        kind, sep, data = line.partition(":")
        if not sep:
            continue
        if kind.lower() == "format":
            fmt = [item.strip().lower() for item in data.split(",")]
            if len(set(fmt)) != len(fmt) or not {"start", "end", "text"}.issubset(fmt):
                raise ValueError("invalid ASS event format")
        if kind.lower() != "dialogue":
            continue
        events = True
        text_index = fmt.index("text")
        first = data.split(",", text_index)
        if len(first) != text_index + 1:
            raise ValueError("invalid ASS dialogue")
        suffix_count = len(fmt) - text_index - 1
        fields = first[:-1] + (first[-1].rsplit(",", suffix_count) if suffix_count else first[-1:])
        if len(fields) != len(fmt):
            raise ValueError("invalid ASS dialogue")
        row = dict(zip(fmt, fields, strict=True))
        start, end = _time_ms(row["start"]), _time_ms(row["end"])
        if end <= start:
            raise ValueError("invalid ASS dialogue timing")
        text = _ass_plain(row["text"])
        if text:
            cues.append({"start_ms": start, "end_ms": end, "text": text})
    if not events:
        raise ValueError("missing ASS events")
    return sorted(cues, key=lambda cue: (cue["start_ms"], cue["end_ms"]))


def _seconds_ms(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("invalid subtitle time")
    try:
        number = float(value) * 1000
    except (ValueError, OverflowError) as exc:
        raise ValueError("invalid subtitle time") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid subtitle time")
    return round(number)


def _transcript_cues(payload: dict | None) -> list[dict[str, Any]] | None:
    segments = payload.get("segments") if payload is not None else None
    if not isinstance(segments, list):
        return None
    cues = []
    try:
        for item in segments:
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                return None
            start, end = _seconds_ms(item.get("start")), _seconds_ms(item.get("end"))
            # A zero-length cue is legal in the transcript editor and carries
            # no display interval. Do not discard its valid neighbors. A reversed
            # range remains corrupt, even if rounding would make both ends equal.
            if float(item["end"]) < float(item["start"]):
                return None
            item["text"].encode("utf-8")  # reject invalid escaped Unicode before export
            if end == start or not item["text"].strip():
                continue
            cues.append({"start_ms": start, "end_ms": end, "text": item["text"]})
    except (ValueError, UnicodeError):
        return None
    return sorted(cues, key=lambda cue: (cue["start_ms"], cue["end_ms"]))


@dataclass(frozen=True)
class _Span:
    source_start: int
    source_end: int
    output_start: int
    output_end: int


def _verified_spans(media: Path) -> list[_Span] | None:
    """The exact rendered file's identity record, not the latest editable cuts."""
    try:
        # Reuse the existing render_timeline_map identity/previous-record
        # selection, but read the bounded sidecar via our no-follow reader.
        info = nofollow_stat(media)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0:
            return None
        identity = {"name": media.name, "size_bytes": info.st_size, "modified_at_ns": str(info.st_mtime_ns)}
        payload = _record_of(identity, _artifact_json(media.parent, timeline_map_path(media).name))
        if payload is None:
            return None
        spans = [_Span(*(_seconds_ms(item[key]) for key in ("source_start", "source_end", "output_start", "output_end"))) for item in payload["spans"]]
        cursor = 0
        for span in spans:
            if span.output_start != cursor or span.source_end <= span.source_start or span.output_end <= span.output_start or span.output_end - span.output_start != span.source_end - span.source_start:
                return None
            cursor = span.output_end
        return spans or None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _limit_error(message: str):
    from .review_markers import ReviewError
    return ReviewError("review_export_limit", message, 409)


class _Budget:
    def __init__(self):
        self.cues = self.ranges = self.text_bytes = 0

    def add_cue(self, cue: dict) -> None:
        self.cues += 1
        self.text_bytes += len(cue["text"].encode("utf-8"))
        if self.cues > _MAX_CUES or self.text_bytes > _MAX_CUE_BYTES:
            raise _limit_error("Review subtitle matches exceed the local export limit. Narrow the marked intervals; nothing was exported or truncated.")

    def add_range(self) -> None:
        self.ranges += 1
        if self.ranges > _MAX_RANGES:
            raise _limit_error("Review source intervals exceed the local export limit. Narrow the marked intervals; nothing was exported.")


def _source_ranges(spans: list[_Span] | None, start: int, end: int | None, budget: _Budget, starts: list[int]) -> tuple[list[dict[str, int]], str]:
    if not spans:
        return [], "unavailable"
    point = end is None or start == end
    high = start if point else end
    assert high is not None
    last = spans[-1].output_end
    if start < 0 or high < start or start > last or (not point and start == last):
        return [], "unavailable"
    # Actual encoded output can include a final padding frame beyond the
    # recorded clip map. Never extrapolate source time, but preserve every
    # provable part of an interval and explicitly mark the uncovered tail.
    partial = not point and high > last
    high = min(high, last)
    ranges = []
    first = max(0, bisect.bisect_right(starts, start) - 1)
    for index in range(first, len(spans)):
        span = spans[index]
        if span.output_start > high or (not point and span.output_start >= high):
            break
        if point:
            if not (span.output_start <= start < span.output_end or index == len(spans)-1 and start == span.output_end):
                continue
            low = upper = start
        else:
            low, upper = max(start, span.output_start), min(high, span.output_end)
            if low >= upper:
                continue
        budget.add_range()
        ranges.append({"span_index": index, "output_start_ms": low, "output_end_ms": upper,
                       "source_start_ms": span.source_start + low - span.output_start,
                       "source_end_ms": span.source_start + upper - span.output_start})
    return ranges, ("partial" if partial else "mapped") if ranges else "unavailable"


class _CueIndex:
    def __init__(self, cues: list[dict[str, Any]]):
        self.cues = sorted(cues, key=lambda cue: (cue["start_ms"], cue["end_ms"]))
        self.starts = [cue["start_ms"] for cue in self.cues]
        self.max_ends: list[int] = []
        for cue in self.cues:
            self.max_ends.append(max(self.max_ends[-1] if self.max_ends else 0, cue["end_ms"]))

    def overlaps(self, start: int, end: int | None):
        point = end is None or end == start
        first = bisect.bisect_right(self.max_ends, start)
        last = bisect.bisect_right(self.starts, start) if point else bisect.bisect_left(self.starts, end)
        for i in range(first, last):
            if self.cues[i]["end_ms"] > start:
                yield self.cues[i]


def _mapped_cues(index: _CueIndex, spans: list[_Span], ranges: list[dict[str, int]], budget: _Budget) -> list[dict]:
    result = []
    for item in ranges:  # output order, not sorted by source time (repeated clips)
        span = spans[item["span_index"]]
        for cue in index.overlaps(item["source_start_ms"], item["source_end_ms"]):
            start, end = max(span.source_start, cue["start_ms"]), min(span.source_end, cue["end_ms"])
            if end <= start:
                continue
            budget.add_cue(cue)
            result.append({"start_ms": span.output_start + start - span.source_start,
                           "end_ms": span.output_start + end - span.source_start, "text": cue["text"],
                           "source_start_ms": start, "source_end_ms": end, "span_index": item["span_index"]})
    return result


def _ass_cues(job_dir: Path, name: str) -> list[dict] | None:
    raw = _artifact_text(job_dir, name)
    try:
        return parse_ass_dialogue(raw) if raw is not None else None
    except ValueError:
        return None


def _subtitle_tracks(job_dir: Path, video_name: str, spans: list[_Span] | None) -> tuple[str | None, _CueIndex | None, str | None, _CueIndex | None]:
    # Current Standard timeline sidecars prove clip/media identity but not caption
    # file identity. The global final_render_preview.json is mutable across variants;
    # deliberately never use it to claim a track was burned into this exact video.
    mapped = _transcript_cues(_artifact_json(job_dir, "transcript.json")) if spans else None
    source = "transcript.json" if mapped is not None else None
    if mapped is None and spans:
        mapped = _ass_cues(job_dir, "subtitles.ass")
        source = "subtitles.ass" if mapped is not None else None
    associated = _ass_cues(job_dir, "subtitles_clipped.ass") if video_name == "final.mp4" else None
    return source, _CueIndex(mapped) if mapped is not None else None, "subtitles_clipped.ass" if associated is not None else None, _CueIndex(associated) if associated is not None else None


def _subtitle_match(marker: dict, spans: list[_Span] | None, ranges: list[dict], tracks: tuple, budget: _Budget) -> dict:
    source, mapped, assoc_source, associated = tracks
    if mapped is not None and spans and ranges:
        cues = _mapped_cues(mapped, spans, ranges, budget)
        partial = marker.get("source_match") == "partial"
        note = "根据当前原片字幕/转写和已验证视频时间映射获取，未证明成片烧录字幕一致。" if cues else "可靠映射区间内当前字幕/转写没有匹配；未证明成片没有烧录文字。"
        if source == "transcript.json":
            note += "若当前剪辑设置字幕覆写，此处仍是原片转写文字。"
        if partial:
            note += "只覆盖已映射的部分，未映射尾部字幕未知。"
        return {"subtitle_source": source, "subtitle_match": "mapped" if cues else "unavailable" if partial else "none", "subtitles": cues,
                "subtitle_note": note}
    if associated is not None:
        cues = []
        for cue in associated.overlaps(marker["start_ms"], marker["end_ms"]):
            budget.add_cue(cue)
            cues.append(cue)
        return {"subtitle_source": assoc_source, "subtitle_match": "unconfirmed", "subtitles": cues,
                "subtitle_note": "关联的剪辑后 ASS 字幕未绑定到该成片版本；匹配或无匹配都不能证明实际成片字幕。"}
    return {"subtitle_source": None, "subtitle_match": "unavailable", "subtitles": [], "subtitle_note": "缺少可靠时间映射或可用字幕数据；不能判断成片字幕。"}


def _screenshot(job_dir: Path, video_name: str, marker: dict) -> dict:
    screenshot = marker.get("screenshot")
    if not isinstance(screenshot, dict) or screenshot.get("status") != "ready":
        failure = {"status": "failed" if isinstance(screenshot, dict) and screenshot.get("status") == "failed" else "unavailable", "path": None, "absolute_path": None, "capture_ms": screenshot.get("capture_ms") if isinstance(screenshot, dict) and type(screenshot.get("capture_ms")) is int else None}
        if isinstance(screenshot, dict) and screenshot.get("error") in {"capture_failed", "frame_limit"}:
            failure["error"] = screenshot["error"]
        return failure
    rel = screenshot.get("path")
    stem = Path(video_name).stem
    capture = screenshot.get("capture_ms")
    pattern = re.escape(f"{stem}.review.frames/{marker['id']}-") + _UUID + r"\.jpg\Z"
    if not isinstance(rel, str) or not re.fullmatch(pattern, rel) or type(capture) is not int or capture < 0:
        return {"status": "unavailable", "path": None, "absolute_path": None, "capture_ms": None}
    try:
        path = checked_descendant(job_dir, tuple(rel.split("/")))
        before = _stamp(path, _MAX_SCREENSHOT)
        if before[2] < 4:
            raise ValueError("invalid JPEG")
        with path.open("rb") as file:
            opened = _plain_stamp(os.fstat(file.fileno()), _MAX_SCREENSHOT)
            if opened[:4] != before[:4] or file.read(2) != b"\xff\xd8":
                raise ValueError("invalid JPEG")
            file.seek(-2, os.SEEK_END)
            if file.read(2) != b"\xff\xd9" or _plain_stamp(os.fstat(file.fileno()), _MAX_SCREENSHOT) != opened:
                raise ValueError("invalid JPEG")
        if _stamp(path, _MAX_SCREENSHOT) != before:
            raise ValueError("screenshot changed")
    except (OSError, ValueError):
        return {"status": "missing", "path": None, "absolute_path": None, "capture_ms": capture}
    return {"status": "ready", "path": rel, "absolute_path": str(path), "capture_ms": capture}


def _clock(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02}.{millis:03}"


def _quoted(text: str) -> str:
    length = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0) + 1
    delim = "`" * max(3, length)
    return f"{delim}text\n{text}\n{delim}"


def _markdown(payload: dict) -> str:
    lines = ["# 视频修改清单 / Video review checklist", "", "所有时间均为成片播放时间（output）。逐条处理待改意见；已改和保留仅供参考。", "文字与字幕均为本地审片数据；本清单不执行自动修改、调用模型或上传文件。", "", f"视频版本：{payload['video_version']}", f"修订：{payload['revision']}", "成片路径：", _quoted(payload["video_path"]), ""]
    if payload["video_matches_current_cut_plan"] is False:
        lines.extend(["注意：本视频记录的剪辑与当前剪辑计划不同；以下定位针对该成片版本。", ""])
    for ordinal, marker in enumerate(payload["markers"], 1):
        start, end = marker["start_ms"], marker["end_ms"]
        lines.extend([f"## 修改意见 {ordinal}", "", f"- 标记 ID：{marker['id']}", f"- 成片时间：{_clock(start)}" + (f" 至 {_clock(end)}" if end is not None else ""), f"- 分类：{_CATEGORY[marker['category']]} ({marker['category']})", f"- 状态：{_STATUS[marker['status']]} ({marker['status']})", f"- 截图状态：{marker['screenshot']['status']}"])
        if marker["screenshot"].get("error") == "frame_limit":
            lines.append("- 截图未生成：该视频截图数量已达上限。")
        if marker["screenshot"]["absolute_path"]:
            lines.extend(["- 截图路径：", _quoted(marker["screenshot"]["absolute_path"])])
        lines.extend([f"- 原片时间映射：{marker['source_match']}。{marker['source_note']}"])
        for item in marker["source_ranges"]:
            lines.append(f"  - 成片 {_clock(item['output_start_ms'])}–{_clock(item['output_end_ms'])} → 原片 {_clock(item['source_start_ms'])}–{_clock(item['source_end_ms'])}（片段 {item['span_index'] + 1}）")
        lines.extend(["", "### 对应字幕原文", f"来源：{marker['subtitle_source'] or '不可用'}；匹配状态：{marker['subtitle_match']}。{marker['subtitle_note']}"])
        for cue in marker["subtitles"]:
            lines.extend([f"{_clock(cue['start_ms'])}–{_clock(cue['end_ms'])}", _quoted(cue["text"])])
        lines.extend(["", "### 修改要求", _quoted(marker["comment"]), ""])
    return "\n".join(lines) + "\n"


def _safe_dir(parent: Path, name: str) -> Path:
    path = checked_descendant(parent, (name,), allow_missing=True)
    try:
        path.mkdir()
    except FileExistsError:
        pass
    info = nofollow_stat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("invalid local review export directory")
    return path


def export_review_markers(settings: Any, job_dir: Path, video_name: str, snapshot: dict, *, expected_revision: int, video_version: str) -> dict:
    """Export a single validated snapshot under the caller's review lock.

    A unique per-export directory atomically publishes both files together. A
    later export cannot replace earlier links. No file path comes from HTTP.
    """
    from .review_markers import require_review_video_version, require_snapshot_current

    if video_name not in _VIDEO_NAMES:
        raise ValueError("unsupported review video")
    if not valid_job_name(job_dir.name):
        raise ValueError("invalid job")
    job_dir = checked_local_directory(job_dir)
    if load_job(job_dir / "job.json") is None:
        raise FileNotFoundError("job not found")
    require_snapshot_current(snapshot, expected_revision, video_version)
    # The authenticated route obtained this snapshot under its review lock
    # and already measured the video once. Reuse its measured duration; only
    # the bounded fingerprint needs checking again before reading/publication.
    identity = snapshot["video"]
    media = require_review_video_version(job_dir, video_name, identity, video_version)
    spans = _verified_spans(media)
    cuts = _artifact_json(job_dir, "cuts.json") if spans else None
    plan_match = None
    if cuts is not None and isinstance(cuts.get("clips"), list):
        plan_match = source_spans(cuts) == [(span.source_start / 1000, span.source_end / 1000) for span in spans or []]
    tracks = _subtitle_tracks(job_dir, video_name, spans)
    records = []
    budget = _Budget()
    starts = [span.output_start for span in spans or []]
    for item in snapshot["markers"]:
        marker = {key: item[key] for key in ("id", "start_ms", "end_ms", "category", "status", "comment")}
        if not re.fullmatch(_UUID, marker["id"]) or marker["category"] not in _CATEGORY or marker["status"] not in _STATUS:
            raise ValueError("invalid review marker")
        ranges, match = _source_ranges(spans, marker["start_ms"], marker["end_ms"], budget, starts)
        screenshot = _screenshot(job_dir, video_name, item)
        tail = marker["end_ms"] - ranges[-1]["output_end_ms"] if match == "partial" else 0 if match == "mapped" else None
        note = "已验证该视频版本的渲染时间映射。" if ranges else "缺少该视频版本有效的渲染时间映射，或标记超出映射区间；未读取原片。"
        if tail:
            note += f"仅映射与剪辑记录重叠的部分；末尾 {tail} 毫秒未映射，不能推断原片时间。"
        marker.update({"source_ranges": ranges, "source_match": match, "source_unmapped_tail_ms": tail,
                       "source_note": note, "screenshot": screenshot, "screenshot_path": screenshot["absolute_path"]})
        marker.update(_subtitle_match(marker, spans, ranges, tracks, budget))
        records.append(marker)
    payload = {"schema_version": 1, "revision": expected_revision, "video": identity, "video_version": video_version,
               "video_path": str(media), "time_basis": "output", "video_matches_current_cut_plan": plan_match, "markers": records}
    # Build the complete pair (including all notes and matched captions) before
    # creating an export. Limits never silently truncate text or delete history.
    contents = (("review.md", _markdown(payload)), ("review.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n"))
    if sum(len(text.encode("utf-8")) for _, text in contents) > _MAX_EXPORT_BYTES:
        raise _limit_error("The complete review export exceeds 16 MiB. Narrow the marked intervals; no partial file was generated.")
    parent = _safe_dir(_safe_dir(job_dir, "review_exports"), Path(video_name).stem)
    count = 0
    for entry in parent.iterdir():
        if re.fullmatch(r"r[0-9]+-[0-9a-f]{32}", entry.name) or entry.name.startswith(".review-export-"):
            count += 1
            if count >= _MAX_EXPORTS:
                raise _limit_error("There are already 32 exports for this video. Move past exports to another local folder before creating a new one; nothing was deleted.")
    pending = Path(tempfile.mkdtemp(prefix=".review-export-", dir=parent))
    final = parent / f"r{expected_revision}-{uuid.uuid4().hex}"
    try:
        for filename, content in contents:
            with (pending / filename).open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        # Windows indexing/antivirus may briefly hold a directory. Retry only
        # PermissionError, and check the video and no-overwrite boundary before
        # each attempt. No extra ffprobe and no partial pair is published.
        for attempt in range(5):
            require_review_video_version(job_dir, video_name, identity, video_version)
            nofollow_stat(pending)
            try:
                nofollow_stat(final)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError("review export destination already exists")
            try:
                pending.rename(final)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        # Remove only our own uncommitted pair, never an existing export.
        try:
            remaining = nofollow_stat(pending)
        except (FileNotFoundError, ValueError):
            remaining = None
        if remaining is not None and stat.S_ISDIR(remaining.st_mode):
            for filename in ("review.md", "review.json"):
                (pending / filename).unlink(missing_ok=True)
            pending.rmdir()
    markdown_path, json_path = final / "review.md", final / "review.json"
    return {"markdown_path": markdown_path.relative_to(job_dir).as_posix(), "json_path": json_path.relative_to(job_dir).as_posix(),
            "markdown_absolute_path": str(markdown_path), "json_absolute_path": str(json_path),
            "revision": expected_revision, "video_version": video_version}
