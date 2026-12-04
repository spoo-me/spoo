"""Request DTOs for QR styles and logos."""

from __future__ import annotations

from pydantic import Field, model_validator

from app.schemas.dto.base import RequestBase
from app.schemas.models.qr_style import (
    DotStyle,
    MarkerBorder,
    MarkerCenter,
    QrLogo,
    QrStyle,
)


class QrStyleRequest(RequestBase):
    dot_style: DotStyle = Field(default="square", description="Shape of each module.")
    marker_border: MarkerBorder = Field(
        default="rounded-square", description="Shape of the three corner markers."
    )
    marker_center: MarkerCenter = Field(
        default="circle", description="Shape inside each corner marker."
    )
    color: str = Field(
        default="#1B1B1F",
        pattern=r"^#[0-9A-Fa-f]{6}$",
        description="Ink color as #RRGGBB. The background is always white.",
    )
    logo: QrLogo = Field(
        default="spoo",
        description=(
            "Center mark: `spoo`, `none`, or `custom` (one of your uploaded "
            "logos, named by `logo_url`). Anything but `spoo` needs the Pro plan."
        ),
    )
    logo_url: str | None = Field(
        default=None,
        description="With `logo: custom`, the `url` of one of your logos from GET /me/qr-logos.",
    )

    @model_validator(mode="after")
    def _logo_url_only_for_custom(self) -> QrStyleRequest:
        if self.logo == "custom" and not self.logo_url:
            raise ValueError("logo_url is required when logo is custom")
        if self.logo != "custom":
            self.logo_url = None
        return self

    def to_model(self) -> QrStyle:
        return QrStyle(**self.model_dump())


class QrLogoUploadRequest(RequestBase):
    image: str = Field(
        description="The logo as a base64 data URI (png, jpeg or webp), up to 512 KB."
    )
    name: str = Field(
        default="", max_length=80, description="A label to tell logos apart."
    )
