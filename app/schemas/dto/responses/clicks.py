"""One click as the dashboard shows it, on the live stream and in history.

The visitor's IP is deliberately not a field here.
"""

from __future__ import annotations

from pydantic import ConfigDict, Field

from app.schemas.dto.base import ResponseBase, UtcDatetime
from app.schemas.models.click import ClickDoc


class ClickRow(ResponseBase):
    click_id: str = Field(examples=["3f2b9c1e5a7d4e8f9a0b1c2d3e4f5a6b"])
    clicked_at: UtcDatetime
    short_code: str = Field(examples=["launch"])
    url_id: str = Field(examples=["665f0c2f9e7a4b1d2c3d4e5f"])
    domain: str | None = Field(
        default=None, description="Custom domain, null for the default one."
    )
    country: str = Field(examples=["Germany"])
    city: str = Field(examples=["Berlin"])
    browser: str = Field(examples=["Chrome"])
    os: str = Field(examples=["Windows"])
    device: str | None = Field(
        default=None, description="mobile, tablet, desktop or unknown."
    )
    referrer: str | None = Field(default=None, examples=["t.co"])
    bot_name: str | None = None
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    variant_index: int | None = None
    trigger: str = Field(
        default="link", description="How the click arrived: link or qr."
    )
    redirect_ms: int | None = Field(
        default=None, description="Milliseconds the redirect took to answer."
    )
    destination: str | None = Field(
        default=None,
        description="Final URL the visitor was redirected to. Null for older clicks.",
    )

    @classmethod
    def from_doc(cls, doc: ClickDoc) -> ClickRow:
        return cls(
            click_id=doc.public_click_id,
            clicked_at=doc.clicked_at,
            short_code=doc.meta.short_code,
            url_id=str(doc.meta.url_id),
            domain=doc.meta.domain,
            country=doc.country,
            city=doc.city,
            browser=doc.browser,
            os=doc.os,
            device=doc.device,
            referrer=doc.referrer,
            bot_name=doc.bot_name,
            utm_source=doc.utm_source,
            utm_medium=doc.utm_medium,
            utm_campaign=doc.utm_campaign,
            variant_index=doc.variant_index,
            trigger=doc.trigger,
            redirect_ms=doc.redirect_ms,
            destination=doc.destination,
        )


class ClickHistoryResponse(ResponseBase):
    clicks: list[ClickRow]
    next_cursor: str | None = Field(
        default=None,
        description="Pass as `before` to get the next older page. Null on the last page.",
    )


class HistogramBucket(ResponseBase):
    t: UtcDatetime = Field(description="Bucket start, aligned to the interval in UTC.")
    total: int = Field(description="Clicks in the bucket.")
    bots: int = Field(description="Of those, clicks from bots.")


class ClickHistogramResponse(ResponseBase):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    interval_seconds: int = Field(description="Bucket width in seconds.")
    from_: UtcDatetime = Field(alias="from")
    to: UtcDatetime
    buckets: list[HistogramBucket] = Field(
        description="Every bucket in the range, zeros included, oldest first."
    )
