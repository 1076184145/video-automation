from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..credentials import CredentialStore
from ..provider_errors import (
    ProviderRequestError,
    provider_http_error,
    provider_network_error,
    read_provider_error,
    MAX_TEXT_PROVIDER_RESPONSE_BYTES,
)


from ..url_security import provider_origin


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _origin(url: str) -> tuple[str, str, int]:
    return provider_origin(url)


class _PinnedUploadConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self) -> None:
        sock = socket.create_connection((self.address, self.port), self.timeout, self.source_address)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class BilibiliHttpTransport:
    """Configurable transport for an approved Bilibili Open Platform app or sandbox."""

    REQUIRED_ENDPOINTS = {"validate", "create_upload", "complete_upload", "publish", "query"}

    def __init__(
        self,
        base_url: str,
        endpoints: dict[str, str],
        *,
        request=None,
        resolve=None,
        timeout: float = 30.0,
    ):
        self.base_url = str(base_url or "").rstrip("/") + "/"
        self.endpoints = {key: str(value) for key, value in endpoints.items() if value}
        missing = sorted(self.REQUIRED_ENDPOINTS - self.endpoints.keys())
        if not self.base_url.strip("/") or missing:
            raise ValueError(f"Bilibili transport configuration is incomplete: {', '.join(missing)}")
        self.base_origin = _origin(self.base_url)
        self._default_request = request is None
        self.request = request or self._request_json
        self.resolve = resolve or socket.getaddrinfo
        handlers = [ProxyHandler({}), _NoRedirectHandler] if self.base_origin[0] == "http" else [_NoRedirectHandler]
        self.opener = build_opener(*handlers)
        self.timeout = max(1.0, float(timeout))

    def validate(self, token: str, client_id: str) -> dict[str, Any]:
        return self._call("POST", self.endpoints["validate"], token, {"client_id": client_id})

    def create_upload(
        self,
        token: str,
        metadata: dict[str, Any],
        total_bytes: int,
        previous_url: str | None = None,
    ) -> dict[str, Any]:
        if previous_url:
            return {"upload_url": previous_url, "upload_id": metadata.get("upload_id")}
        return self._call(
            "POST",
            self.endpoints["create_upload"],
            token,
            {"total_bytes": int(total_bytes), "metadata": metadata},
        )

    def upload_chunk(
        self,
        token: str,
        session: dict[str, Any],
        chunk: bytes,
        offset: int,
        total_bytes: int,
    ) -> int:
        raw_upload_url = str(session.get("upload_url") or "")
        if not raw_upload_url:
            raise RuntimeError("Bilibili upload URL is missing")
        upload_url = urljoin(self.base_url, raw_upload_url)
        try:
            upload_origin = _origin(upload_url)
        except ValueError as exc:
            raise RuntimeError("Bilibili upload URL must be HTTP(S)") from exc
        same_origin = self.base_origin == upload_origin
        addresses = self._validate_public_upload_url(upload_url) if not same_origin else []
        headers = self._headers(token, include_authorization=same_origin)
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Range"] = f"bytes {offset}-{offset + len(chunk) - 1}/{total_bytes}"
        if addresses and self._default_request:
            result = self._request_pinned_upload(upload_url, headers, bytes(chunk), addresses[0])
        else:
            result = self.request("PUT", upload_url, headers, bytes(chunk))
        return int(result.get("next_offset", offset + len(chunk)))

    def complete_upload(self, token: str, session: dict[str, Any]) -> dict[str, Any]:
        return self._call(
            "POST",
            self.endpoints["complete_upload"],
            token,
            {"upload_id": session.get("upload_id"), "upload_url": session.get("upload_url")},
        )

    def publish(
        self, token: str, video_id: str, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        return self._call(
            "POST",
            self.endpoints["publish"],
            token,
            {"video_id": video_id, "metadata": metadata},
        )

    def query(self, token: str, remote_id: str) -> dict[str, Any]:
        path = self.endpoints["query"].format(remote_id=quote(remote_id, safe=""))
        return self._call("GET", path, token, None)

    def _call(
        self, method: str, path: str, token: str, payload: dict[str, Any] | None
    ) -> dict[str, Any]:
        url = path if path.startswith(("http://", "https://")) else urljoin(self.base_url, path.lstrip("/"))
        try:
            endpoint_origin = _origin(url)
        except ValueError as exc:
            raise RuntimeError("Bilibili endpoint must be HTTP(S)") from exc
        if endpoint_origin != self.base_origin:
            raise RuntimeError("Bilibili control endpoint must remain on the configured origin")
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.request(method, url, self._headers(token), body)

    def _validate_public_upload_url(self, url: str) -> list[str]:
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise RuntimeError("cross-origin Bilibili upload URL must use HTTPS")
        try:
            addresses = self.resolve(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise RuntimeError("Bilibili upload URL could not be resolved") from exc
        if not addresses:
            raise RuntimeError("Bilibili upload URL could not be resolved")
        valid = []
        for *_, sockaddr in addresses:
            try:
                address = ipaddress.ip_address(sockaddr[0])
            except ValueError as exc:
                raise RuntimeError("Bilibili upload URL returned an invalid address") from exc
            if not address.is_global or address.is_multicast or address.is_reserved or address.is_unspecified:
                raise RuntimeError("cross-origin Bilibili upload URL must resolve to a public address")
            valid.append(str(address))
        return valid

    @staticmethod
    def _headers(token: str, *, include_authorization: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        }
        if include_authorization:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @staticmethod
    def _parse_response(raw: bytes) -> dict[str, Any]:
        if len(raw) > MAX_TEXT_PROVIDER_RESPONSE_BYTES:
            raise ProviderRequestError("Bilibili", "API request", "response_invalid", "API response exceeds 2 MiB.")
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, RecursionError):
            raise ProviderRequestError(
                "Bilibili", "API request", "response_invalid", "The API returned invalid JSON."
            ) from None
        if not isinstance(payload, dict):
            raise ProviderRequestError(
                "Bilibili", "API request", "response_invalid", "The API returned an invalid response."
            )
        return payload

    def _request_json(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> dict[str, Any]:
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_TEXT_PROVIDER_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise provider_http_error(
                "Bilibili", "API request", exc.code, read_provider_error(exc), classify_model_errors=False,
            ) from None
        except (URLError, OSError) as exc:
            raise provider_network_error("Bilibili", "API request", exc) from None
        return self._parse_response(raw)

    def _request_pinned_upload(self, url: str, headers: dict[str, str], body: bytes, address: str) -> dict[str, Any]:
        # CDN URLs are provider-returned, not trusted startup configuration.
        # Connect to the already validated numeric IP and retain original TLS
        # hostname verification/SNI, without a second DNS lookup or proxy.
        parsed = urlsplit(url)
        connection = _PinnedUploadConnection(parsed.hostname or "", parsed.port or 443, address, self.timeout)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        try:
            connection.request("PUT", target, body=body, headers=headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                # No redirects; error text is only transiently classified.
                detail = response.read(8192).decode("utf-8", errors="replace")
                raise provider_http_error("Bilibili", "upload", response.status, detail, classify_model_errors=False)
            return self._parse_response(response.read(MAX_TEXT_PROVIDER_RESPONSE_BYTES + 1))
        except (OSError, http.client.HTTPException) as exc:
            raise provider_network_error("Bilibili", "upload", exc) from None
        finally:
            connection.close()


# Which attempt of which job it is concerns only this app.
_LOCAL_KEYS = frozenset({"job_id", "provider"})
# Fields that name a file of this computer, written without "_" and capitals. The platform needs no more than its name.
# A "path" is one as well, except of a cover: that can be an address on the platform, like "/covers/a.jpg".
_FILE_FIELDS = frozenset({
    "file", "files", "filename", "filenames", "filepath", "filepaths", "localfile", "localfiles", "localpath", "localpaths",
    "sourcefile", "sourcepath", "subtitlefile", "subtitlepath", "video", "videos", "videofile", "videofiles", "videopath",
})
_OTHER_FIELDS = re.compile("url|uri|link|cover|title|desc|tag")  # among the details of a file

# A folder in a text: a name without, or with spaces. A file name with more text behind it is none.
_WORD, _WORDS = (rf"(?:(?!\.\w{{2,5}}[\s,;，。；、])[^{space}\\/:*?\"<>|])+" for space in (r"\s", r"\r\n"))
_FILE = (
    r"[^\\/:*?\"<>|\r\n]*?\.(?i:mp4|mov|mkv|avi|flv|webm|m4v|mp3|wav|m4a|aac|srt|ass|vtt|jpe?g|png|webp|gif|psd|json|txt|md|"
    r"docx?|xlsx?|pdf|zip|prproj)(?!\w)"
)
_WEB_ADDRESS = (
    r"(?:(?<![A-Za-z0-9+.-])(?!(?i:file):)[A-Za-z][A-Za-z0-9+.-]+:|(?<![A-Za-z0-9:/]))//"
    r"(?:(?![A-Za-z]:\\|\\\\)[^\s\"'<>，。；！？、）」』】》])+"
)
# The folders of a path that cannot be anything else. What follows them, the name of the file, stays.
_PRIVATE_FOLDERS = "|".join((
    rf"(?i:file):/+(?:[A-Za-z]:/+)?(?:{_WORDS}[\\/]+)*",
    # C:\folder\file and \\server\folder\file
    rf"(?:\\\\[?.]\\)?(?<![A-Za-z0-9])[A-Za-z]:\\+(?:(?:{_WORDS}\\+|{_WORD}/+)+|(?={_FILE}))",
    rf"(?<![A-Za-z0-9:\\])\\\\(?:[?.]\\UNC\\)?{_WORD}\\+(?:{_WORDS}\\+)*",
    # C:/folder/file.mp4, C:/folder/folder/file or C:/Users/name/file, but not A:/B
    rf"(?<![A-Za-z0-9_/\\.~-])[A-Za-z]:/+(?:(?:{_WORDS}/+|{_WORD}\\+)+(?={_FILE})"
    rf"|(?=(?i:users)/|(?:[^\s\\/:*?\"<>|]{{2,}}/+){{2}}|{_WORD}/+[^\s\\/:*?\"<>|]+\.[A-Za-z]\w)(?:{_WORD}[\\/]+)+)",
    # Where macOS and Linux keep the files of people. Folders of a website can have the same names, so one more has to follow.
    rf"(?<![A-Za-z0-9_:/.~\\-])/(?:(?:home|Users|root|mnt|Volumes|tmp|var|private|opt|srv|run)/+|media/+{_WORD}/+)"
    rf"(?:(?:{_WORDS}/+)+(?={_FILE})|(?:{_WORD}/+)+)",
))


def _outbound_metadata(payload: dict[str, Any], video_path: Path) -> dict[str, Any]:
    """What the platform is told about the video: the details the attempt was made with, and nothing about this computer.

    The attempt itself keeps the full path of the video, to read it and to resume. A field for a file tells the name of the
    file, and a text loses the folders of a path that is unmistakably one of this computer or of the video. Web addresses
    and everything else go out as they were given.
    """
    private = _PRIVATE_FOLDERS
    if len(video_path.parts) > 3:  # known, wherever the jobs are kept
        private = rf"(?<![A-Za-z0-9_:/.~\\-])(?i:{re.escape(video_path.parent.as_posix())})/+|{private}"
        # A sibling-job cover may live under an owner-selected jobs root such
        # as /workspace or /data, not a conventional home/tmp directory.
        # Restrict this rule to the known root and file suffix; unrelated web
        # paths and ordinary slash-separated descriptions remain unchanged.
        jobs_root = re.escape(video_path.parent.parent.as_posix())
        private = rf"(?<![A-Za-z0-9_:/.~\\-])(?i:{jobs_root})/+(?:{_WORDS}/+)*(?={_FILE})|{private}"
    pattern = re.compile(rf"(?P<web>{_WEB_ADDRESS})|{private}")

    def text(value: str) -> str:
        return pattern.sub(lambda found: found["web"] or "", value)

    def cleaned(value: Any, field: str = "", kind: str = "") -> Any:
        """``kind`` is "file" in a field for files, and "detail" where a path is one only if it ends in a file name."""
        if isinstance(value, str):
            name = _file_name(value) if kind else None
            return name if name and (kind == "file" or "." in name) else text(value)
        if isinstance(value, list):
            return [cleaned(item, field, kind) for item in value]
        if not isinstance(value, dict):
            return value
        names = {key: cleaned(key, field, kind and "detail") for key in value}
        used = {key for key, name in names.items() if name == key}
        result = {}
        for key, item in value.items():
            name, number = names[key], 1
            while name != key and name in used:  # two files of the same name: neither is left out
                number += 1
                name = f"{names[key]} ({number})"
            used.add(name)
            plain = re.sub(r"[^a-z]", "", key.lower())
            detail = (kind and not _OTHER_FIELDS.search(plain)) or (plain in {"path", "paths"} and "cover" not in field)
            result[name] = cleaned(item, f"{field}.{plain}", "file" if plain in _FILE_FIELDS else "detail" if detail else "")
        return result

    sent = cleaned({key: value for key, value in payload.items() if key not in _LOCAL_KEYS})
    return {**sent, "video_path": video_path.name} if "video_path" in sent else sent


def _file_name(value: str) -> str | None:
    """The name at the end of an absolute path of a computer; None for anything else, like a web address."""
    if re.match(r"/(?!/)|~[^\\/]*/", value):
        parts = value.split("/")
    elif re.match(r"(?i)file:|[a-z]:[\\/]|\\|~[^\\/]*\\|//[^\s./]+/", value):  # //server/folder has no dot like //example.com
        parts = re.split(r"[\\/]", value)
    else:
        return None
    return next((part for part in reversed(parts) if part), None)


def _changed_since_attempt(video_path: Path, attempt: dict[str, Any]) -> bool:
    """True if the video is not the file the attempt was created for: another size than it recorded, or written later.

    created_at has whole seconds, so a file written in the second the attempt was created counts as older.
    """
    stat = video_path.stat()
    recorded = int(attempt.get("total_bytes") or 0)
    if recorded and stat.st_size != recorded:
        return True
    created = str(attempt.get("created_at") or "")
    if not created:
        return False
    try:
        return stat.st_mtime >= datetime.fromisoformat(created).timestamp() + 1
    except ValueError:
        return True


class BilibiliProvider:
    """Bilibili connector with resumable chunk upload and injected official transport."""

    def __init__(self, credentials: CredentialStore, transport: Any, *, chunk_size: int = 4 * 1024 * 1024):
        self.credentials = credentials
        self.transport = transport
        self.chunk_size = max(1, int(chunk_size))

    def validate(self, attempt: dict[str, Any]) -> dict[str, Any]:
        credential = self._credential(attempt)
        result = self.transport.validate(
            credential["access_token"], credential["client_id"]
        )
        if not result or not result.get("can_publish", False):
            raise PermissionError("Bilibili publish permission is unavailable")
        return result

    def upload(self, attempt: dict[str, Any], progress) -> dict[str, Any]:
        credential = self._credential(attempt)
        token = credential["access_token"]
        payload = attempt.get("payload") if isinstance(attempt.get("payload"), dict) else {}
        video_path = Path(str(payload.get("video_path") or ""))
        if not video_path.is_file():
            raise RuntimeError("publish video file is missing")
        total_bytes = video_path.stat().st_size
        resuming = bool(int(attempt.get("uploaded_bytes") or 0) or attempt.get("upload_url"))
        if resuming and _changed_since_attempt(video_path, attempt):
            # The bytes already sent belong to another file: going on would join two videos.
            raise RuntimeError(
                f"{video_path.name} changed after this publish attempt was created, so its partial upload "
                "cannot be resumed. Start a new publish attempt."
            )
        offset = min(max(0, int(attempt.get("uploaded_bytes") or 0)), total_bytes)
        metadata = _outbound_metadata(payload, video_path)
        session = self.transport.create_upload(
            token,
            metadata,
            total_bytes,
            previous_url=attempt.get("upload_url"),
        )
        upload_url = session.get("upload_url")
        with video_path.open("rb") as handle:
            handle.seek(offset)
            while offset < total_bytes:
                chunk = handle.read(min(self.chunk_size, total_bytes - offset))
                if not chunk:
                    raise RuntimeError("video upload ended before the expected size")
                next_offset = int(
                    self.transport.upload_chunk(
                        token, session, chunk, offset, total_bytes
                    )
                )
                if next_offset <= offset or next_offset > total_bytes:
                    raise RuntimeError("Bilibili upload returned an invalid offset")
                offset = next_offset
                progress(offset, upload_url)
        completed = self.transport.complete_upload(token, session)
        video_id = completed.get("video_id")
        if not video_id:
            raise RuntimeError("Bilibili upload did not return a video id")
        return self.transport.publish(token, video_id, metadata)

    def query(self, attempt: dict[str, Any]) -> dict[str, Any]:
        credential = self._credential(attempt)
        remote_id = str(attempt.get("remote_id") or "").strip()
        if not remote_id:
            raise RuntimeError("Bilibili remote id is missing")
        return self.transport.query(credential["access_token"], remote_id)

    def _credential(self, attempt: dict[str, Any]) -> dict[str, str]:
        reference = str(attempt.get("credential_ref") or "").strip()
        if not reference:
            raise PermissionError("Bilibili authorization is not configured")
        raw = self.credentials.get(reference)
        if not raw:
            raise PermissionError("Bilibili authorization is not configured")
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise PermissionError("Bilibili authorization is invalid") from exc
        token = str(payload.get("access_token") or "").strip()
        client_id = str(payload.get("client_id") or "").strip()
        if not token or not client_id:
            raise PermissionError("Bilibili authorization is incomplete")
        return {"access_token": token, "client_id": client_id}
