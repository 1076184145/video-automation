from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, unquote, urlparse

from . import diagnostics
from .api_context import APIContext
from .api_http_utils import event_last_id, format_sse, parse_range
from .api_system import delete_recording, health_response, publish_package_queue, recording_files, tools_install_snapshot
from .api_security import allowed_request_host
from .config import Settings
from .events import current_event_id, wait_for_events
from .jobs import list_jobs, safe_job_dir
from .library_api import dispatch_library_request
from .routing import CORE_ROUTER, RouteMatch


mimetypes.add_type("font/woff2", ".woff2")

CHUNK_SIZE = 1024 * 1024
# job.log tail for the activity dock's Log tab (see _send_job_log_tail).
LOG_TAIL_DEFAULT_BYTES = 64 * 1024
LOG_TAIL_MAX_BYTES = 1024 * 1024
MAX_JSON_BODY_SIZE = 2 * 1024 * 1024
# The browser may keep static files but must revalidate them on every load: an unchanged file is answered with
# 304, and a changed file is sent again because its ETag is derived from its content.
STATIC_CACHE_CONTROL = "no-cache"


def _static_etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:16] + '"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    for candidate in (if_none_match or "").split(","):
        candidate = candidate.strip()
        if candidate == "*" or candidate.removeprefix("W/") == etag:
            return True
    return False


def _if_range_matches(if_range: str | None, etag: str) -> bool:
    """Whether a Range may be served: If-Range is absent or names the current ETag. If-Range needs a strong match, so
    a weak tag never matches, and neither does a date, because static files are sent without Last-Modified."""
    return if_range is None or if_range.strip() == etag



def _file_identity(handle: BinaryIO) -> str:
    """An opaque name for the file an open handle reads, whatever its path names by now. It comes from the volume and
    file numbers alone, so appends and truncation keep it and a file created in its place gets another.

    Limit: ext4 and some other filesystems give a new file the number of a deleted one. The job logger keeps three
    rotated files, so there a new log can pass for the old one only after four rotations between two polls, or when
    job.log itself was deleted.
    """
    info = os.fstat(handle.fileno())
    return hashlib.sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()[:16]


def _is_still_the_file(first: os.stat_result, now: os.stat_result, *, grows: bool) -> bool:
    """Whether what was opened ``now`` is the file that was opened ``first`` under the same path, with the same contents.

    Another number is another file, also if its size and time are the same. The same number proves less: ext4 gives that of a
    deleted file to the next one, and some network drives have none. A video is never added to, so there a change of its size
    or time says that it is another one. A log ``grows`` and is still the same file, unless it got shorter.
    """
    if not os.path.samestat(first, now):
        return False
    return now.st_size >= first.st_size if grows else (now.st_size, now.st_mtime_ns) == (first.st_size, first.st_mtime_ns)


def _query_int(params: dict[str, list[str]], name: str) -> int | None:
    """A non-negative integer query parameter, or None when it is missing or malformed."""
    values = params.get(name)
    text = values[0].strip() if values else ""
    return int(text) if text.isascii() and text.isdigit() else None

class CoreHTTPRoutes:
    """HTTP transport, static files, SSE, and generic route dispatch."""

    api_context: APIContext

    def end_headers(self) -> None:
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/v1/"):
            response = dispatch_library_request(
                self.api_context.settings,
                "GET",
                unquote(parsed.path),
            )
            if response is not None:
                status, payload = response
                self._json(payload, status=status)
                return
        if not self._dispatch_core_route("GET", parsed.path, parsed.query):
            self._json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/v1/"):
            payload = self._read_json()
            if payload is None:
                return
            with self._library_request_guard("POST", unquote(parsed.path)) as refusal:
                response = refusal or dispatch_library_request(
                    self.api_context.settings,
                    "POST",
                    unquote(parsed.path),
                    payload,
                )
            if response is not None:
                status, body = response
                self._json(body, status=status)
                return
        if not self._dispatch_core_route("POST", parsed.path, parsed.query):
            self._json({"error": "not found"}, status=404)

    def _library_request_guard(self, _method: str, _path: str) -> Any:
        """A context around one /api/v1/ request that yields None, or a (status, body) refusal sent instead of the
        request. Nothing here; the job routes guard the queue actions that start work on a job (JobRoutes)."""
        return contextlib.nullcontext(None)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/v1/"):
            response = dispatch_library_request(
                self.api_context.settings,
                "DELETE",
                unquote(parsed.path),
            )
            if response is not None:
                status, payload = response
                self._json(payload, status=status)
                return
        if not self._dispatch_core_route("DELETE", parsed.path, parsed.query):
            self._json({"error": "not found"}, status=404)

    def _dispatch_core_route(self, method: str, path: str, query: str) -> bool:
        matched = CORE_ROUTER.resolve(method, path)
        if matched is None:
            return False
        handler = getattr(self, f"_route_{matched.endpoint}", None)
        if not callable(handler):
            return False
        handler(matched, query)
        return True

    def _route_root(self, _matched: RouteMatch, _query: str) -> None:
        self._send_static_file("index.html")

    def _route_static_file(self, matched: RouteMatch, _query: str) -> None:
        self._send_static_file(matched.params["asset_path"])

    def _local_diagnostics_request(self) -> bool:
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "").lower()
        local = ipaddress.ip_address(self.client_address[0]).is_loopback
        if (not local or (origin is not None and origin.lower() != f"http://{host}")
                or self.headers.get("Sec-Fetch-Site", "none") not in {"none", "same-origin"}):
            self._json({"error": "local requests only"}, status=403)
            return False
        return True

    def _route_diagnostics(self, _matched: RouteMatch, query: str) -> None:
        if not self._local_diagnostics_request():
            return
        try:
            args = parse_qs(query, keep_blank_values=True, max_num_fields=3, strict_parsing=True)
            if any(len(v) != 1 or k not in {"hide_names", "include_logs", "job_id"} for k, v in args.items()):
                raise ValueError
            flags = {key: args.get(key, ["1"])[0] for key in ("hide_names", "include_logs")}
            if any(value not in {"0", "1"} for value in flags.values()):
                raise ValueError
            job_id = args.get("job_id", [""])[0]
            diagnostics.validate_job_id(job_id)
        except ValueError:
            self._json({"error": "invalid diagnostic parameters"}, status=400)
            return
        locale = self.headers.get("Accept-Language", "en").split(",")[0].split(";")[0]
        theme = self.headers.get("X-UI-Theme", "")
        try:
            payload = diagnostics.report(
                self.api_context.settings, hide_names=flags["hide_names"] == "1",
                include_logs=flags["include_logs"] == "1", job_id=job_id,
                locale="zh-CN" if locale.lower().startswith("zh") else "en",
                theme=theme if theme in {"light", "dark"} else "unknown",
            )
        except Exception:  # report() isolates its sections; this is a last resort, and never echoes the error
            self._json({"error": "diagnostic report unavailable"}, status=500)
            return
        self._json(payload)

    def _route_open_logs(self, _matched: RouteMatch, _query: str) -> None:
        if not self._local_diagnostics_request() or self._read_json() is None:
            return
        try:
            diagnostics.open_logs(self.api_context.settings)
        except FileNotFoundError:
            self._json({"error": "log directory or file manager unavailable"}, status=404)
            return
        except OSError:
            self._json({"error": "cannot open log directory"}, status=500)
            return
        self._json({"ok": True})

    def _route_health(self, _matched: RouteMatch, _query: str) -> None:
        payload = health_response(Settings.load())
        queue_worker = getattr(self.server, "queue_worker", None)
        payload["queue_worker"] = (
            queue_worker.status()
            if queue_worker is not None
            else {
                "mode": "disabled",
                "running": False,
                "pid": None,
                "workers": 0,
                "restart_count": 0,
            }
        )
        self._json(payload)

    def _route_recordings(self, _matched: RouteMatch, _query: str) -> None:
        self._json(recording_files(self.api_context.settings))

    def _route_delete_recording(self, _matched: RouteMatch, _query: str) -> None:
        payload = self._read_json()
        if payload is None:
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("relative_path"), str):
            self._json({"error": "relative_path must be a string"}, status=400)
            return
        try:
            self._json(delete_recording(self.api_context.settings, payload["relative_path"]))
        except FileNotFoundError:
            self._json({"error": "recording not found"}, status=404)
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            self._json({"error": str(exc)}, status=409)
        except OSError:
            self._json({"error": "cannot move recording; check file permissions or whether it is in use"}, status=409)

    def _route_publish_packages(self, _matched: RouteMatch, _query: str) -> None:
        self._json(publish_package_queue(self.api_context.settings))

    def _route_events(self, _matched: RouteMatch, query: str) -> None:
        self._send_events(query)

    def _route_job_file(self, matched: RouteMatch, query: str) -> None:
        self._send_job_file(
            matched.params.get("job_name", ""),
            matched.params["filename"],
            query,
        )

    def _route_job_log_tail(self, matched: RouteMatch, query: str) -> None:
        self._send_job_log_tail(matched.params.get("job_name", ""), query)

    def _send_events(self, query: str = "") -> None:
        requested_last_id = event_last_id(self.headers.get("Last-Event-ID"), query)
        last_id = requested_last_id
        snapshot_id = current_event_id()
        try:
            self.send_response(200)
            self._cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(
                format_sse(
                    "hello",
                    {
                        "jobs": [self._job_payload(job) for job in list_jobs(self.api_context.settings)],
                        "tools_install": tools_install_snapshot(),
                        "server_time": datetime.now().isoformat(timespec="seconds"),
                    },
                    event_id=snapshot_id,
                ).encode("utf-8")
            )
            self.wfile.flush()
            if requested_last_id <= 0 or requested_last_id > snapshot_id:
                last_id = snapshot_id
            while True:
                events = wait_for_events(last_id, timeout_seconds=15.0)
                if not events:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    continue
                for event in events:
                    last_id = event.id
                    self.wfile.write(
                        format_sse(event.type, event.payload, event_id=event.id).encode("utf-8")
                    )
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _safe_job_dir(self, job_name: str) -> Path | None:
        job_dir = safe_job_dir(self.api_context.settings.jobs_dir, job_name)
        if job_dir is None:
            self._json({"error": "invalid job"}, status=400)
            return None
        return job_dir

    def _safe_job_file(self, job_name: str, filename: str) -> Path | None:
        """The resolved path of a file in a job's directory, or None once the error response is sent.

        Links are followed before the containment check, so callers must open the returned path. One that leads out
        of the directory, or that cannot be resolved, is a 400; a missing file is a 404.
        """
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return None
        for attempt in range(3):
            try:
                path = (job_dir / filename).resolve()
                path.relative_to(job_dir)
                break
            except (OSError, RuntimeError, ValueError):
                # A file that is moved at this moment also looks as if it were elsewhere (Windows). Only a link that leads
                # out does so every time.
                if attempt == 2:
                    self._json({"error": "invalid file"}, status=400)
                    return None
        if not path.is_file():
            self._json({"error": "file not found"}, status=404)
            return None
        return path

    def _send_job_file(self, job_name: str, filename: str, query: str = "") -> None:
        path = self._safe_job_file(job_name, filename)
        if path is None:
            return
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self._send_file(path, content_type, attachment=("download=1" in query))

    def _send_job_log_tail(self, job_name: str, query: str = "") -> None:
        """Tail a job's job.log for polling. Unlike a Range request on /files/job.log, an empty log or one with
        nothing new is not an error: every answer is 200.

        ``?offset=N`` asks for the bytes written after byte N, so the body is empty when nothing was appended.
        Without an offset, when the log was replaced (see below) or is now shorter than N (truncated), or when more
        than LOG_TAIL_MAX_BYTES were appended since, the body is the log's last ``?tail=`` bytes instead and
        ``X-Log-Reset: 1`` tells the client to replace what it shows. ``X-Log-Start`` is the offset of the first
        byte sent and ``X-Log-Size`` the log's size when it was read.

        ``X-Log-Id`` names the file that was read. A client sends it back as ``?log_id=`` with its offset, which
        shows a rotation even when the new log has already grown past N. Without ``log_id`` only the size is compared.
        A log rewritten in place that has regrown past N by the next poll is not detected: it is still the same file.
        """
        path = self._safe_job_file(job_name, "job.log")
        if path is None:
            return
        params = parse_qs(query)
        offset = _query_int(params, "offset")
        known_id = params.get("log_id", [""])[0]
        tail = min(_query_int(params, "tail") or LOG_TAIL_DEFAULT_BYTES, LOG_TAIL_MAX_BYTES)
        try:
            with path.open("rb") as handle:
                log_id = _file_identity(handle)
                size = handle.seek(0, 2)
                replaced = bool(known_id) and known_id != log_id
                reset = offset is None or replaced or offset > size or size - offset > LOG_TAIL_MAX_BYTES
                start = max(0, size - tail) if reset else offset
                handle.seek(start)
                body = handle.read(size - start)
        except OSError:
            # Rotated away between the check and the read: the next poll finds the new log.
            self._json({"error": "file not found"}, status=404)
            return
        self.send_response(200)
        self._cors_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Log-Start", str(start))
        self.send_header("X-Log-Size", str(size))
        self.send_header("X-Log-Reset", "1" if reset else "0")
        self.send_header("X-Log-Id", log_id)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _send_static_file(self, raw_path: str) -> None:
        web_root = (self.api_context.settings.root / "web").resolve()
        path = (web_root / raw_path).resolve()
        try:
            path.relative_to(web_root)
        except ValueError:
            self._json({"error": "invalid static path"}, status=400)
            return
        if not path.is_file():
            self._json({"error": "not found"}, status=404)
            return
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        # One read gives the ETag, the length and the body, so a file replaced while it is being served can never go
        # out under the other version's ETag.
        data = path.read_bytes()
        etag = _static_etag(data)
        # Chromium's HTTP cache revalidates with an ETag only on HTTP/1.1 responses (on HTTP/1.0 it would need
        # Last-Modified, which cannot tell apart two edits within one second). The server still closes the
        # connection after each request, and _send_status says so.
        self.protocol_version = "HTTP/1.1"
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self._send_status(304)
            self._cors_headers()
            self.send_header("Cache-Control", STATIC_CACHE_CONTROL)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        self._send_static_body(data, content_type, etag)

    def _send_status(self, code: int) -> None:
        self.send_response(code)
        if self.protocol_version != "HTTP/1.0":
            self.send_header("Connection", "close")

    def _send_static_body(self, data: bytes, content_type: str, etag: str) -> None:
        size = len(data)
        # A Range made against another version of the file (If-Range names an old ETag) is ignored: the whole
        # current file is sent instead, so a slice of one version is never combined with bytes of another.
        range_header = self.headers.get("Range") if _if_range_matches(self.headers.get("If-Range"), etag) else None
        byte_range = parse_range(range_header, size) if range_header else None
        if range_header and byte_range is None:
            self._send_status(416)
            self._cors_headers()
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        start, end = byte_range if byte_range else (0, size - 1)
        body = data[start:end + 1]
        self._send_status(206 if byte_range else 200)
        self._cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", STATIC_CACHE_CONTROL)
        self.send_header("ETag", etag)
        if byte_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _send_file(
        self,
        path: Path,
        content_type: str,
        *,
        attachment: bool,
        cache_control: str | None = None,
    ) -> None:
        range_header = self.headers.get("Range")
        try:
            with path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                size = stat.st_size
                byte_range = parse_range(range_header, size) if range_header else None
                # Without a Range the whole file is sent, bytes 0 to size - 1: an empty file has a length of 0 and no body.
                start, end = byte_range if byte_range else (0, size - 1)
                # Read before the answer begins: a file that cannot be read any more can still be answered with an error.
                handle.seek(start)
                chunk = handle.read(max(0, min(CHUNK_SIZE, end - start + 1)))
        except FileNotFoundError:  # a save or a render moved it since it was found
            self._json({"error": "file not found"}, status=404)
            return
        except OSError:  # no access, or another program keeps it to itself
            self._json({"error": "the file cannot be read at the moment"}, status=503)
            return
        if range_header and byte_range is None:
            self.send_response(416)
            self._cors_headers()
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        content_length = end - start + 1
        self.send_response(206 if byte_range else 200)
        self._cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        if byte_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        # A player reads a video in small steps and keeps the connection open while it is paused. The file is open only
        # while a piece of it is read: on Windows a new render could not replace it otherwise. Bytes of another file are
        # never added to those of the first one; the answer ends early instead, and players ask again.
        position = start
        try:
            while chunk:
                self.wfile.write(chunk)
                position += len(chunk)
                if position > end:
                    break
                with path.open("rb") as handle:
                    if not _is_still_the_file(stat, os.fstat(handle.fileno()), grows=path.suffix == ".log"):
                        break
                    handle.seek(position)
                    chunk = handle.read(min(CHUNK_SIZE, end - position + 1))
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._json({"error": "invalid Content-Length"}, status=400)
            return None
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY_SIZE:
            self._json({"error": "request body too large"}, status=413)
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._json({"error": "invalid JSON body"}, status=400)
            return None
        if not isinstance(payload, dict):
            self._json({"error": "JSON body must be an object"}, status=400)
            return None
        return payload

    def _json(self, payload: Any, *, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self._cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/api/diagnostics"):
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self) -> None:
        origin = self.api_context.cors_origin(self.headers.get("Origin"))
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header(
            "Access-Control-Expose-Headers",
            "Accept-Ranges, Content-Range, Content-Length, Content-Disposition, "
            "X-Log-Start, X-Log-Size, X-Log-Reset, X-Log-Id",
        )

    def _require_allowed_origin(self) -> bool:
        settings = self.api_context.settings
        if not allowed_request_host(
            self.headers.get_all("Host", []),
            bound_host=str(self.server.server_address[0]),
            bound_port=self.server.server_port,
            allow_remote=bool(getattr(settings, "api_allow_remote", False)),
            allowed_origins=getattr(settings, "api_allowed_origins", ()),
        ):
            self._json({"error": "host not allowed"}, status=421)
            return False
        if self.api_context.origin_is_allowed(self.headers.get("Origin")):
            return True
        self._json({"error": "origin not allowed"}, status=403)
        return False
