from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import mimetypes
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import diagnostics
from .api_context import APIContext
from .api_http_utils import event_last_id, format_sse, parse_range
from .api_system import delete_recording, health_response, publish_package_queue, recording_files, tools_install_snapshot
from .api_security import allowed_request_host, bearer_matches, file_capability_scope, is_loopback_api_host, stream_capability, stream_capability_matches
from .events import current_event_id, wait_for_events
from .jobs import list_jobs, load_job, safe_job_dir, valid_job_name, valid_relative_file_path
from .path_security import checked_descendant, nofollow_stat, public_webhook_plan, regular_file, checked_local_directory, configured_root_health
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
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Range")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if not self._require_authorization("GET", parsed):
            return
        if parsed.path == "/auth/session":
            events, expires = stream_capability(self.server.stream_capability_key, "events")
            self._json({"event_token": events, "media_expires_at": expires, "server_time": time.time()})
            return
        if parsed.path == "/auth/file":
            self._issue_file_capability(parsed.query)
            return
        if parsed.path.startswith("/api/v1/"):
            response = dispatch_library_request(
                self.api_context.settings,
                "GET",
                parsed.path,
            )
            if response is not None:
                status, payload = response
                if (status == 200 and parsed.path == "/api/v1/publish-attempts"
                        and isinstance(payload, dict)):
                    # Authenticated attempt lists can render native download anchors immediately.
                    # Scope credentials to the one actual package file per saved job, not the job tree.
                    items = payload.get("items", [])
                    grants = []
                    seen = set()
                    for item in items:
                        name = item.get("job_name") if isinstance(item, dict) else None
                        if not isinstance(name, str) or name in seen:
                            continue
                        seen.add(name)
                        job_dir = safe_job_dir(self.api_context.settings.jobs_dir, name)
                        if job_dir is None or load_job(job_dir / "job.json") is None or not regular_file(job_dir / "publish_package.json"):
                            continue
                        token, expires = stream_capability(self.server.stream_capability_key, file_capability_scope(name, "publish_package.json"))
                        grants.append({"job": name, "file": "publish_package.json", "access_token": token, "access_expires_at": expires})
                    payload["file_access"] = grants
                self._json(payload, status=status)
                return
        if not self._dispatch_core_route("GET", parsed.path, parsed.query):
            self._json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/auth/launch":
            self._redeem_launch_ticket()
            return
        if not self._require_authorization("POST", parsed):
            return
        if parsed.path.startswith("/api/v1/"):
            payload = self._read_json()
            if payload is None:
                return
            with self._library_request_guard("POST", unquote(parsed.path)) as refusal:
                response = refusal or dispatch_library_request(
                    self.api_context.settings,
                    "POST",
                    parsed.path,
                    payload,
                )
            if response is not None:
                status, body = response
                self._json(body, status=status)
                return
        if not self._dispatch_core_route("POST", parsed.path, parsed.query):
            self._json({"error": "not found"}, status=404)

    def _redeem_launch_ticket(self) -> None:
        # Only a direct loopback desktop browser may exchange a one-use launch code.
        if not self._local_diagnostics_request():
            return
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}:
            self._json({"error": "launch refused"}, status=403)
            return
        candidates = self.headers.get_all("Authorization", [])
        if len(candidates) != 1 or not candidates[0].startswith("Launch "):
            self._json({"error": "launch code required"}, status=401)
            return
        candidate = candidates[0][7:]
        if not candidate.isascii() or not self.server.redeem_launch_ticket(candidate):
            self._json({"error": "launch code invalid or expired"}, status=401)
            return
        self._json({"session_token": self.server.session_token})

    def _library_request_guard(self, _method: str, _path: str) -> Any:
        """A context around one /api/v1/ request that yields None, or a (status, body) refusal sent instead of the
        request. Nothing here; the job routes guard the queue actions that start work on a job (JobRoutes)."""
        return contextlib.nullcontext(None)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._require_allowed_origin():
            return
        parsed = urlparse(self.path)
        if not self._require_authorization("DELETE", parsed):
            return
        if parsed.path.startswith("/api/v1/"):
            response = dispatch_library_request(
                self.api_context.settings,
                "DELETE",
                parsed.path,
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
        try:
            loopback_host = is_loopback_api_host(urlparse(f"http://{host}").hostname or "")
        except ValueError:
            loopback_host = False
        forwarded = any(self.headers.get_all(header, []) for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP", "X-Forwarded-Host", "X-Forwarded-Proto"))
        if (not local or not loopback_host or forwarded or (origin is not None and origin.lower() not in {f"http://{host}", f"https://{host}"})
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
        payload = health_response(self.api_context.settings)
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
        settings = self.api_context.settings
        try:
            checked_local_directory(settings.input_recordings_dir, allow_missing=True)
        except (OSError, ValueError):
            issue = configured_root_health(settings.input_recordings_dir, "INPUT_RECORDINGS_DIR")
            self._json({"error": {"code": issue["code"], "message": issue["message"]}}, status=409)
            return
        self._json(recording_files(settings))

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

    def _job_root_available(self) -> bool:
        settings = self.api_context.settings
        try:
            checked_local_directory(settings.jobs_dir, allow_missing=True)
            return True
        except (OSError, ValueError):
            issue = configured_root_health(settings.jobs_dir, "JOBS_DIR")
            self._json({"error": {"code": issue["code"], "message": issue["message"]}}, status=409)
            return False

    def _route_publish_packages(self, _matched: RouteMatch, _query: str) -> None:
        if self._job_root_available():
            self._json(publish_package_queue(self.api_context.settings))

    def _route_events(self, _matched: RouteMatch, query: str) -> None:
        if self._job_root_available():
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
            self.send_header("Cache-Control", "no-store")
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
                deadline = getattr(self, "_read_capability_expires_at", None)
                remaining = deadline - time.time() if deadline is not None else 15.0
                if remaining <= 0:
                    return
                events = wait_for_events(last_id, timeout_seconds=min(15.0, remaining))
                if deadline is not None and time.time() >= deadline:
                    return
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
        settings = self.api_context.settings
        if valid_job_name(job_name):
            try:
                checked_local_directory(settings.jobs_dir, allow_missing=True)
            except (OSError, ValueError):
                issue = configured_root_health(settings.jobs_dir, "JOBS_DIR")
                self._json({"error": {"code": issue["code"], "message": issue["message"]}}, status=409)
                return None
        job_dir = safe_job_dir(settings.jobs_dir, job_name)
        if job_dir is None:
            self._json({"error": "invalid job"}, status=400)
            return None
        return job_dir

    def _safe_job_file(self, job_name: str, filename: str) -> Path | None:
        """Only a regular, no-follow file belonging to an actual saved job."""
        if not valid_relative_file_path(filename):
            self._json({"error": "invalid file"}, status=400)
            return None
        job_dir = self._safe_job_dir(job_name)
        if job_dir is None:
            return None
        if load_job(job_dir / "job.json") is None:
            self._json({"error": "job not found"}, status=404)
            return None
        try:
            path = checked_descendant(job_dir, tuple(filename.split("/")))
        except FileNotFoundError:
            self._json({"error": "file not found"}, status=404)
            return None
        except (OSError, RuntimeError, ValueError):
            self._json({"error": "invalid file"}, status=400)
            return None
        if not regular_file(path):
            self._json({"error": "file not found"}, status=404)
            return None
        if path.name.casefold() == "webhook_plan.json" and not public_webhook_plan(path):
            self._json({"error": "legacy webhook plan must be regenerated before download"}, status=404)
            return None
        return path

    def _send_job_file(self, job_name: str, filename: str, query: str = "") -> None:
        path = self._safe_job_file(job_name, filename)
        if path is None:
            return
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        inline = content_type.startswith(("audio/", "video/")) or content_type in {
            "image/jpeg", "image/png", "image/webp", "image/gif", "text/plain", "application/json",
        }
        self._send_file(path, content_type, attachment=("download=1" in query or not inline), cache_control="no-store")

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
        if not valid_relative_file_path(raw_path):
            self._json({"error": "invalid static path"}, status=400)
            return
        try:
            web_root = self.api_context.settings.root / "web"
            nofollow_stat(web_root)
            path = checked_descendant(web_root, tuple(raw_path.split("/")))
        except FileNotFoundError:
            self._json({"error": "not found"}, status=404)
            return
        except (OSError, RuntimeError, ValueError):
            self._json({"error": "invalid static path"}, status=400)
            return
        if not regular_file(path):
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
            original = path.name
            safe_ascii = "".join(char if 32 <= ord(char) < 127 and char not in {'"', "\\"} else "_" for char in original)
            disposition = f'attachment; filename="{safe_ascii}"'
            if safe_ascii != original:
                disposition += f"; filename*=UTF-8''{quote(original, safe='')}"
            self.send_header("Content-Disposition", disposition)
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
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self) -> None:
        origin = self.api_context.cors_origin(self.headers.get("Origin"))
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Range")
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
        if len(self.headers.get_all("Origin", [])) <= 1 and self.api_context.origin_is_allowed(self.headers.get("Origin")):
            return True
        self._json({"error": "origin not allowed"}, status=403)
        return False


    def _require_authorization(self, method: str, parsed: Any) -> bool:
        # Public assets contain the installed UI only, never task/config state. Every data or state-changing route
        # is checked before dispatch, filesystem lookup, body parsing, queue work or provider calls.
        self._read_capability_expires_at = None
        matched = CORE_ROUTER.resolve(method, parsed.path)
        endpoint = matched.endpoint if matched else None
        if method == "GET" and endpoint == "root":
            return True
        if method == "GET" and endpoint == "static_file":
            asset = matched.params["asset_path"]
            if asset.startswith(("js/", "css/", "fonts/")) and Path(asset).suffix.lower() in {
                ".js", ".css", ".woff", ".woff2", ".ttf", ".otf",
            }:
                return True
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            self._json({"error": "cross-site request not allowed"}, status=403)
            return False
        authorization = self.headers.get_all("Authorization", [])
        if bearer_matches(self.server.session_token, authorization):
            return True
        # HTML media and native downloads / EventSource cannot set an Authorization header. Only these
        # read-only endpoints accept the separately generated capability; never the admin bearer in a URL.
        if not authorization and method == "GET" and endpoint in {"job_file", "events"}:
            try:
                params = parse_qs(parsed.query, max_num_fields=16)
            except ValueError:
                params = {}
            candidates = params.get("media_token", [])
            scope = (file_capability_scope(matched.params["job_name"], matched.params["filename"])
                     if endpoint == "job_file" else "events")
            if len(candidates) == 1 and stream_capability_matches(self.server.stream_capability_key, scope, candidates[0]):
                self._read_capability_expires_at = int(candidates[0].split("_", 1)[0])
                return True
        self.close_connection = True
        self._json({"error": "local session authentication required"}, status=401)
        return False


    def _issue_file_capability(self, query: str) -> None:
        try:
            params = parse_qs(query, max_num_fields=2, strict_parsing=True)
            if set(params) != {"job", "file"} or len(params["job"]) != 1 or len(params["file"]) != 1:
                raise ValueError
            job_name, filename = params["job"][0], params["file"][0]
        except ValueError:
            self._json({"error": "invalid file capability request"}, status=400)
            return
        if self._safe_job_file(job_name, filename) is None:
            return
        token, expires = stream_capability(self.server.stream_capability_key, file_capability_scope(job_name, filename))
        self._json({"media_token": token, "media_expires_at": expires, "server_time": time.time()})

    def _add_file_capabilities(self, job_name: str, files: list[dict[str, Any]]) -> None:
        # Only a bearer-authenticated JSON client may receive file capabilities. An event token holder
        # must never obtain access to the entire job tree merely from an SSE hello.
        if not bearer_matches(self.server.session_token, self.headers.get_all("Authorization", [])):
            return
        for file in files:
            name = file.get("name")
            if isinstance(name, str) and valid_relative_file_path(name):
                token, expires = stream_capability(self.server.stream_capability_key, file_capability_scope(job_name, name))
                file["access_token"] = token
                file["access_expires_at"] = expires
