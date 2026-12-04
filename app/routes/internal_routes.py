"""Machine-to-machine endpoints. Never in the public OpenAPI."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.dependencies import ClickSink, EntitlementSvc, Settings, UrlSvc
from app.dependencies.infra import get_redis
from app.errors import NotFoundError, ValidationError
from app.middleware.rate_limiter import limiter
from app.services.edge_cache.clicks import EdgeClickIngestor, verify_signature

router = APIRouter(prefix="/internal/v1")


@router.post("/edge-clicks", include_in_schema=False)
@limiter.exempt
async def ingest_edge_clicks(
    request: Request,
    settings: Settings,
    url_service: UrlSvc,
    entitlements: EntitlementSvc,
    click_sink: ClickSink,
    redis_client=Depends(get_redis),
) -> JSONResponse:
    secrets = settings.edge_cache.clicks_secrets
    if not secrets:
        raise NotFoundError("not found")

    body = await request.body()
    verify_signature(
        secrets,
        key_id=request.headers.get("X-Spoo-Edge-Key-Id"),
        timestamp=request.headers.get("X-Spoo-Edge-Timestamp"),
        signature=request.headers.get("X-Spoo-Edge-Signature"),
        body=body,
    )

    try:
        clicks = json.loads(body)["clicks"]
    except (ValueError, KeyError, TypeError):
        raise ValidationError("body must be {clicks: [...]}") from None
    if not isinstance(clicks, list):
        raise ValidationError("clicks must be a list")

    dedupe_redis = getattr(request.app.state, "queue_redis", None) or redis_client
    ingestor = EdgeClickIngestor(url_service, entitlements, click_sink, dedupe_redis)
    result = await ingestor.ingest(clicks)
    return JSONResponse(result.to_dict())
