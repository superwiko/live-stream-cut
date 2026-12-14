"""Local-only HTTP & WebSocket request security guards (DNS rebinding / CSRF / CSWSH)."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import WebSocket
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger("security")

ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "127.0.0.1",
        "localhost",
        "::1",
        "testserver",
        "test",
    }
)

ALLOWED_ORIGIN_HOSTS: frozenset[str] = frozenset(
    {
        "127.0.0.1",
        "localhost",
        "::1",
    }
)

_FORBIDDEN_HOST_CHARS = frozenset({" ", "\t", "\r", "\n", "/", "\\", "@", "?", "#"})


def extract_host_hostname(host_header: str | None) -> str | None:
    """Extract normalized lowercase hostname (without port) from an HTTP ``Host`` header."""
    if host_header is None:
        return None
    raw = host_header.strip()
    if not raw or any(ch in _FORBIDDEN_HOST_CHARS for ch in raw):
        return None

    if raw.startswith("["):
        end_idx = raw.find("]")
        if end_idx <= 1:
            return None
        hostname = raw[1:end_idx]
        remainder = raw[end_idx + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                return None
            port_str = remainder[1:]
            if not port_str.isascii() or not port_str.isdigit():
                return None
        return hostname.lower()

    if ":" in raw:
        parts = raw.split(":")
        if len(parts) != 2:
            return None
        hostname, port_str = parts
        if not hostname or not port_str.isascii() or not port_str.isdigit():
            return None
        return hostname.lower()

    return raw.lower()


def is_allowed_host(host_header: str | None) -> bool:
    """Return True iff the ``Host`` header resolves to an allowed local/test hostname."""
    hostname = extract_host_hostname(host_header)
    return hostname is not None and hostname in ALLOWED_HOSTS


def is_allowed_origin(origin_header: str | None) -> bool:
    """Return True if ``Origin`` is absent or points to a local loopback http(s) origin."""
    if origin_header is None:
        return True
    raw = origin_header.strip()
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
        # Access port to validate numeric range if present.
        _ = parsed.port
    except ValueError:
        return False

    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    hostname = parsed.hostname
    return hostname is not None and hostname.lower() in ALLOWED_ORIGIN_HOSTS


def is_allowed_fetch_site(sec_fetch_site: str | None, *, path: str) -> bool:
    """Reject cross-site browser fetches targeting ``/api`` or ``/ws`` endpoints."""
    if sec_fetch_site is None:
        return True
    is_protected_path = (
        path == "/api"
        or path.startswith("/api/")
        or path == "/ws"
        or path.startswith("/ws/")
    )
    if not is_protected_path:
        return True
    return sec_fetch_site.strip().lower() != "cross-site"


def validate_local_request(
    *,
    host: str | None,
    origin: str | None,
    sec_fetch_site: str | None,
    path: str,
) -> str | None:
    """Validate local-only request headers; return rejection reason or ``None`` if allowed."""
    if not is_allowed_host(host):
        return "Forbidden Host header"
    if not is_allowed_origin(origin):
        return "Forbidden Origin header"
    if not is_allowed_fetch_site(sec_fetch_site, path=path):
        return "Cross-site request forbidden"
    return None


def validate_local_websocket(websocket: WebSocket) -> str | None:
    """Validate ``Host``, ``Origin``, and ``Sec-Fetch-Site`` before accepting a WebSocket."""
    return validate_local_request(
        host=websocket.headers.get("host"),
        origin=websocket.headers.get("origin"),
        sec_fetch_site=websocket.headers.get("sec-fetch-site"),
        path=websocket.url.path,
    )


class LocalRequestSecurityMiddleware:
    """ASGI middleware enforcing local Host, Origin, and Sec-Fetch-Site checks on HTTP requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            path = str(scope.get("path") or "")
            reason = validate_local_request(
                host=headers.get("host"),
                origin=headers.get("origin"),
                sec_fetch_site=headers.get("sec-fetch-site"),
                path=path,
            )
            if reason is not None:
                log.warning(
                    "Blocked HTTP %s %s: %s (host=%r origin=%r sec_fetch_site=%r)",
                    scope.get("method"),
                    path,
                    reason,
                    headers.get("host"),
                    headers.get("origin"),
                    headers.get("sec-fetch-site"),
                )
                response = JSONResponse({"detail": reason}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
