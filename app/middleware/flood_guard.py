"""Keep one flooded link from taking every other link down with it.

Requests for a single path only pile up when this process cannot keep up, so
the cap follows whatever the server can sustain: a busy link that is served
in milliseconds never reaches it.
"""

from __future__ import annotations

import time

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.infrastructure.logging import get_logger

log = get_logger(__name__)

# Per worker process.
MAX_IN_FLIGHT_PER_LINK = 50
_LOG_INTERVAL_SECONDS = 10
_EXEMPT_PATHS = frozenset({"/", "/health"})


class FloodGuardMiddleware:
    def __init__(self, app: ASGIApp, *, limit: int = MAX_IN_FLIGHT_PER_LINK) -> None:
        self.app = app
        self._limit = limit
        self._in_flight: dict[tuple[str, str], int] = {}
        self._rejected = 0
        self._next_log = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_link(scope):
            return await self.app(scope, receive, send)

        host = next((v for k, v in scope["headers"] if k == b"host"), b"")
        key = (host.decode("latin-1"), scope["path"])
        current = self._in_flight.get(key, 0)
        if current >= self._limit:
            self._record_rejection(key)
            response = PlainTextResponse(
                "This link is getting too many requests. Try again shortly.",
                status_code=503,
                headers={"Retry-After": "10", "Cache-Control": "no-store"},
            )
            return await response(scope, receive, send)

        self._in_flight[key] = current + 1
        try:
            await self.app(scope, receive, send)
        finally:
            remaining = self._in_flight[key] - 1
            if remaining:
                self._in_flight[key] = remaining
            else:
                del self._in_flight[key]

    @staticmethod
    def _is_link(scope: Scope) -> bool:
        return (
            scope["type"] == "http"
            and scope["method"] in ("GET", "HEAD")
            and scope["path"] not in _EXEMPT_PATHS
            and scope["path"].count("/") == 1
        )

    def _record_rejection(self, key: tuple[str, str]) -> None:
        # One line per interval: logging every rejection would cost more than
        # the rejection saves.
        self._rejected += 1
        now = time.monotonic()
        if now < self._next_log:
            return
        log.warning(
            "link_flood_rejected", host=key[0], path=key[1], rejected=self._rejected
        )
        self._rejected = 0
        self._next_log = now + _LOG_INTERVAL_SECONDS
