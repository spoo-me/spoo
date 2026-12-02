"""Query DTOs for the click history endpoint."""

from __future__ import annotations

from pydantic import Field

from schemas.dto.base import RequestBase


class ClickHistoryQuery(RequestBase):
    limit: int = Field(default=50, ge=1, le=100, description="Rows per page.")
    before: str | None = Field(
        default=None,
        max_length=128,
        description="`next_cursor` from the previous page.",
    )
    link: str | None = Field(
        default=None,
        description="Only clicks on this link (its `_id`).",
        examples=["665f0c2f9e7a4b1d2c3d4e5f"],
    )
