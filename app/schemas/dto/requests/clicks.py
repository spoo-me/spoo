"""Query DTOs for the click history, live stream and export endpoints."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from bson import ObjectId
from pydantic import Field, model_validator

from app.schemas.dto.base import RequestBase

FILTER_MAX_LENGTH = 256

# filter name -> (mongo field, key in the live row JSON)
_FIELDS: dict[str, tuple[str, str]] = {
    "link": ("meta.url_id", "url_id"),
    "domain": ("meta.domain", "domain"),
    "short_code": ("meta.short_code", "short_code"),
    "country": ("country", "country"),
    "city": ("city", "city"),
    "browser": ("browser", "browser"),
    "os": ("os", "os"),
    "device": ("device", "device"),
    "referrer": ("referrer", "referrer"),
    "bot": ("bot_name", "bot_name"),
    "utm_source": ("utm_source", "utm_source"),
    "utm_medium": ("utm_medium", "utm_medium"),
    "utm_campaign": ("utm_campaign", "utm_campaign"),
    "variant": ("variant_index", "variant_index"),
    "trigger": ("trigger", "trigger"),
}
# An empty value on these means "is null" (direct traffic, default domain...).
_NULLABLE = frozenset(
    {
        "domain",
        "referrer",
        "bot",
        "device",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "variant",
    }
)

_NULLABLE_NOTE = " Empty matches clicks where it is null."


def _f(description: str, *, nullable: bool = False, example: str | None = None):
    return Field(
        default=None,
        max_length=FILTER_MAX_LENGTH,
        description=description + (_NULLABLE_NOTE if nullable else ""),
        examples=[example] if example else None,
    )


class ClickFilters(RequestBase):
    """AND-combined exact-match filters shared by history, live and export."""

    link: str | None = _f("Only clicks on this link (its `_id`).")
    domain: str | None = _f("Custom domain.", nullable=True, example="go.example.com")
    short_code: str | None = _f("Short code or alias.", example="launch")
    country: str | None = _f("Country name.", example="Germany")
    city: str | None = _f("City name.", example="Berlin")
    browser: str | None = _f("Browser name.", example="Chrome")
    os: str | None = _f("Operating system.", example="Windows")
    device: str | None = _f(
        "mobile, tablet, desktop or unknown.", nullable=True, example="mobile"
    )
    referrer: str | None = _f("Referrer domain.", nullable=True, example="t.co")
    bot: str | None = _f("Bot name.", nullable=True, example="Googlebot")
    utm_source: str | None = _f("`utm_source` on the short link.", nullable=True)
    utm_medium: str | None = _f("`utm_medium` on the short link.", nullable=True)
    utm_campaign: str | None = _f("`utm_campaign` on the short link.", nullable=True)
    variant: str | None = _f("A/B variant index (integer).", nullable=True, example="0")
    trigger: str | None = _f("How the click arrived: `link` or `qr`.", example="qr")

    @model_validator(mode="after")
    def _check_values(self) -> ClickFilters:
        for name in _FIELDS:
            value = getattr(self, name)
            if value == "" and name not in _NULLABLE:
                raise ValueError(f"{name} cannot be empty")
        if self.variant:
            if not (self.variant.isascii() and self.variant.isdigit()):
                raise ValueError("variant must be a non-negative integer")
            if int(self.variant) > 2_147_483_647:
                raise ValueError("variant is out of range")
        if self.trigger is not None and self.trigger not in ("link", "qr"):
            raise ValueError("trigger must be link or qr")
        return self

    def _criteria(self) -> dict[str, tuple[str, str, Any]]:
        out: dict[str, tuple[str, str, Any]] = {}
        for name, (mongo_field, row_key) in _FIELDS.items():
            value: Any = getattr(self, name)
            if value is None:
                continue
            if value == "":
                value = None
            elif name == "variant":
                value = int(value)
            elif name == "link":
                value = ObjectId(value)
            out[name] = (mongo_field, row_key, value)
        return out

    def mongo_match(self) -> dict[str, Any]:
        """Mongo conditions. A null value also matches a missing field."""
        # Clicks stored before trigger existed have no field, and were links.
        return {
            field: {"$ne": "qr"} if name == "trigger" and value == "link" else value
            for name, (field, _, value) in self._criteria().items()
        }

    def matches_row(self, row_json: str) -> bool:
        """Whether a live row (JSON text) passes every filter."""
        crit = self._criteria()
        if not crit:
            return True
        try:
            row = json.loads(row_json)
        except ValueError:
            return False
        if not isinstance(row, dict):
            return False
        for name, (_, row_key, value) in crit.items():
            actual = row.get(row_key)
            if name == "link":
                value = str(value)
            if actual != value:
                return False
        return True


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class ClickRange(ClickFilters):
    """Filters plus an optional `from` (inclusive) and `to` (exclusive) window."""

    from_: datetime | None = Field(
        default=None,
        alias="from",
        description="Only clicks at or after this time. ISO 8601, naive means UTC.",
    )
    to: datetime | None = Field(
        default=None,
        description="Only clicks before this time. ISO 8601, naive means UTC.",
    )

    @model_validator(mode="after")
    def _check_range(self) -> ClickRange:
        self.from_, self.to = _utc(self.from_), _utc(self.to)
        if self.from_ and self.to and self.from_ >= self.to:
            raise ValueError("from must be before to")
        return self


class ClickHistoryQuery(ClickRange):
    limit: int = Field(default=50, ge=1, le=100, description="Rows per page.")
    before: str | None = Field(
        default=None,
        max_length=128,
        description="`next_cursor` from the previous page.",
    )


class ClickExportQuery(ClickRange):
    format: Literal["csv", "json"] = Field(
        default="csv", description="File format of the export."
    )


HISTOGRAM_MAX_RANGE = timedelta(days=31)


class ClickHistogramQuery(ClickFilters):
    from_: datetime = Field(
        alias="from",
        description="Start of the window, inclusive. ISO 8601, naive means UTC.",
    )
    to: datetime | None = Field(
        default=None,
        description="End of the window, exclusive. Defaults to now.",
    )
    buckets: int = Field(
        default=60,
        ge=10,
        le=240,
        description="Target bucket count. The width is the smallest step that fits.",
    )

    @model_validator(mode="after")
    def _check_range(self) -> ClickHistogramQuery:
        self.from_ = _utc(self.from_)  # type: ignore[assignment]
        self.to = _utc(self.to) or datetime.now(timezone.utc)
        if self.from_ >= self.to:
            raise ValueError("from must be before to")
        if self.to - self.from_ > HISTOGRAM_MAX_RANGE:
            raise ValueError("range cannot exceed 31 days")
        return self
