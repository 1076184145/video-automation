from __future__ import annotations

import threading
from dataclasses import replace
from urllib.parse import urlparse

from .api_security import is_loopback_api_host
from .config import Settings
from .library_api import queue_repository_for
from .task_queue import QueueRepository


class APIContext:
    """Thread-safe mutable state shared by otherwise stateless HTTP handlers."""

    def __init__(self, settings: Settings):
        self._lock = threading.RLock()
        self._settings = settings
        self._allowed_origins = allowed_api_origins(settings)
        self.queue_repository: QueueRepository = queue_repository_for(settings)

    @property
    def settings(self) -> Settings:
        with self._lock:
            return self._settings

    def set_bound_port(self, port: int) -> None:
        with self._lock:
            self._settings = replace(self._settings, api_port=port)
            self._allowed_origins = allowed_api_origins(self._settings)

    def replace_settings(self, settings: Settings) -> None:
        with self._lock:
            # A live socket and its browser trust policy do not change on a settings reload.
            bound = self._settings
            self._settings = replace(settings, api_host=bound.api_host, api_port=bound.api_port,
                                     api_allow_remote=bound.api_allow_remote, api_allowed_origins=bound.api_allowed_origins)

    def origin_is_allowed(self, origin: str | None) -> bool:
        normalized = normalize_origin(origin)
        if normalized is None:
            return True
        with self._lock:
            return normalized in self._allowed_origins

    def cors_origin(self, origin: str | None) -> str | None:
        normalized = normalize_origin(origin)
        if not normalized:
            return None
        with self._lock:
            return normalized if normalized in self._allowed_origins else None


def normalize_origin(origin: str | None) -> str | None:
    if origin is None:
        return None
    value = origin.strip().rstrip("/")
    if not value:
        return ""
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.path or parsed.params or parsed.query or parsed.fragment):
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    authority = host if port is None or port == default_port else f"{host}:{port}"
    return f"{scheme}://{authority}"


def allowed_api_origins(settings: Settings) -> set[str]:
    origins = default_api_origins(settings)
    for raw_origin in settings.api_allowed_origins:
        origin = normalize_origin(raw_origin)
        if origin and (origin.startswith("https://") or is_loopback_api_host(urlparse(origin).hostname or "")):
            origins.add(origin)
    return origins


def default_api_origins(settings: Settings) -> set[str]:
    port = settings.api_port
    origins = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    }
    host = settings.api_host.strip()
    if host and is_loopback_api_host(host):
        origin_host = host
        if ":" in origin_host and not origin_host.startswith("["):
            origin_host = f"[{origin_host}]"
        origins.add(f"http://{origin_host.lower()}:{port}")
    return origins
