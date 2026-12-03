"""
GET /api/v1/clicks/live — Server-Sent Events: your clicks as they happen
GET /api/v1/clicks      — your clicks, newest first, cursor-paginated

Pro feature (`live_click_stream`), signed-in dashboard session only: the
browser's EventSource cannot send an Authorization header, so the stream
authenticates by cookie like the rest of the dashboard.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from dependencies import (
    ClickHistorySvc,
    Entitled,
    EntitlementSvc,
    FeatureFlagSvc,
    JwtUser,
    UserRepo,
)
from dependencies.services import LiveClickStreamSvc
from middleware.openapi import ERROR_RESPONSES
from middleware.rate_limiter import Limits, limiter
from routes.api_v1._helpers import parse_object_id
from schemas.dto.requests.clicks import ClickHistoryQuery
from schemas.dto.responses.clicks import ClickHistoryResponse
from schemas.models.user import UserStatus
from services.feature_flag_service import LIVE_CLICK_STREAM_FLAG

router = APIRouter(tags=["Clicks"])

_BAD_LINK = "Invalid link id"


@router.get(
    "/clicks/live",
    responses={
        **ERROR_RESPONSES,
        200: {
            "description": "A `text/event-stream` of `click` events.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
    operation_id="streamClicks",
    summary="Stream Your Clicks Live",
)
@limiter.limit(Limits.LIVE_STREAM)
async def stream_clicks_v1(
    request: Request,
    user: JwtUser,
    entitlements: Entitled,
    flag_svc: FeatureFlagSvc,
    live: LiveClickStreamSvc,
    entitlement_svc: EntitlementSvc,
    user_repo: UserRepo,
    link: Annotated[
        str | None,
        Query(description="Only clicks on this link (its `_id`)."),
    ] = None,
) -> StreamingResponse:
    """Server-Sent Events. Each click on any of your links arrives as

    ```
    id: <stream id>
    event: click
    data: <click row JSON>
    ```

    A `: ping` comment follows every 15 seconds of quiet. Reconnect with the
    `Last-Event-ID` header to resume (the browser does this itself); the
    server keeps about the last 500 clicks for a few minutes. Clicks made
    while no stream was open are not replayed, use `GET /clicks` for those.

    At most 5 streams can be open per account, more answer `429`.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    if link is not None:
        parse_object_id(link, message=_BAD_LINK)
    session = await live.open(str(user.user_id), request.headers.get("last-event-id"))

    async def recheck() -> str | None:
        doc = await user_repo.find_by_id(user.user_id)
        if doc is None or doc.status is not UserStatus.ACTIVE:
            return "unauthorized"
        resolved = await entitlement_svc.resolve_for(user.user_id)
        if not resolved.has(LIVE_CLICK_STREAM_FLAG) or not await flag_svc.is_enabled(
            LIVE_CLICK_STREAM_FLAG, user
        ):
            return "plan_required"
        return None

    return StreamingResponse(
        session.events(
            link=link, is_disconnected=request.is_disconnected, recheck=recheck
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/clicks",
    responses=ERROR_RESPONSES,
    operation_id="listClicks",
    summary="List Your Recent Clicks",
)
@limiter.limit(Limits.DASHBOARD_READ)
async def list_clicks_v1(
    request: Request,
    query: Annotated[ClickHistoryQuery, Query()],
    user: JwtUser,
    entitlements: Entitled,
    flag_svc: FeatureFlagSvc,
    history: ClickHistorySvc,
) -> ClickHistoryResponse:
    """Your clicks across every link, newest first. Pass `next_cursor` back
    as `before` for the next older page; it is `null` on the last page.

    Rows carry the same fields as the live stream and never the visitor's IP.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.

    **Rate Limits**: 60/min
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    url_id = parse_object_id(query.link, message=_BAD_LINK) if query.link else None
    return await history.page(
        user.user_id, limit=query.limit, before=query.before, url_id=url_id
    )
