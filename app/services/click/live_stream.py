"""Live click feed: the SSE side, one generator per connected dashboard tab."""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anyio

from app.errors import RateLimitError
from app.infrastructure.logging import get_logger
from app.schemas.dto.requests.clicks import ClickFilters
from app.services.click.live import (
    PRESENCE_REFRESH_SECONDS,
    PRESENCE_TTL_SECONDS,
    ROW_FIELD,
    presence_key,
    stream_key,
)

log = get_logger(__name__)

BLOCK_MS = 15_000
# The Redis client's read timeout has to outlast the block.
LIVE_READ_TIMEOUT_SECONDS = BLOCK_MS / 1000 + 5
MAX_STREAMS_PER_OWNER = 5
# A slot nobody refreshed for this long belonged to a process that died.
_SLOT_STALE_SECONDS = 45
_STREAM_ID_RE = re.compile(r"^\d+-\d+$")
_PING = ": ping\n\n"


def slots_key(owner_id: str) -> str:
    return f"live:conns:{owner_id}"


def format_event(entry_id: str, row_json: str) -> str:
    return f"id: {entry_id}\nevent: click\ndata: {row_json}\n\n"


def format_end(reason: str) -> str:
    return f"event: end\ndata: {json.dumps({'reason': reason})}\n\n"


def valid_last_event_id(value: str | None) -> str | None:
    return value if value and _STREAM_ID_RE.match(value) else None


class LiveClickStream:
    def __init__(self, redis: Any, *, max_streams: int = MAX_STREAMS_PER_OWNER) -> None:
        self._redis = redis
        self._max_streams = max_streams

    async def _claim_slot(self, owner_id: str, slot: str) -> None:
        key = slots_key(owner_id)
        now = time.time()
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, 0, now - _SLOT_STALE_SECONDS)
            pipe.zadd(key, {slot: now})
            pipe.zcard(key)
            pipe.expire(key, _SLOT_STALE_SECONDS * 2)
            *_, count, _ = await pipe.execute()
        if count > self._max_streams:
            await self._redis.zrem(key, slot)
            raise RateLimitError(
                f"At most {self._max_streams} live streams can be open at once"
            )

    async def _release_slot(self, owner_id: str, slot: str) -> None:
        # Shielded so a client disconnect (task cancellation) still frees it.
        with anyio.CancelScope(shield=True):
            try:
                await self._redis.zrem(slots_key(owner_id), slot)
            except Exception as exc:
                log.warning("live_slot_release_failed", error=str(exc))

    async def _touch(self, owner_id: str, slot: str) -> None:
        key = slots_key(owner_id)
        await self._redis.set(presence_key(owner_id), "1", ex=PRESENCE_TTL_SECONDS)
        await self._redis.zadd(key, {slot: time.time()})
        await self._redis.expire(key, _SLOT_STALE_SECONDS * 2)

    async def open(self, owner_id: str, last_event_id: str | None) -> _Session:
        """Claims a stream slot and marks the owner present, or raises 429.

        Split from ``events`` so the 429 happens before response headers go out.
        """
        slot = uuid.uuid4().hex
        await self._claim_slot(owner_id, slot)
        try:
            await self._redis.set(presence_key(owner_id), "1", ex=PRESENCE_TTL_SECONDS)
            start = valid_last_event_id(last_event_id)
            if start is None:
                # `$` re-resolves on every XREAD and would drop clicks that land
                # between two reads, so pin it to Redis' clock once.
                seconds, micros = await self._redis.time()
                start = f"{seconds * 1000 + micros // 1000}-0"
        except BaseException:
            await self._release_slot(owner_id, slot)
            raise
        return _Session(self, owner_id, slot, start)


class _Session:
    def __init__(
        self, stream: LiveClickStream, owner_id: str, slot: str, start_id: str
    ) -> None:
        self._stream = stream
        self._owner_id = owner_id
        self._slot = slot
        self._last_id = start_id

    async def events(
        self,
        filters: ClickFilters | None = None,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
        recheck: Callable[[], Awaitable[str | None]] | None = None,
    ) -> AsyncIterator[str]:
        redis = self._stream._redis
        key = stream_key(self._owner_id)
        last_touch = time.monotonic()
        try:
            yield ": connected\n\n"
            while True:
                if is_disconnected is not None and await is_disconnected():
                    return
                result = await redis.xread(
                    {key: self._last_id}, block=BLOCK_MS, count=100
                )
                sent = False
                for _, entries in result or []:
                    for entry_id, fields in entries:
                        self._last_id = entry_id
                        row_json = fields.get(ROW_FIELD)
                        if row_json is None or (
                            filters is not None and not filters.matches_row(row_json)
                        ):
                            continue
                        sent = True
                        yield format_event(entry_id, row_json)
                if not sent:
                    yield _PING
                if time.monotonic() - last_touch >= PRESENCE_REFRESH_SECONDS:
                    last_touch = time.monotonic()
                    # Auth is only checked at connect, so a ban or downgrade
                    # would otherwise outlive the stream.
                    reason = await recheck() if recheck is not None else None
                    if reason is not None:
                        yield format_end(reason)
                        return
                    await self._stream._touch(self._owner_id, self._slot)
        finally:
            await self._stream._release_slot(self._owner_id, self._slot)
