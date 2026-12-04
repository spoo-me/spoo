"""Ingest of clicks the edge Worker served from KV.

The Worker batches one message per edge-served redirect and POSTs them
here signed with an HMAC. Origin stays the authority: each click is
resolved through the normal URL lookup and re-checked against the owner's
entitlements, so a lapsed or deleted link records nothing even if its KV
entry is still live.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis
from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError

from app.errors import AppError, AuthenticationError
from app.infrastructure.logging import get_logger
from app.schemas.models.url import SchemaVersion
from app.services.click.events import ClickEvent
from app.services.click.sinks.protocol import ClickEventSink
from app.services.edge_cache.tracking import owner_tracks_edge_clicks
from app.services.entitlements.service import EntitlementService
from app.services.url_service import UrlService

log = get_logger(__name__)

MAX_CLICKS_PER_BATCH = 500
MAX_SIGNATURE_AGE_SECONDS = 300
MAX_SIGNATURE_FUTURE_SECONDS = 60
DEDUPE_TTL_SECONDS = 86_400
_RESOLVE_CONCURRENCY = 20
_CLICK_MAX_AGE_SECONDS = 7 * 86_400
_CLICK_MAX_FUTURE_SECONDS = 300


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()


def verify_signature(
    secrets: dict[str, str],
    *,
    key_id: str | None,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now: float | None = None,
) -> None:
    """Raises AuthenticationError for anything but a fresh, correct signature.

    Every failure carries the same message so a caller cannot tell an
    unknown key id from a wrong signature.
    """
    denied = AuthenticationError("invalid edge signature")
    secret = secrets.get(key_id or "")
    if secret is None or not timestamp or not signature:
        raise denied
    try:
        sent_at = int(timestamp)
    except ValueError:
        raise denied from None
    age = (time.time() if now is None else now) - sent_at
    if age > MAX_SIGNATURE_AGE_SECONDS or age < -MAX_SIGNATURE_FUTURE_SECONDS:
        raise denied
    if not hmac.compare_digest(
        sign(secret, timestamp, body).encode("ascii"),
        signature.lower().encode("utf-8"),
    ):
        raise denied


class EdgeClickPayload(BaseModel):
    host: str = Field(min_length=1, max_length=253)
    code: str = Field(min_length=1, max_length=64)
    ts: int
    ray: str = Field(min_length=1, max_length=64)
    ip: str = Field(min_length=1, max_length=64)
    ua: str = Field(default="", max_length=1024)
    referer: str | None = Field(default=None, max_length=2048)
    country: str | None = Field(default=None, max_length=8)
    city: str | None = Field(default=None, max_length=128)
    resolved_country: str | None = Field(default=None, max_length=8)
    geo_matched: bool = False
    utm_source: str | None = Field(default=None, max_length=512)
    utm_medium: str | None = Field(default=None, max_length=512)
    utm_campaign: str | None = Field(default=None, max_length=512)


class BatchTooLargeError(AppError):
    status_code = 413
    error_code = "batch_too_large"


@dataclass(frozen=True)
class IngestResult:
    accepted: int
    duplicate: int
    skipped: int

    def to_dict(self) -> dict[str, int]:
        return {
            "accepted": self.accepted,
            "duplicate": self.duplicate,
            "skipped": self.skipped,
        }


class EdgeClickIngestor:
    def __init__(
        self,
        url_service: UrlService,
        entitlements: EntitlementService,
        sink: ClickEventSink,
        redis_client: aioredis.Redis | None,
    ) -> None:
        self._urls = url_service
        self._entitlements = entitlements
        self._sink = sink
        self._redis = redis_client

    async def ingest(self, raw_clicks: list[Any]) -> IngestResult:
        if len(raw_clicks) > MAX_CLICKS_PER_BATCH:
            raise BatchTooLargeError(
                f"at most {MAX_CLICKS_PER_BATCH} clicks per request"
            )
        skipped: Counter[str] = Counter()

        clicks: list[EdgeClickPayload] = []
        now = time.time()
        for raw in raw_clicks:
            try:
                click = EdgeClickPayload.model_validate(raw)
            except PydanticValidationError:
                skipped["invalid"] += 1
                continue
            age = now - click.ts / 1000
            if age > _CLICK_MAX_AGE_SECONDS or age < -_CLICK_MAX_FUTURE_SECONDS:
                skipped["invalid"] += 1
                continue
            clicks.append(click)

        resolved = await self._resolve({(c.host.lower(), c.code) for c in clicks})
        owner_ok: dict[str, bool] = {}
        eligible: list[tuple[EdgeClickPayload, Any, SchemaVersion]] = []
        for click in clicks:
            hit = resolved.get((click.host.lower(), click.code))
            if hit is None:
                skipped["unknown_link"] += 1
                continue
            url, schema = hit
            owner = url.owner_id or ""
            if owner not in owner_ok:
                owner_ok[owner] = await owner_tracks_edge_clicks(
                    self._entitlements, owner, if_degraded=True
                )
            if not owner_ok[owner]:
                skipped["not_entitled"] += 1
                continue
            eligible.append((click, url, schema))

        fresh = await self._claim([c.ray for c, _, _ in eligible])
        events: list[ClickEvent] = []
        duplicate = 0
        for (click, url, schema), is_new in zip(eligible, fresh, strict=True):
            if not is_new:
                duplicate += 1
                continue
            events.append(
                ClickEvent(
                    short_code=url.alias,
                    schema_key=schema,
                    is_emoji=schema == SchemaVersion.EMOJI,
                    url=url,
                    client_ip=click.ip,
                    user_agent=click.ua,
                    referrer=click.referer,
                    cf_city=click.city,
                    resolved_country=click.resolved_country,
                    geo_matched=click.geo_matched,
                    utm_source=click.utm_source,
                    utm_medium=click.utm_medium,
                    utm_campaign=click.utm_campaign,
                    redirect_ms=0,
                    click_id=click.ray,
                    enqueued_at=datetime.fromtimestamp(
                        click.ts / 1000, tz=timezone.utc
                    ),
                )
            )
        if events:
            claimed_rays = [e.click_id for e in events if e.click_id]
            try:
                await self._sink.emit_many(events)
            except Exception:
                await self._release(claimed_rays)
                raise

        result = IngestResult(
            accepted=len(events), duplicate=duplicate, skipped=sum(skipped.values())
        )
        log.info(
            "edge_clicks_ingested",
            received=len(raw_clicks),
            accepted=result.accepted,
            duplicate=result.duplicate,
            skipped=result.skipped,
            skipped_by_reason=dict(skipped),
        )
        return result

    async def _resolve(
        self, keys: set[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[Any, SchemaVersion]]:
        gate = asyncio.Semaphore(_RESOLVE_CONCURRENCY)

        async def one(host: str, code: str):
            async with gate:
                try:
                    return await self._urls.resolve(code, domain=host)
                except AppError:
                    return None

        ordered = sorted(keys)
        found = await asyncio.gather(*(one(h, c) for h, c in ordered))
        return {k: v for k, v in zip(ordered, found, strict=True) if v is not None}

    async def _claim(self, rays: list[str]) -> list[bool]:
        """True per ray that has not been seen in the last day. With no
        Redis there is nothing to dedupe against. A Redis error propagates
        so the Worker's retry redelivers the batch instead of double-counting."""
        if not rays:
            return []
        if self._redis is None:
            log.warning("edge_clicks_dedupe_disabled", count=len(rays))
            return [True] * len(rays)
        async with self._redis.pipeline(transaction=False) as pipe:
            for ray in rays:
                pipe.set(f"edge:ray:{ray}", "1", nx=True, ex=DEDUPE_TTL_SECONDS)
            results = await pipe.execute()
        return [bool(r) for r in results]

    async def _release(self, rays: list[str]) -> None:
        if not rays or self._redis is None:
            return
        try:
            await self._redis.delete(*(f"edge:ray:{ray}" for ray in rays))
        except Exception as exc:
            log.warning(
                "edge_clicks_ray_release_failed",
                count=len(rays),
                error=str(exc),
            )
