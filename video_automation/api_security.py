from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlsplit


class UnsafeAPIBindingError(RuntimeError):
    """Raised when the API would be exposed without an explicit opt-in."""


def is_loopback_api_host(host: str) -> bool:
    value = str(host or "").strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    normalized = value.rstrip(".").lower()
    if normalized == "localhost":
        return True
    if not normalized:
        return False
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def allowed_request_host(
    host_headers: list[str],
    *,
    bound_host: str,
    bound_port: int,
    allow_remote: bool,
    allowed_origins: tuple[str, ...],
) -> bool:
    """Reject browser DNS rebinding before any API or static route is served."""
    if len(host_headers) != 1:
        return False
    raw = host_headers[0]
    if not raw or raw != raw.strip() or any(char in raw for char in "/?#@\\, \t\r\n"):
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if not hostname or parsed.path or parsed.query or parsed.fragment:
        return False
    if ":" in hostname and not raw.startswith("["):
        return False
    normalized_host = hostname.rstrip(".").lower()
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if bound_host and (is_loopback_api_host(bound_host) or allow_remote) and bound_host not in {"0.0.0.0", "::", "[::]"}:
        local_hosts.add(bound_host.strip("[]").rstrip(".").lower())
    if normalized_host in local_hosts and (port or 80) == bound_port:
        return True
    for origin in allowed_origins:
        try:
            configured = urlsplit(origin)
            configured_port = configured.port or (443 if configured.scheme == "https" else 80)
        except ValueError:
            continue
        if configured.hostname and (configured.scheme == "https" or (configured.scheme == "http" and is_loopback_api_host(configured.hostname))):
            requested_port = port or (443 if configured.scheme == "https" else 80)
            if (normalized_host, requested_port) == (configured.hostname.rstrip(".").lower(), configured_port):
                return True
    return False


def api_binding_status(host: str, allow_remote: bool) -> dict[str, Any]:
    remote_binding = not is_loopback_api_host(host)
    allowed = not remote_binding or bool(allow_remote)
    warning_code = ""
    message = ""
    if remote_binding and allowed:
        warning_code = "remote_api_exposed"
        message = (
            "The API is listening beyond loopback. Protect it with a firewall and "
            "authenticated HTTPS reverse proxy; private app session tokens are also required. API_ALLOW_REMOTE alone is not authentication."
        )
    elif remote_binding:
        warning_code = "remote_api_blocked"
        message = (
            "Non-loopback API binding is blocked. Keep API_HOST=127.0.0.1 or set "
            "API_ALLOW_REMOTE=true only after adding network access controls."
        )
    return {
        "host": str(host or ""),
        "remote_binding": remote_binding,
        "allow_remote": bool(allow_remote),
        "allowed": allowed,
        "warning_code": warning_code,
        "message": message,
    }


def require_safe_api_binding(settings: Any) -> dict[str, Any]:
    status = api_binding_status(
        str(getattr(settings, "api_host", "")),
        bool(getattr(settings, "api_allow_remote", False)),
    )
    if not status["allowed"]:
        raise UnsafeAPIBindingError(str(status["message"]))
    return status


SESSION_TOKEN_ENV = "VIDEO_AUTOMATION_API_TOKEN"
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def new_session_token() -> str:
    """A 256-bit session secret; optional explicit OS-process configuration for trusted API/MCP clients."""
    configured = os.environ.get(SESSION_TOKEN_ENV)
    if configured is not None:
        if not _TOKEN_PATTERN.fullmatch(configured):
            raise UnsafeAPIBindingError(f"{SESSION_TOKEN_ENV} must be a securely random 43–128 character URL-safe token.")
        return configured
    return secrets.token_urlsafe(32)


def secure_token_matches(expected: str, candidate: str) -> bool:
    return bool(_TOKEN_PATTERN.fullmatch(candidate) and hmac.compare_digest(expected, candidate))


def bearer_matches(expected: str, headers: list[str]) -> bool:
    if len(headers) != 1:
        return False
    scheme, separator, candidate = headers[0].partition(" ")
    return bool(separator and scheme.lower() == "bearer" and secure_token_matches(expected, candidate))


def browser_launch_url(base: str, token: str, route: str = "/#/") -> str:
    # The secret starts in a URL fragment, never in an HTTP request URL or a referrer.
    return base.rstrip("/") + "/#" + urlencode({"auth": token, "next": route})


MEDIA_CAPABILITY_TTL_SECONDS = 30 * 60


def stream_capability(key: bytes, scope: str, *, now: int | None = None) -> tuple[str, int]:
    expires = (int(time.time()) if now is None else now) + MEDIA_CAPABILITY_TTL_SECONDS
    signature = hmac.digest(key, f"{scope}:{expires}".encode("ascii"), "sha256")
    return f"{expires}_{base64.urlsafe_b64encode(signature).decode('ascii').rstrip('=')}", expires


def stream_capability_matches(key: bytes, scope: str, candidate: str, *, now: int | None = None) -> bool:
    if not _TOKEN_PATTERN.fullmatch(candidate):
        return False
    expiry_text, separator, signature = candidate.partition("_")
    if not separator or not expiry_text.isascii() or not expiry_text.isdecimal() or len(expiry_text) > 12:
        return False
    expires = int(expiry_text)
    current = int(time.time()) if now is None else now
    if not current < expires <= current + MEDIA_CAPABILITY_TTL_SECONDS:
        return False
    expected = base64.urlsafe_b64encode(hmac.digest(key, f"{scope}:{expires}".encode("ascii"), "sha256")).decode("ascii").rstrip("=")
    return hmac.compare_digest(expected, signature)


def file_capability_scope(job_name: str, filename: str) -> str:
    # Canonical, unambiguous scope for the exact decoded job and file route. JSON escapes Unicode.
    return "job-file:" + json.dumps([job_name, filename], ensure_ascii=True, separators=(",", ":"))
