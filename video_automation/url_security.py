from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class ProviderTransportError(OSError):
    """A provider request was refused before following an unsafe redirect."""


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_http_url(url: str) -> str:
    """Require HTTPS for remote providers; permit HTTP for local providers."""
    value = str(url or "").strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("provider URL must use HTTPS or HTTP on loopback with a valid host") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
        or "\\" in value
        or port == 0
        or (parsed.scheme == "http" and not is_loopback_host(parsed.hostname))
    ):
        raise ValueError("provider URL must use HTTPS or HTTP on loopback with a valid host")
    return value


def provider_origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(require_http_url(url))
    return parsed.scheme, parsed.hostname or "", parsed.port or (443 if parsed.scheme == "https" else 80)


class SameOriginRedirectHandler(HTTPRedirectHandler):
    """Do not copy provider credentials or request context to a different origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            allowed = provider_origin(req.full_url) == provider_origin(newurl)
        except ValueError:
            allowed = False
        if not allowed:
            # Close the original response, which urllib would otherwise leave
            # open when redirect_request raises. Never include the target URL.
            if fp is not None:
                fp.close()
            raise ProviderTransportError("Provider redirect blocked: destination must remain on the same secure origin.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_provider_url(request: Request, *, timeout: float):
    """Open a validated provider request with same-origin redirects only."""
    url = require_http_url(request.full_url)
    if urlsplit(url).scheme == "http":
        # An HTTP loopback exception must not send credentials to an environment
        # HTTP proxy when NO_PROXY was omitted.
        opener = build_opener(ProxyHandler({}), SameOriginRedirectHandler())
    else:
        opener = build_opener(SameOriginRedirectHandler())
    return opener.open(request, timeout=timeout)
