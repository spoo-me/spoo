"""
Security middleware — CORS configuration, security headers, and request body size limit.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import AppSettings

# ── Path-based CORS classification ──────────────────────────────────────────

_PRIVATE_PREFIXES = ("/auth", "/oauth", "/dashboard")
_PUBLIC_PREFIXES = ("/api/v1", "/auth/device", "/stats", "/export", "/metric")

_ALLOWED_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
_ALLOWED_HEADERS = "Authorization, Content-Type, Accept, X-Request-ID, X-Spoo-Client"
# Response headers cross-origin JS may read. Retry-After is included because
# only the CORS-safelisted set (Cache-Control, Content-Language, Content-Length,
# Content-Type, Expires, Last-Modified, Pragma) is readable without it.
_EXPOSED_HEADERS = (
    "X-Request-ID, X-Error-Code, X-Spoo-Hint, X-RateLimit-Limit, "
    "X-RateLimit-Remaining, X-RateLimit-Reset, Retry-After, "
    "X-Entitlements-Version"
)


def _classify_path(path: str) -> str:
    """Return 'public', 'private', or 'none' based on the request path."""
    for prefix in _PUBLIC_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return "public"
    for prefix in _PRIVATE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return "private"
    # Legacy root shortener endpoint (POST /) is public API
    if path == "/":
        return "public"
    return "none"


class SplitCORSMiddleware:
    """Apply different CORS policies based on the request path.

    - Public routes (``/api/v1/*``, legacy API): ``Access-Control-Allow-Origin: *``,
      no credentials.
    - Private routes (``/auth/*``, ``/oauth/*``, ``/dashboard/*``): origin checked
      against *private_origins* allowlist, credentials allowed.
    - All other routes: no CORS headers.
    """

    def __init__(self, app: ASGIApp, *, private_origins: list[str]) -> None:
        self.app = app
        self._private_origins: set[str] = {o.rstrip("/") for o in private_origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        origin = Headers(scope=scope).get("origin")
        classification = _classify_path(scope["path"])
        if not origin or classification == "none":
            return await self.app(scope, receive, send)

        # Handle preflight: only intercept routes that need CORS
        if scope["method"] == "OPTIONS":
            response = self._preflight(origin, classification)
            return await response(scope, receive, send)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                self._set_cors_headers(headers, origin, classification)
            await send(message)

        await self.app(scope, receive, send_wrapper)

    def _preflight(self, origin: str, classification: str) -> Response:
        """Return a 204 preflight response with appropriate CORS headers."""
        response = PlainTextResponse("", status_code=204)
        self._set_cors_headers(response.headers, origin, classification)
        response.headers["Access-Control-Allow-Methods"] = _ALLOWED_METHODS
        response.headers["Access-Control-Allow-Headers"] = _ALLOWED_HEADERS
        response.headers["Access-Control-Max-Age"] = "86400"
        return response

    def _set_cors_headers(
        self, headers: MutableHeaders, origin: str, classification: str
    ) -> None:
        """Set CORS headers based on route classification."""
        if classification == "public":
            headers["Access-Control-Allow-Origin"] = "*"
            headers["Access-Control-Expose-Headers"] = _EXPOSED_HEADERS
        elif classification == "private" and origin in self._private_origins:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Access-Control-Allow-Credentials"] = "true"
            headers["Access-Control-Expose-Headers"] = _EXPOSED_HEADERS
            headers["Vary"] = "Origin"


def configure_cors(app: FastAPI, settings: AppSettings) -> None:
    """Add split CORS middleware — different policies for public vs private routes."""
    app.add_middleware(
        SplitCORSMiddleware,
        private_origins=settings.cors_private_origins,
    )


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy-Report-Only": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; font-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'"
    ),
}


class SecurityHeadersMiddleware:
    """Set standard security headers on all responses."""

    def __init__(self, app: ASGIApp, *, hsts_enabled: bool = True) -> None:
        self.app = app
        self._headers = dict(_SECURITY_HEADERS)
        if hsts_enabled:
            self._headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(self._headers)
            await send(message)

        await self.app(scope, receive, send_wrapper)


class StaticCacheHeadersMiddleware:
    """Set long-lived immutable Cache-Control on /static/* responses.

    Templates cache-bust via ?v=N query strings, so each asset URL is
    effectively content-addressed and safe to cache for a year.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/static/"):
            return await self.app(scope, receive, send)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 200:
                MutableHeaders(scope=message)["Cache-Control"] = (
                    "public, max-age=31536000, immutable"
                )
            await send(message)

        await self.app(scope, receive, send_wrapper)


class MaxContentLengthMiddleware:
    """Reject requests whose Content-Length exceeds the configured limit."""

    def __init__(self, app: ASGIApp, max_content_length: int = 1_048_576) -> None:
        self.app = app
        self.max_content_length = max_content_length

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        content_length = Headers(scope=scope).get("content-length")
        try:
            parsed = int(content_length) if content_length else None
        except ValueError:
            parsed = None
        if parsed is not None and parsed > self.max_content_length:
            # Rejected before the exception handlers run, so the response
            # must self-describe via X-Error-Code itself.
            response = JSONResponse(
                status_code=413,
                content={
                    "error": "Request body too large",
                    "code": "payload_too_large",
                },
                headers={"X-Error-Code": "payload_too_large"},
            )
            return await response(scope, receive, send)
        await self.app(scope, receive, send)
