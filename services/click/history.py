"""Paginated click history for the dashboard's live page."""

from __future__ import annotations

import base64
import binascii
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from bson import ObjectId

from errors import ValidationError
from repositories.click_repository import ClickRepository
from schemas.dto.requests.clicks import ClickFilters
from schemas.dto.responses.clicks import ClickHistoryResponse, ClickRow

MAX_LIMIT = 100
MAX_EXPORT_ROWS = 50_000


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
    except (ValueError, binascii.Error, UnicodeDecodeError, OverflowError, OSError):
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
    ) -> ClickHistoryResponse:
        cursor = decode_cursor(before) if before else None
        # One extra row tells us whether an older page exists.
        docs = await self._click_repo.find_page(
            owner_id, limit=limit + 1, before=cursor, filters=filters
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
        self, owner_id: ObjectId, *, filters: ClickFilters | None = None
    ) -> AsyncIterator[ClickRow]:
        async for doc in self._click_repo.iter_export(
            owner_id, filters=filters, limit=self._export_cap
        ):
            yield ClickRow.from_doc(doc)
