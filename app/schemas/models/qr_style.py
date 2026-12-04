"""How a link's QR code looks, and the logos an account can put in one."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DotStyle = Literal["square", "rounded", "extra-rounded"]
MarkerBorder = Literal["square", "rounded-square", "circle"]
MarkerCenter = Literal["square", "circle"]
QrLogo = Literal["spoo", "none", "custom"]


class QrStyle(BaseModel):
    dot_style: DotStyle = "square"
    marker_border: MarkerBorder = "rounded-square"
    marker_center: MarkerCenter = "circle"
    color: str = Field(default="#1B1B1F", pattern=r"^#[0-9A-Fa-f]{6}$")
    logo: QrLogo = "spoo"
    # One of the owner's uploaded logos; set only when logo is "custom".
    logo_url: str | None = None

    @property
    def needs_pro(self) -> bool:
        return self.logo != "spoo"


class QrLogoDoc(BaseModel):
    """An uploaded logo. ``id`` is the image's sha256, so a repeat upload
    of the same file finds the logo it already made."""

    id: str
    url: str
    name: str = ""
