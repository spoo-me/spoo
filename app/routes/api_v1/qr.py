"""GET /api/v1/qr/{alias} — branded QR image for a short link.

Proxies the internal qr service (qr.spoo.me's renderer on the shared
compose network) so the public URL lives on the app domain and rides the
app's rate limits. The encoded content carries ?qr=1, the scan-tracking
contract the redirect records as trigger=qr. `/{alias}.qr` in the
redirect router serves the same image through the same helper.
"""

from __future__ import annotations

import hashlib
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Query, Request, Response

from app.config import AppSettings
from app.dependencies import Settings, UrlSvc
from app.errors import QrServiceError
from app.middleware.openapi import ERROR_RESPONSES, PUBLIC_SECURITY
from app.middleware.rate_limiter import Limits, limiter
from app.services.url_service import UrlService

router = APIRouter(tags=["Public"])

# Rides the ETag so a server-side restyle invalidates client caches.
_DESIGN_VERSION = "1"
_CACHE_CONTROL = "public, max-age=3600"


async def qr_image_response(
    request: Request,
    url_service: UrlService,
    settings: AppSettings,
    alias: str,
    size: int,
) -> Response:
    """Resolve the alias, then serve its branded QR PNG from the qr service."""
    alias = unquote(alias)
    url_data, _schema = await url_service.resolve(alias)

    etag = (
        '"'
        + hashlib.sha256(
            f"{url_data.alias}|{size}|{_DESIGN_VERSION}".encode()
        ).hexdigest()
        + '"'
    )
    # Same weak-compare handling as the emoji set endpoint (RFC 9110 §13.1.2);
    # a hit skips the upstream render entirely.
    if_none_match = request.headers.get("if-none-match", "")
    tags = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
    if etag in tags or "*" in tags:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": _CACHE_CONTROL},
        )

    content = f"{settings.app_url.rstrip('/')}/{url_data.alias}?qr=1"
    try:
        upstream = await request.app.state.http_client.get(
            f"{settings.qr_service_url.rstrip('/')}/api/v1/branded",
            params={"content": content, "size": size},
        )
    except httpx.HTTPError as exc:
        raise QrServiceError("The QR renderer is unreachable.") from exc
    if upstream.status_code != 200:
        raise QrServiceError("The QR renderer failed to produce an image.")

    return Response(
        content=upstream.content,
        media_type="image/png",
        headers={"ETag": etag, "Cache-Control": _CACHE_CONTROL},
    )


@router.get(
    "/qr/{alias}",
    responses=ERROR_RESPONSES,
    openapi_extra=PUBLIC_SECURITY,
    operation_id="getQrCode",
    summary="QR Code Image",
)
@limiter.limit(Limits.QR_IMAGE)
async def qr_code_image(
    alias: str,
    request: Request,
    url_service: UrlSvc,
    settings: Settings,
    size: int = Query(512, ge=64, le=1000, description="Image size in pixels."),
) -> Response:
    """The branded QR code for a short link, as a PNG.

    The code encodes the short URL with the scan-tracking parameter, so
    scans show up in the link's analytics as trigger=qr clicks. A friendly
    alias of this image also lives at `/{alias}.qr` on the main domain.

    **Authentication**: None. Only resolvable aliases answer; unknown
    aliases 404.

    **Rate Limits**: 30/min, 2,000/day.
    """
    return await qr_image_response(request, url_service, settings, alias, size)
