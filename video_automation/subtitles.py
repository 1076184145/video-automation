"""Captions as ASS files, laid out for the picture they are shown on.

Font size, margins and line breaks of an ASS file are measured on its canvas (PlayRes), which is stretched over the picture.
A render therefore passes the size of the picture it makes (``play_res``), and a file made for a picture of another shape is
not used for it. Without a render in progress the layout of the job's last final video counts; before there is one, the
vertical crop plan if the job has one, else the recording.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from heapq import merge
from itertools import accumulate, groupby
from pathlib import Path
from typing import Any

from .caption_text import as_written as _as_written
from .caption_text import may_be_spaced
from .clipped_captions import pauses_of, remap_captions
from .config import Settings
from .io_utils import read_json_file, write_text_atomic
from .profanity import apply_replacements, blocked_spans, censor_parts, censor_text, ordinary_spans
from .render_timeline_map import final_video_is_vertical
from .timeline_mapping import CUE_NOTES, remap_segments, timeline_spans
from .timeline_mapping import kept_clips as _kept_clips

MAX_GAP_SECONDS = 0.55  # a longer pause between two words ends the caption


def generate_ass_subtitles(
    settings: Settings, job_dir: Path, *, force: bool = False, play_res: tuple[int, int] | None = None
) -> Path:
    output_path = job_dir / "subtitles.ass"
    if not force and _fits(output_path, play_res):
        return output_path

    transcript = read_json_file(job_dir / "transcript.json") or {}
    segments = prepare_subtitle_segments(settings, _segments_from_transcript(transcript, spaced=True, whole=settings.profanity_words), job_dir)
    write_text_atomic(output_path, _ass_document(settings, segments, play_res or play_resolution(job_dir)))
    return output_path


def generate_clipped_ass_subtitles(
    settings: Settings,
    job_dir: Path,
    *,
    force: bool = False,
    output_filename: str = "subtitles_clipped.ass",
    play_res: tuple[int, int] | None = None,
) -> Path:
    output_path = job_dir / output_filename
    if not force and _fits(output_path, play_res):
        return output_path

    transcript = read_json_file(job_dir / "transcript.json") or {}
    segments = prepare_clipped_subtitle_segments(settings, _segments_from_transcript(transcript, spaced=True, whole=settings.profanity_words), job_dir)
    write_text_atomic(output_path, _ass_document(settings, segments, play_res or play_resolution(job_dir)))
    return output_path


def _fits(ass: Path, play_res: tuple[int, int] | None) -> bool:
    """Whether a captions file is there and laid out for a picture of this shape. One that does not say for which picture it
    was made, or that nobody asks a picture for, is taken as it is."""
    try:
        text = ass.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    canvas = {axis: int(value) for axis, value in re.findall(r"(?m)^PlayRes([XY]):\s*(\d+)", text)}
    if play_res is None or not canvas.get("X") or not canvas.get("Y"):
        return bool(text)
    return abs(canvas["X"] * play_res[1] - canvas["Y"] * play_res[0]) <= 0.01 * canvas["Y"] * play_res[0]


def segments_from_transcript(
    transcript: dict[str, Any], *, as_written: bool = False, whole: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Return normalized subtitle segments from a transcript payload.

    ``as_written`` takes their text from the text of the transcript, with its spacing and corrections, and not from the
    separate words. Without it the text has no space after a punctuation mark. Saved translations are recognised by
    exactly that text, so only the captions of the video put the spaces back (``spaced``, below).

    No caption ends within one of the words of ``whole``, so the word filter finds them in one piece. Nor, unless there is
    a pause, within an everyday word it leaves readable: of 操作, 操 alone would be hidden.
    """
    return _segments_from_transcript(transcript, as_written=as_written, whole=whole)


def kept_clips(cuts: dict[str, Any]) -> list[dict[str, Any]]:
    """Return kept clip ranges in edited timeline order."""
    return _kept_clips(cuts)


def prepare_subtitle_segments(
    settings: Settings, segments: list[dict[str, Any]], job_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Return the captions to show on the whole recording, see ``clipped_captions`` for short words. The job tells where
    the pauses and the end of the video are."""
    cuts = (read_json_file(job_dir / "cuts.json") if job_dir else None) or {}
    manifest = (read_json_file(job_dir / "manifest.json") if job_dir else None) or {}
    durations = [payload.get("duration_seconds") for payload in (manifest, cuts)]
    video_end = next((value for value in durations if isinstance(value, (int, float)) and 0 < value < float("inf")), None)
    last = max([video_end or 0.0, *(float(segment["end"]) for segment in segments)])
    return _shown_captions(settings, segments, [{"start": 0.0, "end": last}], cuts, video_end)


def prepare_clipped_subtitle_segments(
    settings: Settings, segments: list[dict[str, Any]], job_dir: Path
) -> list[dict[str, Any]]:
    """Return the captions to show on the edited timeline, see ``clipped_captions`` for short words at a cut."""
    cuts = read_json_file(job_dir / "cuts.json") or {}
    clips = _kept_clips(cuts)
    return _shown_captions(settings, segments, clips, cuts) if clips else prepare_subtitle_segments(settings, segments, job_dir)


def _shown_captions(
    settings: Settings,
    segments: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    cuts: dict[str, Any],
    video_end: float | None = None,
) -> list[dict[str, Any]]:
    shown = _prepare_subtitle_segments(settings, remap_captions(
        segments,
        clips,
        pauses_of(cuts),
        min_duration=settings.subtitle_min_duration_seconds,
        video_end=video_end,
        is_shown=lambda cue: bool(_prepare_subtitle_segments(settings, [cue])),
    ))
    return censor_across_captions(settings, shown, clips)


def censor_across_captions(
    settings: Settings, captions: list[dict[str, Any]], clips: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Hide the listed words that begin in one caption and go on in the next, as 牛 | 逼 at the border of two segments.

    ``captions`` are those that are shown, each censored already. Their times stay, and nothing that is hidden is shown
    again: 操 | 作 can be 操作, but also the end of one sentence and the beginning of the next. Captions are read together
    only if they follow each other as they were spoken: without a pause that ends a caption, with nothing cut out in
    between, and by one speaker as far as that is known.
    """
    spans = timeline_spans(clips)
    return _censor_across(settings, captions, [
        after.output_start for before, after in zip(spans, spans[1:], strict=False) if before.source_end != after.source_start
    ])


def _censor_across(settings: Settings, captions: list[dict[str, Any]], cuts: list[float]) -> list[dict[str, Any]]:
    """``cuts``: the times, on the clock of the captions, at which something was cut out."""
    groups: list[list[dict[str, Any]]] = []
    for caption in captions:
        before = groups[-1][-1] if groups else caption
        start, end = sorted((float(before["end"]), float(caption["start"])))
        speakers = before.get("speaker"), caption.get("speaker")
        follows = (
            end - start < MAX_GAP_SECONDS
            and (None in speakers or speakers[0] == speakers[1])
            and bisect_left(cuts, start - 1e-6) == bisect_right(cuts, end + 1e-6)
        )
        if groups and follows:
            groups[-1].append(caption)
        else:
            groups.append([caption])

    result = []
    for group in groups:
        texts = [str(caption["text"]).strip() for caption in group]
        parts = [
            " " + text if index and may_be_spaced(texts[index - 1][-1], text[0]) else text for index, text in enumerate(texts)
        ]
        censored = censor_parts(parts, settings.profanity_words, replacement=settings.subtitle_censor_replacement, across=True)
        for caption, part, text in zip(group, parts, censored, strict=True):
            if text == part:
                result.append(caption)
            elif text and text.strip():
                result.append({**caption, "text": text.strip()})
    return result


def remap_segments_to_clips(segments: list[dict[str, Any]], clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Move original subtitle segments onto the edited clip timeline."""
    return _remap_segments_to_clips(segments, clips)


def ass_document(settings: Settings, segments: list[dict[str, Any]], play_res: tuple[int, int]) -> str:
    """Render prepared subtitle segments as an ASS document."""
    return _ass_document(settings, segments, play_res)


def write_highlight_ass(
    settings: Settings, sentences: list[dict[str, Any]], spans: list[dict[str, float]], output_path: Path,
    transcript: dict[str, Any] | None = None,
) -> str:
    """Word-timed ASS karaoke, using the exact media EDL. No invented word times. The transcript the sentences are from
    tells where its text has spaces, and who speaks."""
    from .highlight_edits import map_interval

    spaced = {
        (word.get("start"), word.get("end"))
        for segment in (transcript or {}).get("segments") or [] if isinstance(segment, dict)
        for word, space in _words_with_spaces(segment) if space
    }
    speakers = {
        (part.get("start"), part.get("end")): segment["speaker"]
        for segment in (transcript or {}).get("segments") or []
        if isinstance(segment, dict) and segment.get("speaker") not in (None, "")
        for part in [segment, *(word for word, _ in _words_with_spaces(segment))]
    }
    plain, groups = [], []
    for sentence in sentences:
        words = sentence.get("words") or []
        if not words:
            speaker = speakers.get((sentence["start"], sentence["end"]))
            for start, end in map_interval(sentence["start"], sentence["end"], spans):
                plain.append({"start": start, "end": end, "text": sentence["text"], "speaker": speaker})
            continue
        group: list[dict[str, Any]] = []
        width = 0.
        # Never expand/filter individual word durations; that would change alignment.
        texts, last = [], ""
        for word in words:
            text = apply_replacements(str(word["text"]).strip(), settings.subtitle_replacements)
            space = last and text and _space_between(last[-1], text[0], (word["start"], word["end"]) in spaced)
            texts.append(" " + text if space else text)
            last = text or last
        replacement = settings.subtitle_censor_replacement
        beginning: dict[str, Any] | None = None  # what is shown of a hidden word that goes on in the next ones
        for word, text in zip(words, censor_parts(texts, settings.profanity_words, replacement=replacement), strict=True):
            goes_on = text is None
            text = replacement if goes_on else text.strip()
            beginning = beginning if goes_on else None
            for start, end in map_interval(word["start"], word["end"], spans):
                if not text:
                    continue
                apart = group and (end - group[0]["start"] > 5 or start - group[-1]["end"] > .5)
                if goes_on and group and group[-1] is beginning and not apart:
                    beginning["end"] = max(beginning["end"], end)
                    continue
                if group and (apart or width + _visual_width(text) > 28):
                    groups.append(group)
                    group, width = [], 0.
                time = word["start"], word["end"]
                beginning = {"start": start, "end": end, "text": text, "spaced": time in spaced, "speaker": speakers.get(time)}
                group.append(beginning)
                width += _visual_width(text)
        if group:
            groups.append(group)
    # A listed word can also go over from one sentence into the next. What is left of a caption keeps its times.
    timed = ({**word, "group": number} for number, group in enumerate(groups) for word in group)
    shown = _censor_across(
        settings, list(merge(_prepare_subtitle_segments(settings, plain), timed, key=lambda item: item["start"])),
        [after["output_start"] for before, after in zip(spans, spans[1:], strict=False) if before["end"] != after["start"]],
    )
    lines = [_ass_document(settings, [item for item in shown if "group" not in item], (1080, 1920)).rstrip()]
    for number, group in groupby((item for item in shown if "group" in item), key=lambda item: item["group"]):
        begin, finish = round(groups[number][0]["start"] * 100), round(groups[number][-1]["end"] * 100)
        if finish <= begin:
            continue
        cursor = begin
        text = r"{\1c&H00FFFF&\2c&HFFFFFF&}"
        previous = ""
        for word in group:
            a, b = max(cursor, round(word["start"] * 100)), round(word["end"] * 100)
            if a > cursor:
                text += r"{\k" + str(a - cursor) + "}"  # Empty syllable retains genuine word gaps.
            token = _escape_ass_text(word["text"])
            if previous and _space_between(previous[-1], word["text"][0], word["spaced"]):
                token = " " + token
            text += r"{\kf" + str(max(0, b - a)) + "}" + token
            cursor = max(a, b)
            previous = word["text"]
        lines.append(f"Dialogue: 0,{_ass_time(begin / 100)},{_ass_time(finish / 100)},Default,,0,0,0,,{text}")
    write_text_atomic(output_path, "\n".join(lines) + "\n")
    return "mixed" if plain and groups else "word_karaoke" if groups else "sentence_fallback"


def play_resolution(job_dir: Path) -> tuple[int, int]:
    """The picture to lay captions out for when no render says it, see the top of this file."""
    crop_plan = read_json_file(job_dir / "crop_plan.json") or {}
    target = crop_plan.get("target") if isinstance(crop_plan.get("target"), dict) else {}
    width, height = _positive_int(target.get("width")), _positive_int(target.get("height"))
    if width and height and final_video_is_vertical(job_dir) is not False:
        return width, height
    return source_resolution(job_dir)


def source_resolution(job_dir: Path) -> tuple[int, int]:
    """The size of the recording as it is shown. A phone held upright stores the picture on its side and notes the rotation,
    which FFmpeg applies before any filter."""
    manifest = read_json_file(job_dir / "manifest.json") or {}
    for stream in manifest.get("streams", []):
        if not isinstance(stream, dict) or stream.get("codec_type") != "video":
            continue
        width = _positive_int(stream.get("width"))
        height = _positive_int(stream.get("height"))
        if width and height:
            return (height, width) if on_its_side(stream) else (width, height)
    return 1920, 1080


def on_its_side(stream: dict[str, Any]) -> bool:
    """Whether a video stream (as FFprobe lists it) is stored on its side and shown turned by a quarter."""
    entries = stream.get("side_data_list")
    notes = [entry for entry in (entries if isinstance(entries, list) else []) if isinstance(entry, dict)]
    turned = next((entry["rotation"] for entry in notes if "rotation" in entry), None)
    if turned is None:  # older files and versions of FFprobe
        turned = (stream.get("tags") or {}).get("rotate") if isinstance(stream.get("tags"), dict) else None
    try:
        return round(float(turned or 0)) % 180 == 90
    except (TypeError, ValueError, OverflowError):
        return False


def _segments_from_transcript(
    transcript: dict[str, Any], *, as_written: bool = False, spaced: bool = False, whole: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    as_written = as_written or bool(transcript.get("edited_in_web"))  # then the text is the user's, letter by letter
    segments: list[dict[str, Any]] = []
    for raw in transcript.get("segments", []):
        if not isinstance(raw, dict):
            continue
        known = {} if raw.get("speaker") in (None, "") else {"speaker": raw["speaker"]}
        word_segments = _segments_from_words(raw, as_written=as_written, spaced=spaced, whole=whole)
        if word_segments:
            segments.extend({**segment, **known} for segment in word_segments)
            continue
        try:
            start = float(raw["start"])
            end = float(raw["end"])
        except (KeyError, TypeError, ValueError):
            continue
        text = str(raw.get("text", "")).strip()
        if end <= start or not text:
            continue
        segment = {"start": start, "end": end, "text": text, **known}
        if "source_probability" in raw:  # a translation, see subtitle_translation
            segment["source_probability"] = raw["source_probability"]
        segments.append(segment)
    return segments


def _words_with_spaces(raw_segment: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
    """The words of a segment, and whether its text has a space before each of them."""
    raw_words = raw_segment.get("words")
    words = [word for word in raw_words if isinstance(word, dict) and _word_text(word)] if isinstance(raw_words, list) else []
    written = _as_written(str(raw_segment.get("text") or ""), [_word_text(word) for word in words]) if words else None
    return [(word, part.startswith(" ")) for word, part in zip(words, written or [""] * len(words), strict=True)]


def _word_text(word: dict[str, Any]) -> str:
    return str(word.get("word") or word.get("text") or "").strip()


def _segments_from_words(
    raw_segment: dict[str, Any], *, as_written: bool = False, spaced: bool = False, whole: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """``spaced`` adds the spaces the text of the segment has between the words, and changes nothing else: the captions are
    divided as without them. ``whole``: see ``segments_from_transcript``."""
    raw_words = raw_segment.get("words")
    if not isinstance(raw_words, list):
        return []

    spaces = {id(word) for word, space in _words_with_spaces(raw_segment) if space} if spaced and not as_written else set()
    words: list[dict[str, Any]] = []
    after_space: set[int] = set()
    max_word_duration = 1.8
    for raw_word in raw_words:
        if not isinstance(raw_word, dict):
            continue
        text = _word_text(raw_word)
        if not text:
            continue
        try:
            start = float(raw_word["start"])
            end = float(raw_word["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end <= start:
            continue
        if end - start > max_word_duration and not raw_word.get("approximate"):  # see transcript_edits
            end = start + max_word_duration
        word_payload: dict[str, Any] = {"start": start, "end": end, "text": text}
        probability = raw_word.get("probability")
        if isinstance(probability, (int, float)):
            word_payload["probability"] = float(probability)
        words.append(word_payload)
        if id(raw_word) in spaces:
            after_space.add(id(word_payload))
    if as_written:
        written = _as_written(str(raw_segment.get("text") or ""), [str(word["text"]) for word in words])
        words = [{**word, "text": text} for word, text in zip(words, written or [], strict=False) if text]
    if not words:
        return []

    def join(texts: list[str]) -> str:
        return "".join(texts).strip() if as_written else _join_word_texts(texts)

    segments: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    current_start = 0.0
    current_end = 0.0
    max_duration = 5.5
    max_width = 34

    def shown(items: list[dict[str, Any]]) -> list[str]:
        """The words, each with the space before it."""
        texts = [str(item["text"]) for item in items]
        return texts if as_written else [
            (" " if index and _space_between(texts[index - 1][-1], word[0], id(items[index]) in after_space) else "") + word
            for index, word in enumerate(texts)
        ]

    places = list(accumulate((len(text) for text in shown(words)), initial=0))
    line = "".join(shown(words))
    joined, ordinary = blocked_spans(line, whole), ordinary_spans(line, whole)
    inseparable = {number for number, place in enumerate(places) if any(start < place < end for start, end in joined)}
    # The words that go on with the everyday word the one before them began. All of it goes to the next caption if it does not fit.
    goes_on = {
        number for number, place in enumerate(places)
        if any(start < place < end for start, end in ordinary)
        and float(words[number]["start"]) - float(words[number - 1]["end"]) < MAX_GAP_SECONDS
    }

    def flush() -> None:
        if not current:
            return
        texts = shown(current)
        text = "".join(texts).strip()
        if text:
            segment: dict[str, Any] = {
                "start": round(current_start, 3),
                "end": round(current_end, 3),
                "text": text,
                "word_count": len(current),
                "words": [{**item, "text": word} for item, word in zip(current, texts, strict=True)],
            }
            probabilities = [float(item["probability"]) for item in current if isinstance(item.get("probability"), (int, float))]
            if probabilities:
                segment["avg_probability"] = round(sum(probabilities) / len(probabilities), 4)
            segments.append(segment)

    for number, word in enumerate(words):
        start = float(word["start"])
        end = float(word["end"])
        text = str(word["text"])
        if current and number not in inseparable and number not in goes_on:
            gap = start - current_end
            last = number
            while last + 1 in goes_on:
                last += 1
            next_text = join([str(item["text"]) for item in current] + [text])
            whole_text = join([str(item["text"]) for item in [*current, *words[number:last + 1]]])
            should_split = (
                gap >= MAX_GAP_SECONDS
                or float(words[last]["end"]) - current_start > max_duration
                or _visual_width(whole_text) > max_width
                or (_ends_sentence(str(current[-1]["text"])) and _visual_width(next_text) >= 16)
            )
            if should_split:
                flush()
                current = []
        if not current:
            current_start = start
        current.append(word)
        current_end = end
    flush()
    return segments


def _join_word_texts(words: list[str]) -> str:
    result = ""
    for word in words:
        if not word:
            continue
        if result and _needs_word_space(result[-1], word[0]):
            result += " "
        result += word
    return result


def _needs_word_space(left: str, right: str) -> bool:
    return left.isascii() and right.isascii() and (left.isalnum() or left in {"'", '"'}) and (right.isalnum() or right in {"'", '"'})


def _space_between(left: str, right: str, written: bool) -> bool:
    return _needs_word_space(left, right) or (written and may_be_spaced(left, right))


def _ends_sentence(text: str) -> bool:
    return text.rstrip().endswith(("。", "！", "？", ".", "!", "?"))


def _prepare_subtitle_segments(settings: Settings, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prepared = []
    min_duration = max(0.0, float(settings.subtitle_min_duration_seconds))
    for segment in segments:
        start = float(segment["start"])
        end = float(segment["end"])
        # A caption that was given time is judged by the duration it was spoken with.
        duration = round(float(segment.get("cue_seconds", end - start)), 3)
        if duration < min_duration and not segment.get("short_speech"):
            continue
        text = apply_replacements(str(segment["text"]), settings.subtitle_replacements)
        text = censor_text(text, settings.profanity_words, replacement=settings.subtitle_censor_replacement)
        if text.strip() and not _looks_like_background_vocal(settings, start, start + duration, text, segment):
            prepared_segment: dict[str, Any] = {"start": start, "end": end, "text": text}
            for key in CUE_NOTES:
                if key in segment:
                    prepared_segment[key] = segment[key]
            prepared.append(prepared_segment)
    return prepared


def _looks_like_background_vocal(settings: Settings, start: float, end: float, text: str, segment: dict[str, Any]) -> bool:
    if not settings.subtitle_music_vocal_filter_enabled:
        return False
    duration = max(0.0, end - start)
    min_duration = max(0.0, settings.subtitle_music_vocal_min_duration_seconds)
    min_rate = max(0.0, settings.subtitle_music_vocal_min_chars_per_second)
    min_probability = max(0.0, settings.subtitle_music_vocal_min_avg_probability)
    if duration < min_duration:
        return False
    normalized = "".join(char for char in text.strip() if not char.isspace())
    if not normalized:
        return True
    compact_patterns = ["".join(pattern.split()) for pattern in settings.subtitle_music_vocal_patterns if pattern.strip()]
    if compact_patterns and any(pattern and pattern in normalized for pattern in compact_patterns):
        return True
    text_rate = len(normalized) / max(0.001, duration)
    if min_rate > 0 and text_rate < min_rate and not _may_be_a_short_spoken_line(normalized, duration, min_rate, segment):
        return True
    probability = segment.get("avg_probability")
    if min_probability > 0 and isinstance(probability, (int, float)) and float(probability) < min_probability:
        return True
    return False


def _may_be_a_short_spoken_line(text: str, duration: float, min_rate: float, segment: dict[str, Any]) -> bool:
    """Whether a thin line may only look thin because its length is a guess.

    Without word times Whisper mostly gives whole seconds, and two of them to a line that was said in one. A character that
    is a syllable is counted once, so a sound that is held or repeated (啊, 啦啦啦) is no such line.
    """
    if "word_count" in segment or duration > 2.005:
        return False
    syllables = {char for char in text if char.isdecimal() or unicodedata.east_asian_width(char) in {"F", "W"}}
    return len(syllables) >= min_rate


def _remap_segments_to_clips(segments: list[dict[str, Any]], clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return remap_segments(segments, clips) if clips else segments


def _ass_document(settings: Settings, segments: list[dict[str, Any]], play_res: tuple[int, int]) -> str:
    style = _style_values(settings, play_res)
    play_res_x, play_res_y = play_res
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        (
            "Style: Default,"
            f"{style['font_name']},{style['font_size']},{style['primary_color']},&H000000FF,"
            f"{style['outline_color']},{style['back_color']},-1,0,0,0,100,100,0,0,1,"
            f"{style['outline']:g},{style['shadow']:g},{style['alignment']},80,80,{style['margin_v']},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    max_lines = max(1, int(style.get("max_lines") or 2))
    for segment in segments:
        for event in _subtitle_events_for_segment(segment, style, play_res_x, max_lines):
            lines.append(
                "Dialogue: 0,"
                f"{_ass_time(event['start'])},{_ass_time(event['end'])},Default,,0,0,0,,"
                f"{_escape_ass_text(event['text'])}"
            )
    lines.append("")
    return "\n".join(lines)


def _subtitle_events_for_segment(
    segment: dict[str, Any],
    style: dict[str, Any],
    play_res_x: int,
    max_lines: int,
) -> list[dict[str, Any]]:
    text = _normalize_subtitle_text(str(segment["text"]))
    if not text:
        return []
    max_lines = max(1, int(max_lines))
    max_units = _max_chars_per_line(style, play_res_x)
    # ASR backends and manual overrides can return a very long segment. Build
    # the final visual lines first, then group them into bounded events. This is
    # the last line-limit invariant before ASS serialization and deliberately
    # preserves all text instead of clipping lines that do not fit.
    visual_lines = _wrap_subtitle_lines(text, max_units)
    chunks = [
        "\n".join(visual_lines[index:index + max_lines])
        for index in range(0, len(visual_lines), max_lines)
    ]
    if not chunks:
        return []

    start = float(segment["start"])
    end = float(segment["end"])
    duration = max(0.01, end - start)
    total_weight = sum(max(1, _visual_width(chunk)) for chunk in chunks)
    offset = start
    events = []
    for index, chunk in enumerate(chunks):
        if index == len(chunks) - 1:
            chunk_end = end
        else:
            chunk_end = min(end, offset + duration * (max(1, _visual_width(chunk)) / total_weight))
        if chunk and chunk_end > offset:
            events.append({"start": round(offset, 3), "end": round(chunk_end, 3), "text": chunk})
        offset = chunk_end
    return events


def _normalize_subtitle_text(text: str) -> str:
    """Normalize ASR text and neutralize embedded ASS line-break commands."""
    return " ".join(text.replace(r"\N", " ").replace(r"\n", " ").split())


def _style_values(settings: Settings, play_res: tuple[int, int]) -> dict[str, Any]:
    style = {
        "font_name": settings.ass_font_name,
        "font_size": settings.ass_font_size,
        "primary_color": settings.ass_primary_color,
        "outline_color": settings.ass_outline_color,
        "back_color": settings.ass_back_color,
        "alignment": settings.ass_alignment,
        "margin_v": settings.ass_margin_v,
        "outline": settings.ass_outline,
        "shadow": settings.ass_shadow,
        "max_lines": settings.ass_max_lines,
    }
    presets: dict[str, dict[str, Any]] = {
        "douyin": {
            "font_size": 52,
            "primary_color": "&H00FFFFFF",
            "outline_color": "&H00000000",
            "back_color": "&H00000000",
            "outline": 3,
            "shadow": 0,
            "alignment": 2,
            "margin_v": 180,
        },
        "bilibili": {
            "font_size": 48,
            "primary_color": "&H00FFFFFF",
            "outline_color": "&H00643B16",
            "back_color": "&H64000000",
            "outline": 3,
            "shadow": 1,
            "alignment": 2,
            "margin_v": 80,
        },
    }
    style.update(presets.get(settings.ass_preset.strip().lower(), {}))
    play_res_x, play_res_y = play_res
    if play_res_y > play_res_x and settings.ass_vertical_font_size > 0:
        style["font_size"] = settings.ass_vertical_font_size
        style["margin_v"] = max(int(style["margin_v"]), 150)
    return style


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _max_chars_per_line(style: dict[str, Any], play_res_x: int) -> int:
    font_size = max(1, int(style.get("font_size") or 52))
    horizontal_margin = 160
    return max(16, min(52, int((play_res_x - horizontal_margin) / (font_size * 0.45))))


def _wrap_subtitle_text(text: str, style: dict[str, Any], play_res_x: int, max_lines: int) -> str:
    value = _normalize_subtitle_text(text)
    if not value:
        return ""
    max_chars = _max_chars_per_line(style, play_res_x)
    return "\n".join(_wrap_subtitle_lines(value, max_chars)[:max(1, max_lines)])


def _wrap_subtitle_lines(text: str, max_units: int) -> list[str]:
    """Wrap normalized subtitle text without dropping overflowing lines."""
    lines: list[str] = []
    remaining = text
    while _visual_width(remaining) > max_units:
        split_at = _best_split_index(remaining, max_units)
        chunk = remaining[:split_at].strip()
        if chunk:
            lines.append(chunk)
        remaining = remaining[split_at:].strip()
    if remaining:
        lines.append(remaining)
    return lines


def _best_split_index(text: str, max_units: int) -> int:
    hard_limit = max(1, _index_for_visual_width(text, max_units))
    if hard_limit >= len(text):
        return len(text)
    min_index = max(1, _index_for_visual_width(text, max(1, int(max_units * 0.45))))
    punctuation = "，。！？；、,.!?;: "
    split_at = max(text.rfind(mark, 0, hard_limit + 1) for mark in punctuation)
    if split_at >= min_index:
        return split_at + 1
    return hard_limit


def _index_for_visual_width(text: str, max_units: int) -> int:
    total = 0
    for index, char in enumerate(text):
        total += _char_width(char)
        if total > max_units:
            return index
    return len(text)


def _visual_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _char_width(char: str) -> int:
    if unicodedata.east_asian_width(char) in {"F", "W"}:
        return 2
    return 1


def _ass_time(seconds: float) -> str:
    centiseconds = max(0, int(round(seconds * 100)))
    cs = centiseconds % 100
    total_seconds = centiseconds // 100
    sec = total_seconds % 60
    total_minutes = total_seconds // 60
    minute = total_minutes % 60
    hour = total_minutes // 60
    return f"{hour}:{minute:02d}:{sec:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", r"\{").replace("}", r"\}").replace("\r\n", r"\N").replace("\n", r"\N")
