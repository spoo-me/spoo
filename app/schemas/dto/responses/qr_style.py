"""Response DTOs for QR styles and logos."""

from __future__ import annotations

from app.schemas.dto.base import ResponseBase
from app.schemas.models.qr_style import (
    DotStyle,
    MarkerBorder,
    MarkerCenter,
    QrLogo,
    QrLogoDoc,
    QrStyle,
)


class QrStyleResponse(ResponseBase):
    dot_style: DotStyle
    marker_border: MarkerBorder
    marker_center: MarkerCenter
    color: str
    logo: QrLogo
    logo_url: str | None = None

    @classmethod
    def from_model(cls, style: QrStyle | None) -> QrStyleResponse | None:
        if style is None:
            return None
        return cls(**style.model_dump())


class QrLogoResponse(ResponseBase):
    id: str
    url: str
    name: str

    @classmethod
    def from_doc(cls, logo: QrLogoDoc) -> QrLogoResponse:
        return cls(**logo.model_dump())


class QrLogoListResponse(ResponseBase):
    logos: list[QrLogoResponse]
