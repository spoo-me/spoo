"""Live click feed: the worker side.

The `live` consumer group copies each click for an owner who has the live
page open onto a short per-owner Redis stream that the SSE route reads.
Everything here is best effort: a click that misses the feed is still
stored by the `stats` group.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from app.errors import ValidationError
from app.infrastructure.geoip import GeoIPService
from app.infrastructure.logging import get_logger
from app.schemas.dto.responses.clicks import ClickRow
from app.schemas.models.base import ANONYMOUS_OWNER_ID
from app.services.click.derivation import ClickFacts, derive_click_facts
from app.services.click.events import ClickEvent, click_event_from_payload

log = get_logger(__name__)

PRESENCE_TTL_SECONDS = 30
PRESENCE_REFRESH_SECONDS = 10
STREAM_MAXLEN = 500
# Outlives the viewer by a few minutes so a reconnect can resume, then goes.
STREAM_TTL_SECONDS = 300
ROW_FIELD = "row"
# A backlog replayed after worker downtime must not flood a fresh viewer.
MAX_EVENT_AGE_SECONDS = 60
_PRESENCE_CACHE_SECONDS = 2.0
_PRESENCE_CACHE_MAX = 5000


def presence_key(owner_id: str) -> str:
    return f"live:on:{owner_id}"


def stream_key(owner_id: str) -> str:
    return f"live:{owner_id}"


def build_live_row(event: ClickEvent, facts: ClickFacts) -> ClickRow:
    return ClickRow(
        click_id=event.click_id,
        clicked_at=event.enqueued_at,
        short_code=event.short_code,
        url_id=event.url.id,
        domain=event.url.domain or None,
        country=facts.country,
        city=facts.city,
        browser=facts.browser,
        os=facts.os,
        device=facts.device,
        referrer=facts.referrer,
        bot_name=facts.bot_name,
        utm_source=event.utm_source,
        utm_medium=event.utm_medium,
        utm_campaign=event.utm_campaign,
        variant_index=event.variant_index,
        trigger=event.trigger,
        redirect_ms=event.redirect_ms,
        destination=event.destination,
    )


class LiveClickConsumer:
    """Never raises, so the message is always acked and never dead-lettered."""

    def __init__(self, redis: Any | None, geoip: GeoIPService) -> None:
        self._redis = redis
        self._geoip = geoip
        self._present: dict[str, tuple[bool, float]] = {}

    async def consume(self, payload: Any) -> None:
        try:
            await self._consume(payload)
        except Exception as exc:
            log.warning(
                "live_click_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    async def publish(self, event: ClickEvent) -> None:
        """Best-effort publish for an already-parsed ClickEvent. Never raises."""
        try:
            await self._publish_event(event)
        except Exception as exc:
            log.warning(
                "live_click_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    async def _consume(self, payload: Any) -> None:
        if self._redis is None:
            return
        event = click_event_from_payload(payload)
        if event is None:
            return
        await self._publish_event(event)

    async def _publish_event(self, event: ClickEvent) -> None:
        if self._redis is None:
            return
        owner_id = event.url.owner_id
        if not owner_id or owner_id == str(ANONYMOUS_OWNER_ID):
            return
        age = (datetime.now(timezone.utc) - event.enqueued_at).total_seconds()
        if age > MAX_EVENT_AGE_SECONDS:
            return
        if not await self._viewer_present(owner_id):
            return
        try:
            facts = await derive_click_facts(
                self._geoip,
                user_agent=event.user_agent,
                client_ip=event.client_ip,
                referrer=event.referrer,
                cf_city=event.cf_city,
            )
        except ValidationError:
            return
        # The stats group stores nothing for a blocked bot, so show nothing.
        if event.url.block_bots and facts.is_bot:
            return
        row = build_live_row(event, facts)
        key = stream_key(owner_id)
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.xadd(
                key,
                {ROW_FIELD: row.model_dump_json()},
                maxlen=STREAM_MAXLEN,
                approximate=True,
            )
            pipe.expire(key, STREAM_TTL_SECONDS)
            await pipe.execute()

    async def _viewer_present(self, owner_id: str) -> bool:
        now = time.monotonic()
        cached = self._present.get(owner_id)
        if cached is not None and cached[1] > now:
            return cached[0]
        try:
            present = bool(await self._redis.exists(presence_key(owner_id)))
        except Exception as exc:
            log.warning(
                "live_presence_check_failed",
                owner_id=owner_id,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            present = False
        if len(self._present) >= _PRESENCE_CACHE_MAX:
            self._present.clear()
        self._present[owner_id] = (present, now + _PRESENCE_CACHE_SECONDS)
        return present


class LiveFanoutClickSink:
    """Wrap an inline click sink so live SSE viewers receive clicks when
    CLICK_EVENTS_SINK=inline (or stream mode degrades to inline).

    Tracking runs first; live publish is best-effort and never raises past
    the inner sink.
    """

    def __init__(self, inner: Any, consumer: LiveClickConsumer) -> None:
        self._inner = inner
        self._consumer = consumer

    async def emit(self, event: ClickEvent) -> None:
        await self._inner.emit(event)
        await self._consumer.publish(event)

    async def emit_many(self, events: list[ClickEvent]) -> None:
        await self._inner.emit_many(events)
        for event in events:
            await self._consumer.publish(event)
