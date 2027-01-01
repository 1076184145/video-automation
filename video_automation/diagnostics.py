"""Local, opt-in issue reports. Only allowlisted values leave the health payload.

Log text passes two redaction layers. The mandatory layer always runs, whatever the user picks:
credentials and private keys, email, network and hardware addresses, home folders, and the local
user and computer names. The name layer runs while "Hide file and folder names" is on: job names,
media file names and the folders of every path. Both replace only the sensitive part, so
timestamps, progress counters and error messages stay readable.
"""
from __future__ import annotations

import getpass
import ipaddress
import json
import os
import platform
import re
import socket
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from . import __version__
from .build_info import build_info
from .api_security import SESSION_TOKEN_ENV
from .config import Settings
from .health import health_payload
from .jobs import list_jobs, safe_job_dir, valid_job_name
from .path_security import checked_local_directory, nofollow_stat, regular_file

ISSUE_URL = "https://github.com/1076184145/video-automation/issues/new?template=bug_report.yml"
# GitHub prefills an issue-form field from the query parameter named after the field's id in
# .github/ISSUE_TEMPLATE/bug_report.yml. A plain `body` parameter does not reach a form field.
ISSUE_FIELD = "diagnostics"
MAX_BYTES = 20 * 1024
MAX_LINES = 150
LOG_NAMES = ("worker.log", "queue_worker.log", "transcription_worker.log")
LABEL_BYTES = 64  # room in each log's share for its label line, such as "--- queue_worker.log ---"
REDACTED = "[REDACTED]"
PRIVATE_KEY = "[REDACTED PRIVATE KEY]"
T = TypeVar("T")

# --- Mandatory layer ---------------------------------------------------------------------------
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_KEY_LABEL = r"[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
KEY_BEGIN = re.compile(r"-----BEGIN " + _KEY_LABEL)
KEY_END = re.compile(r"-----END " + _KEY_LABEL)
KEY_INLINE = re.compile(KEY_BEGIN.pattern + r".*?(?:" + KEY_END.pattern + r"|$)")
# A line that is nothing but a long base64 run: the body of a key whose markers are out of view.
BLOB = re.compile(r"\s*[A-Za-z0-9+/]{40,}={0,2}\s*")
HEADER = re.compile(
    r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie|x-(?:goog-)?api-key|x-auth-token)(\s*[\"']?\s*[:=]\s*)\S.*"
)
SCHEME = re.compile(r"(?i)\b(bearer|basic)(\s+)([A-Za-z0-9._~+/-]+=*)")
QUERY = re.compile(r"(?i)([?#&;](?:key|code|sig|signature|token|access_token|auth|launch|launch_token|session_token|media_token|event_token|x-amz-[\w-]+|x-goog-[\w-]+)=)[^&#\s\"'<>]+")
KEYED = re.compile(
    r"(?i)(?<![\w-])[\w.-]*?"
    r"(?:api[_-]?key|apikey|access[_-]?key|secret|passw(?:or)?d|pwd|token|credentials?|cookie|sessdata|bili_jct|"
    r"session[_-]?id|signature|sig|auth|webhook|private[_-]?key|keyring)"
    r"(?![a-z])[\w.-]*[\"']?\s*[:=]\s*"
)
# A credential passed as a command-line option with a space ("--api-key VALUE", "--password 'two
# words'"), also inside a logged argument list ("'--token', 'VALUE'"). The option name must end
# with the credential word, so "--token-count 4" and "--max-tokens 512" stay readable, and a value
# that starts with "-" is the next option, so "--token --verbose" keeps "--verbose".
_SECRET_OPTION = (
    r"(?:api[_-]?key|apikey|(?:access|secret|private|client|app|encryption|decryption|crypto)[_-]?key|"
    r"secret|passw(?:or)?d|passphrase|pwd|token|credentials?|cookies?|sessdata|bili[_-]jct|"
    r"session[_-]?id|auth|webhook(?:[_-]?url)?)"
)
OPTION = re.compile(
    rf"(?i)((?<![\w-])--?(?!-|no[_-])[\w.-]*?{_SECRET_OPTION}(?:\s+|[\"']\s*,\s*))"
    r"(\"[^\"\r\n]*\"?|'[^'\r\n]*'?|(?![-\"'])[^\s\"']+)"
)
TOKENS = re.compile(
    r"(?<![\w-])sk-[A-Za-z0-9_-]{6,}"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bhf_[A-Za-z0-9]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    # token_urlsafe(32): exact standalone app launch/session/file/event credential.
    r"|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9_-])[0-9]{9,12}_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
)
USERINFO = re.compile(r"(?<=://)[^\s/@\"'<>]+@")
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")
MAC = re.compile(r"(?<![\w:-])[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![\w:-])")
ADDRESS = re.compile(
    r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.]*\d)"
    r"|(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?:%[\w.-]+)?(?![\w:])"
)
# Home folders. A Windows profile name may contain spaces, so it runs up to the next separator,
# quote or end of line; otherwise only one word is taken, so a following message survives. The
# drive colon may be escaped, as in FFmpeg filter graphs (C\:/Users/...). An apostrophe inside a
# name (O'Brien, or O\'\''Brien as FFmpeg escapes it in a quoted filter option) is part of the name
# when a name character follows it; otherwise it is a closing quote.
_APOSTROPHE = r"(?:\\?')+(?=[^\s\\/\"'<>|:*?,;()\[\]{}])"
_HOME_NAME = rf"(?:[^\\/\r\n\"'<>|:*?]|{_APOSTROPHE})"
_HOME_WORD = rf"(?:[^\\/\s\"'<>|:*?]|{_APOSTROPHE})"
HOME_WINDOWS = re.compile(
    r"(?i)(?:\b[a-z]\\?:[\\/]+|(?<![\w.:\\/])\\+)users[\\/]+"
    rf"(?:{_HOME_NAME}+?(?=(?!{_APOSTROPHE})(?:[\\/\"'<>|*?]|:(?:\s|$)|\s*$))|{_HOME_WORD}+)"
)
HOME_POSIX = re.compile(rf"(?i)/(?:home|users)/(?:{_HOME_NAME}+?(?=/)|{_HOME_WORD}+)")
PLACEHOLDER_WORDS = {"user", "host", "ip", "email", "mac", "redacted", "hidden", "dir", "media", "job"}

# --- Name layer --------------------------------------------------------------------------------
EXTENSIONS = (
    "mp4|mkv|mov|avi|webm|m4v|mts|m2ts|ts|mxf|3gp|3g2|vob|mpeg|mpg|hevc|wmv|flv|"
    "m4a|wav|flac|mp3|aac|ogg|opus|srt|ass|vtt|jpg|jpeg|png|gif|webp|heic|json|log|txt"
)
EXT = rf"\.(?:{EXTENSIONS})(?![\w\\/])"
EXT_RE = re.compile(EXT, re.I)
# Job folders are named <YYYYMMDD-HHMMSS>-<media file stem>-<uuid4 hex> (jobs.create_job), so a
# job name is recognized even after its job was deleted.
JOB_SHAPE = re.compile(r"(?<![\w-])\d{8}-\d{6}-[\w-]+?-[0-9a-f]{32}(?![\w-])")
# Path roots: a drive (also FFmpeg-escaped), a UNC share, a leading slash or backslash, ./ ../ ~/.
# A slash inside a word, number or URL ("3/10", "h264/aac", "https://host/v1") is not a root.
PATH_ROOT = re.compile(
    r"\b[A-Za-z]\\?:[\\/]"
    r"|(?<![\w.:\\/])\\\\(?=[^\s\\])"
    r"|(?<![\w.:\\/~-])[\\/](?=[^\s\\/])"
    r"|(?<![\w.:\\/])(?:\.{1,2}|~)[\\/]"
)
# Where a path ends: a quote or bracket, a comma, semicolon or colon before a space, or a space
# before another path root.
PATH_STOP = re.compile(r"[\"'<>|\r\n\t]|[,;:](?=\s|$)|\s+(?=[\\/~]|[A-Za-z]\\?:[\\/])")
SEPARATOR = re.compile(r"([\\/]+)")
PLACEHOLDER = re.compile(r"<[A-Za-z_]+(?:_\d+)?>|\[REDACTED(?: PRIVATE KEY)?\]")
_DELIMITERS = r"\"'<>|=,;()\[\]{}"
# A relative path that ends in a media file. Its folders run back to the previous delimiter. A slash
# between digits ("3/10") is a counter and "://" starts a URL, so neither begins a path.
RELATIVE_MEDIA = re.compile(
    rf"(?:^|(?<=[{_DELIMITERS}]))(?P<body>(?:(?!://)[^{_DELIMITERS}\r\n])*?(?<!\d)[\\/])"
    rf"(?P<name>[^{_DELIMITERS}\r\n\\/]+?)(?P<ext>{EXT})",
    re.I,
)
QUOTED_MEDIA = re.compile(rf"(?<=[\"'])(?P<name>[^\"'\r\n\\/<>|]+?)(?P<ext>{EXT})(?=[\"'])", re.I)
BARE_MEDIA = re.compile(
    rf"(?<![^\s\"'<>|*?\\/=,;:()\[\]{{}}])(?P<name>[^\s\"'<>|*?\\/=,;:()\[\]{{}}]+?)(?P<ext>{EXT})", re.I
)
NAMED = re.compile(
    r"(?i)(?<![\w-])(?:project(?:_name)?|folder|file(?:_?name|_?path)?|job(?:_id|_name)?|title|"
    r"source(?:_path)?|stem|input(?:_path)?|output(?:_name|_path)?)[\"']?\s*[:=]\s*"
)
# Generic folders and the files the app itself writes stay readable; they name nothing personal.
SAFE_DIRS = {
    "processing", "jobs", "logs", "logs-runtime", "input", "recordings", "output", "subtitles", "segments",
    "variants", "uvr", "publish_packages", "project_exports", "config", "tools", "bin", "web", "_internal",
    "site-packages", "lib", "scripts", "venv", ".venv", "appdata", "local", "locallow", "roaming", "temp", "tmp",
    "var", "usr", "opt", "mnt", "program files", "program files (x86)", "programdata", "windows", "system32",
    "desktop", "documents", "downloads", "videos", "movies", "music", "pictures", "onedrive", "video-automation",
    "videoautomation", "videoautomationstandard", "videoautomationlite", "ffmpeg", "python",
}
SAFE_STEMS = {
    "job", "transcript", "cuts", "manifest", "highlights", "cover_manifest", "metadata", "scene",
    "final_render_preview", "clip_refinement", "web_preview", "thumbnail", "silence", "review", "publish_package",
    "final", "crop_plan", "audio_hq", "audio", "subtitles", "segments_manifest", "render_preview",
    "publish_extension_manifest", "highlight_thumbnail", "highlight_render_preview", "highlight_cut", "freeze",
    "feedback", "webhook_plan", "waveform", "uvr_plan", "transcription_settings", "transcription_attempts",
    "subtitles_clipped", "stage_timings", "run_config", "render_review", "project_export_manifest",
    "platform_export_plan", "highlights_attempt", "worker", "queue_worker", "transcription_worker",
    "local-llm-server", "desktop_app_error", "build_info", "ffmpeg", "ffprobe", "python", "pythonw",
    "recording",
}


def _value_end(line: str, start: int, clause: bool) -> int:
    """End of the value after a key: a quoted string, a whole clause (`key: value`, or any name), or one token."""
    if start >= len(line):
        return start
    if line[start] in "\"'":
        end = line.find(line[start], start + 1)
        return len(line) if end < 0 else end + 1
    stop = re.compile(r"[,;&}\])]" if clause else r"[\s\"',;&}\])]").search(line, start)
    return stop.start() if stop else len(line)


def _replace_values(pattern: re.Pattern[str], line: str, placeholder: str, *, names: bool = False) -> str:
    """Replace the value after every key `pattern` matches. A name value may contain spaces; a secret ends at one."""
    position = 0
    while match := pattern.search(line, position):
        end = _value_end(line, match.end(), names or ":" in match[0])
        if end > match.end() and not PLACEHOLDER.match(line, match.end()):
            line = line[:match.end()] + placeholder + line[end:]
        position = match.end() + len(placeholder)
    return line


def _scheme(match: re.Match[str]) -> str:
    token = match[3]
    # "Basic Settings" is prose; a Basic credential is 8+ characters mixing case, digits or padding.
    if match[1].lower() == "basic" and (len(token) < 8 or not re.search(r"[\d=A-Z]", token[1:])):
        return match[0]
    return match[1] + match[2] + REDACTED


def _address(match: re.Match[str]) -> str:
    try:
        address = ipaddress.ip_address(match[0])
    except ValueError:
        return match[0]
    base = getattr(address, "ipv4_mapped", None) or address
    return match[0] if base.is_loopback or base.is_unspecified else "<IP>"


def _private_keys(lines: list[str]) -> list[str]:
    """Replace private key blocks, including one whose BEGIN line fell before the start of the log tail."""
    first_begin = next((i for i, line in enumerate(lines) if KEY_BEGIN.search(line)), None)
    first_end = next((i for i, line in enumerate(lines) if KEY_END.search(line)), None)
    output: list[str] = []
    start = 0
    if first_end is not None and (first_begin is None or first_end < first_begin):
        output.append(PRIVATE_KEY)
        start = first_end + 1
    inside = False
    for line in lines[start:]:
        if inside:
            inside = not KEY_END.search(line)
            continue
        begin = KEY_BEGIN.search(line)
        if begin:
            inside = not KEY_END.search(line, begin.end())
            line = KEY_INLINE.sub(PRIVATE_KEY, line)
        output.append(line)
    return output


def _profile_name() -> str:
    """The home folder's name, which can differ from the account name (for example after a rename)."""
    try:
        return Path.home().name
    except (OSError, RuntimeError):
        return ""


def _identities() -> list[tuple[re.Pattern[str], str]]:
    found: dict[str, tuple[str, str]] = {}

    def add(value: str | None, placeholder: str) -> None:
        value = (value or "").strip()
        if len(value) >= 2 and value.lower() not in PLACEHOLDER_WORDS:
            found.setdefault(value.lower(), (value, placeholder))

    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    for value in (host, host.split(".")[0], os.getenv("COMPUTERNAME"), os.getenv("USERDOMAIN")):
        add(value, "<HOST>")
    try:
        user = getpass.getuser()
    except Exception:  # OSError, KeyError or ImportError, by Python version: no user name is not fatal
        user = ""
    for value in (os.getenv("USERNAME"), os.getenv("USER"), os.getenv("LOGNAME"), user, _profile_name()):
        add(value, "<USER>")
    # Longest first, so a computer name that contains the user name is replaced whole.
    ordered = sorted(found.values(), key=lambda item: -len(item[0]))
    return [(re.compile(r"(?<!\w)" + re.escape(value) + r"(?!\w)", re.I), placeholder) for value, placeholder in ordered]


class Redactor:
    """Redacts log text; one instance keeps aliases stable across every log in a report."""

    def __init__(self, hide_names: bool = True, known_names: Iterable[tuple[str, str]] = ()) -> None:
        self.hide_names = hide_names
        self.aliases: dict[tuple[str, str], str] = {}
        self.identities = _identities()
        configured_token = os.environ.get(SESSION_TOKEN_ENV, "")
        self.configured_api_token = configured_token if re.fullmatch(r"[A-Za-z0-9_-]{43,128}", configured_token) else ""
        kinds: dict[str, str] = {}
        for value, kind in known_names:
            value = str(value or "").strip()
            lowered = value.lower()
            if len(value) >= 3 and lowered not in SAFE_STEMS and lowered not in SAFE_DIRS:
                kinds.setdefault(lowered, kind)
        self.known_kinds = kinds
        self.known = None
        if kinds:
            alternation = "|".join(re.escape(value) for value in sorted(kinds, key=len, reverse=True))
            self.known = re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.I)

    def alias(self, kind: str, value: str) -> str:
        key = kind, value.lower()
        if key not in self.aliases:
            self.aliases[key] = f"<{kind}_{len(self.aliases) + 1}>"
        return self.aliases[key]

    def text(self, text: str) -> str:
        lines = [CONTROL.sub("", ANSI.sub("", line)) for line in text.splitlines()]
        return "\n".join(self.line(line) for line in _private_keys(lines))

    def line(self, line: str) -> str:
        if self.configured_api_token:
            line = line.replace(self.configured_api_token, REDACTED)
        if BLOB.fullmatch(line) and all(re.search(cls, line) for cls in ("[A-Z]", "[a-z]", "[0-9]")):
            return REDACTED
        line = HEADER.sub(lambda m: m[1] + m[2] + REDACTED, line)
        line = SCHEME.sub(_scheme, line)
        line = QUERY.sub(lambda m: m[1] + REDACTED, line)
        line = _replace_values(KEYED, line, REDACTED)
        line = OPTION.sub(lambda m: m[1] + (m[2] if PLACEHOLDER.fullmatch(m[2]) else REDACTED), line)
        line = TOKENS.sub(REDACTED, line)
        line = USERINFO.sub(REDACTED + "@", line)
        line = EMAIL.sub("<EMAIL>", line)
        line = MAC.sub("<MAC>", line)
        line = ADDRESS.sub(_address, line)
        line = HOME_WINDOWS.sub("<USER_HOME>", line)
        line = HOME_POSIX.sub("<USER_HOME>", line)
        if self.hide_names:
            line = self.names(line)
        for pattern, placeholder in self.identities:
            line = pattern.sub(placeholder, line)
        return line.replace(chr(96), "'")

    # --- name layer ---
    def known_name(self, match: re.Match[str]) -> str:
        value = match[0]
        kind = self.known_kinds[value.lower()]
        suffix = re.search(EXT + "$", value, re.I) if kind == "media" else None
        if suffix:  # keep the extension, and share one alias with the name's stem
            return self.alias(kind, value[:suffix.start()]) + suffix[0]
        return self.alias(kind, value)

    def names(self, line: str) -> str:
        if self.known is not None:
            line = self.known.sub(self.known_name, line)
        line = JOB_SHAPE.sub(lambda m: self.alias("job", m[0]), line)
        line = self.paths(line)
        return _replace_values(NAMED, line, "<hidden>", names=True)

    def loose(self, text: str) -> str:
        """File names outside rooted paths: relative paths, quoted names, then bare names."""
        text = RELATIVE_MEDIA.sub(self._relative, text)
        text = QUOTED_MEDIA.sub(self._media, text)
        return BARE_MEDIA.sub(self._media, text)

    def _file(self, name: str) -> str:
        return name if name.lower() in SAFE_STEMS or PLACEHOLDER.fullmatch(name) else self.alias("media", name)

    def _media(self, match: re.Match[str]) -> str:
        return self._file(match["name"]) + match["ext"]

    def _segment(self, part: str, kind: str) -> str:
        core = part.strip()
        if not core or PLACEHOLDER.fullmatch(core) or core.lower() in SAFE_DIRS:
            return part
        start = part.index(core)
        return part[:start] + self.alias(kind, core) + part[start + len(core):]

    def _relative(self, match: re.Match[str]) -> str:
        parts = SEPARATOR.split(match["body"])
        masked = "".join(part if i % 2 else self._segment(part, "dir") for i, part in enumerate(parts))
        return masked + self._media(match)  # _media covers only the file name, not the folders before it

    def paths(self, line: str) -> str:
        """Mask every rooted path; the text between paths goes through the loose file-name rules."""
        output: list[str] = []
        position = 0
        while root := PATH_ROOT.search(line, position):
            stop = PATH_STOP.search(line, root.end())
            end = stop.start() if stop else len(line)
            extension = EXT_RE.search(line, root.end(), end)
            if extension:
                end = extension.end()
            candidate = line[root.start():end]
            kept = candidate.rstrip(".,;:!?")
            while kept and kept[-1] in ")]" and kept.count(kept[-1]) > kept.count("(" if kept[-1] == ")" else "["):
                kept = kept[:-1]
            if len(kept) < len(root[0]):
                kept = candidate
            output.append(self.loose(line[position:root.start()]))
            output.append(root[0] + self._path_body(kept[len(root[0]):]) + candidate[len(kept):])
            position = max(end, root.end())
        output.append(self.loose(line[position:]))
        return "".join(output)

    def _path_body(self, body: str) -> str:
        parts = SEPARATOR.split(body)
        last = len(parts) - 1
        for i in range(0, len(parts), 2):
            core = parts[i].strip()
            if i == last and core and not core.startswith("."):
                suffix = re.search(r"\.[A-Za-z0-9]{1,8}$", core)
                if suffix:
                    stem = core[:suffix.start()]
                    if stem.lower() not in SAFE_STEMS and not PLACEHOLDER.fullmatch(stem):
                        start = parts[i].index(core)
                        parts[i] = parts[i][:start] + self.alias("media", stem) + core[suffix.start():] \
                            + parts[i][start + len(core):]
                    continue
            parts[i] = self._segment(parts[i], "dir")
        return "".join(parts)


def redact(text: str, hide_names: bool = True, known_names: Iterable[tuple[str, str]] = ()) -> str:
    return Redactor(hide_names, known_names).text(text)


def known_names(settings: Settings) -> list[tuple[str, str]]:
    """Job folder names and media file names of every job, hidden wherever they appear in a log.

    Each job.json is read on its own, so one damaged job does not expose the names of all the others."""
    names: list[tuple[str, str]] = []
    try:
        root = checked_local_directory(Path(settings.jobs_dir))
        folders = sorted(root.iterdir())
    except (OSError, ValueError):
        return names
    for entry in folders:
        folder = entry.name
        directory = safe_job_dir(root, folder)
        if directory is None:
            continue
        state = directory / "job.json"
        if not regular_file(state):
            continue
        names.append((folder, "job"))
        shaped = re.fullmatch(r"\d{8}-\d{6}-(.+)-[0-9a-f]{32}", folder)
        if shaped:
            names.append((shaped[1], "media"))
        try:
            source = json.loads(state.read_text(encoding="utf-8")).get("source_path")
        except (OSError, ValueError, AttributeError):  # the folder name above is still hidden
            continue
        if isinstance(source, str) and source.strip():
            path = Path(source)
            names.extend([(path.name, "media"), (path.stem, "media")])
    return names


def validate_job_id(job_id: str) -> None:
    if job_id and not valid_job_name(job_id):
        raise ValueError("invalid job_id")


def _job_log(settings: Settings, job_id: str) -> Path | None:
    if job_id:
        name = job_id
    else:
        failed = next((job for job in list_jobs(settings) if job.status == "failed"), None)
        if failed is None:
            return None
        name = failed.job_dir.name
    directory = safe_job_dir(settings.jobs_dir, name)
    if directory is None:
        return None
    log = directory / "job.log"
    return log if regular_file(log) else None


def log_sources(settings: Settings, job_id: str, notes: list[str] | None = None) -> list[Path]:
    """The newest app log plus the selected job's log, defaulting to the most recently updated failed job."""
    newest: tuple[int, Path] | None = None
    try:
        logs_root = checked_local_directory(settings.logs_dir)
    except (OSError, ValueError):
        logs_root = None
    for name in LOG_NAMES if logs_root is not None else ():
        candidate = logs_root / name
        try:
            info = nofollow_stat(candidate)
            if stat.S_ISREG(info.st_mode):
                modified = info.st_mtime_ns
                if newest is None or modified > newest[0]:
                    newest = modified, candidate
        except (OSError, ValueError):
            continue
    paths = [newest[1]] if newest else []
    try:
        job_log = _job_log(settings, job_id)
    except Exception as exc:  # broken job metadata must not hide the app log
        if notes is not None:
            notes.append(f"Job log unavailable ({type(exc).__name__})")
        job_log = None
    if job_log is not None:
        paths.append(job_log)
    return paths


def _read_tail(path: Path, budget: int) -> tuple[list[str], bool]:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - budget)
        stream.seek(start)
        data = stream.read(size - start)
    if start:
        # Drop the partial first record, together with any credential fragment it holds.
        parts = re.split(rb"[\r\n]", data, maxsplit=1)
        data = parts[1] if len(parts) > 1 else b""
    return data.decode("utf-8", errors="replace").splitlines(), bool(start)


def _log_label(path: Path, job_id: str) -> str:
    """A fixed label per log, never a job name: the app log's file name, or which job's log it is."""
    if path.name in LOG_NAMES:
        return path.name
    return "job.log (selected job)" if job_id else "job.log (most recently failed job)"


def recent_logs(settings: Settings, job_id: str, hide_names: bool, notes: list[str] | None = None) -> tuple[str, bool]:
    """Each log's tail under its own label, within MAX_BYTES and MAX_LINES in all, labels included."""
    sources = log_sources(settings, job_id, notes)
    names: list[tuple[str, str]] = []
    if hide_names:
        try:
            names = known_names(settings)
        except Exception as exc:  # the shape and path rules still hide job and file names
            if notes is not None:
                notes.append(f"Job list unavailable ({type(exc).__name__})")
    redactor = Redactor(hide_names, names)
    chunks: list[str] = []
    truncated = False
    for path in sources:
        budget = MAX_BYTES // len(sources) - LABEL_BYTES
        try:
            lines, cut = _read_tail(path, budget)
        except OSError:
            continue
        limit = MAX_LINES // len(sources) - 1
        truncated |= cut or len(lines) > limit
        # Redact each log on its own, after the cuts, so a key block cut open at the top is still found.
        chunk = redactor.text("\n".join(lines[-limit:]))
        encoded = chunk.encode()
        if len(encoded) > budget:  # a placeholder can be longer than the text it replaced
            chunk = encoded[-budget:].partition(b"\n")[2].decode(errors="replace")
            truncated = True
        if chunk:
            chunks.append(f"--- {_log_label(path, job_id)} ---\n{chunk}")
    return "\n".join(chunks), truncated


def native_status(settings: Settings) -> tuple[str, str]:
    try:
        import video_automation_native as native
    except (ImportError, OSError):
        return "fallback", "fallback"
    cuts = settings.native_cuts_enabled and hasattr(native, "cuts")
    wave = settings.native_waveform_enabled and hasattr(native, "waveform_from_wav")
    return ("native" if cuts else "fallback", "native" if wave else "fallback")


def _option(value: Any) -> str:
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if re.fullmatch(r"[\w.:-]{1,48}", text) and not TOKENS.search(text) else "unknown"


def _checks(settings: Settings) -> dict[str, dict[str, Any]]:
    checks = health_payload(settings).get("checks", [])
    return {item["name"]: item for item in checks if isinstance(item, dict) and isinstance(item.get("name"), str)}


def report(settings: Settings, *, hide_names: bool = True, include_logs: bool = True,
           job_id: str = "", locale: str = "en", theme: str = "unknown") -> dict[str, Any]:
    validate_job_id(job_id)
    notes: list[str] = []

    def attempt(label: str, default: T, produce: Callable[[], T]) -> T:
        try:
            return produce()
        except Exception as exc:  # one broken section must not take the report down
            # Only the exception type: its message may hold paths or secrets.
            notes.append(f"{label} unavailable ({type(exc).__name__})")
            return default

    info = attempt("Build info", {}, build_info)

    def field(key: str, default: str = "unknown") -> str:
        value = info.get(key) if isinstance(info, dict) else None
        return value if isinstance(value, str) and re.fullmatch(r"[\w.+-]{1,64}", value) else default

    checks = attempt("Health checks", {}, lambda: _checks(settings))
    cuts, wave = attempt("Native module status", ("unknown", "unknown"), lambda: native_status(settings))
    system = attempt("Operating system", "unknown", lambda: (
        f"{platform.system()} {platform.release()} {platform.version()} ({platform.machine()})"))

    def version(tool: str) -> str:
        entry = checks.get(tool + "_path")
        if not isinstance(entry, dict):
            return "not probed"
        if not entry.get("exists"):
            return "missing"
        match = re.match(r"(?:ffmpeg|ffprobe) version ([\w.+-]+)", str(entry.get("version", "")))
        return match[1] if match else "unknown"

    def availability(*keys: str) -> str:
        results = [bool(checks[key].get("exists")) for key in keys if isinstance(checks.get(key), dict)]
        return ("available" if any(results) else "unavailable") if results else "not probed"

    def setting(name: str) -> str:
        return _option(getattr(settings, name, None))

    lines = [
        "## Environment",
        f"- Video Automation: {field('version', __version__)} · {field('channel')} · {field('git_commit')}",
        f"- Runtime: Python {platform.python_version()} (native_cuts: {cuts}, native_waveform: {wave})",
        f"- OS: {system}",
        f"- Locale: {_option(locale)}",
        f"- FFmpeg: {version('ffmpeg')} · FFprobe: {version('ffprobe')}",
        f"- Accelerator / ASR: NVENC {availability('h264_nvenc')}, "
        f"CUDA {availability('torch_cuda', 'ctranslate2_cuda')} / {setting('whisper_backend')}",
        "", "## Settings",
        f"- Encoder: {setting('render_video_encoder')}",
        f"- Faster Whisper device: {setting('faster_whisper_device')}",
        f"- FunASR device: {setting('funasr_device')}",
        f"- Crop: {setting('vertical_mode')}",
        f"- Subtitles: {setting('ass_preset')}",
        f"- Parallel jobs: {setting('api_parallel_jobs')}",
        f"- Theme: {_option(theme)}",
    ]
    truncated = False
    if include_logs:
        logs, truncated = attempt("Recent logs", ("", False), lambda: recent_logs(settings, job_id, hide_names, notes))
        fence = chr(96) * 3
        lines.extend(["", "## Recent Logs", fence + "text", logs, fence])
    log_dir_exists = attempt("Log folder", False, settings.logs_dir.is_dir)
    if notes:
        lines.extend(["", "## Report Notes", *(f"- {note}" for note in notes)])
    markdown = "\n".join(lines)
    return dict(markdown=markdown, byte_length=len(markdown.encode()), truncated=truncated,
                log_dir_exists=log_dir_exists, github_issue_url=ISSUE_URL, github_issue_field=ISSUE_FIELD,
                support_email="")


def open_logs(settings: Settings) -> None:
    directory = settings.logs_dir.resolve()
    if not directory.is_dir():
        raise FileNotFoundError
    if sys.platform == "win32":
        os.startfile(str(directory))
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(directory)])
