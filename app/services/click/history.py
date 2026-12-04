"""Paginated click history for the dashboard's live page."""

from __future__ import annotations

import base64
import binascii
import math
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from bson import ObjectId
from bson.errors import InvalidId

from app.errors import ValidationError
from app.repositories.click_repository import ClickRepository
from app.schemas.dto.requests.clicks import ClickFilters
from app.schemas.dto.responses.clicks import (
    ClickHistogramResponse,
    ClickHistoryResponse,
    ClickRow,
    HistogramBucket,
)

MAX_LIMIT = 100
MAX_EXPORT_ROWS = 50_000

# (seconds, $dateTrunc unit, binSize). Mongo bins from 2000-01-01 UTC, a
# midnight, so every step here lands on the same boundaries as epoch time.
_LADDER: tuple[tuple[int, str, int], ...] = (
    (1, "second", 1),
    (5, "second", 5),
    (10, "second", 10),
    (15, "second", 15),
    (30, "second", 30),
    (60, "minute", 1),
    (300, "minute", 5),
    (600, "minute", 10),
    (900, "minute", 15),
    (1800, "minute", 30),
    (3600, "hour", 1),
    (10800, "hour", 3),
    (21600, "hour", 6),
    (43200, "hour", 12),
    (86400, "day", 1),
)


def _bucket_count(start: float, end: float, step: int) -> int:
    return math.ceil(end / step) - math.floor(start / step)


def pick_step(start: datetime, end: datetime, target: int) -> tuple[int, str, int]:
    """Smallest ladder step giving at most `target` buckets, else the widest."""
    a, b = start.timestamp(), end.timestamp()
    for step in _LADDER:
        if _bucket_count(a, b, step[0]) <= target:
            return step
    return _LADDER[-1]


def encode_cursor(clicked_at: datetime, doc_id: ObjectId) -> str:
    if clicked_at.tzinfo is None:
        clicked_at = clicked_at.replace(tzinfo=timezone.utc)
    millis = int(clicked_at.timestamp() * 1000)
    raw = f"{millis}:{doc_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, ObjectId]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        millis, _, oid = base64.urlsafe_b64decode(padded).decode().partition(":")
        at = datetime.fromtimestamp(int(millis) / 1000, tz=timezone.utc)
        return at, ObjectId(oid)
    except (
        ValueError,
        InvalidId,
        binascii.Error,
        UnicodeDecodeError,
        OverflowError,
        OSError,
    ):
        raise ValidationError("Invalid cursor", field="before") from None


class ClickHistoryService:
    def __init__(
        self, click_repo: ClickRepository, *, export_cap: int = MAX_EXPORT_ROWS
    ) -> None:
        self._click_repo = click_repo
        self._export_cap = export_cap

    async def page(
        self,
        owner_id: ObjectId,
        *,
        limit: int,
        before: str | None = None,
        filters: ClickFilters | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> ClickHistoryResponse:
        cursor = decode_cursor(before) if before else None
        # One extra row tells us whether an older page exists.
        docs = await self._click_repo.find_page(
            owner_id,
            limit=limit + 1,
            before=cursor,
            filters=filters,
            since=since,
            until=until,
        )
        has_more = len(docs) > limit
        docs = docs[:limit]
        next_cursor = (
            encode_cursor(docs[-1].clicked_at, docs[-1].id) if has_more else None
        )
        return ClickHistoryResponse(
            clicks=[ClickRow.from_doc(d) for d in docs], next_cursor=next_cursor
        )

    async def export(
        self,
        owner_id: ObjectId,
        *,
        filters: ClickFilters | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> AsyncIterator[ClickRow]:
        async for doc in self._click_repo.iter_export(
            owner_id,
            filters=filters,
            since=since,
            until=until,
            limit=self._export_cap,
        ):
            yield ClickRow.from_doc(doc)

    async def histogram(
        self,
        owner_id: ObjectId,
        *,
        since: datetime,
        until: datetime,
        buckets: int,
        filters: ClickFilters | None = None,
    ) -> ClickHistogramResponse:
        seconds, unit, bin_size = pick_step(since, until, buckets)
        rows = await self._click_repo.histogram(
            owner_id,
            filters=filters,
            since=since,
            until=until,
            unit=unit,
            bin_size=bin_size,
        )
        counts = {_as_utc(r["_id"]): (int(r["total"]), int(r["bots"])) for r in rows}
        first = math.floor(since.timestamp() / seconds)
        last = math.ceil(until.timestamp() / seconds)
        out = []
        for i in range(first, last):
            t = datetime.fromtimestamp(i * seconds, tz=timezone.utc)
            total, bots = counts.get(t, (0, 0))
            out.append(HistogramBucket(t=t, total=total, bots=bots))
        return ClickHistogramResponse(
            interval_seconds=seconds, from_=since, to=until, buckets=out
        )


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
