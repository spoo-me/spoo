"""
GET /api/v1/clicks/live — Server-Sent Events: your clicks as they happen
GET /api/v1/clicks      — your clicks, newest first, cursor-paginated
GET /api/v1/clicks/export — your clicks as a CSV or JSON download
GET /api/v1/clicks/histogram — click counts per time bucket for the timeline

Pro feature (`live_click_stream`), signed-in dashboard session only: the
browser's EventSource cannot send an Authorization header, so the stream
authenticates by cookie like the rest of the dashboard.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app.dependencies import (
    ClickHistorySvc,
    Entitled,
    EntitlementSvc,
    FeatureFlagSvc,
    JwtUser,
    UserRepo,
)
from app.dependencies.services import LiveClickStreamSvc
from app.middleware.openapi import ERROR_RESPONSES
from app.middleware.rate_limiter import Limits, limiter
from app.routes.api_v1._helpers import parse_object_id
from app.schemas.dto.requests.clicks import (
    ClickExportQuery,
    ClickFilters,
    ClickHistogramQuery,
    ClickHistoryQuery,
)
from app.schemas.dto.responses.clicks import (
    ClickHistogramResponse,
    ClickHistoryResponse,
)
from app.schemas.models.user import UserStatus
from app.services.click.export import csv_stream, json_stream
from app.services.feature_flag_service import LIVE_CLICK_STREAM_FLAG
from app.services.features.catalog import UNLIMITED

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
    filters: Annotated[ClickFilters, Query()],
) -> StreamingResponse:
    """Server-Sent Events. Each click on any of your links arrives as

    ```
    id: <stream id>
    event: click
    data: <click row JSON>
    ```

    Narrow the stream with `link`, `domain`, `short_code`, `country`, `city`,
    `browser`, `os`, `device`, `referrer`, `bot`, `utm_source`, `utm_medium`,
    `utm_campaign`, `variant` and `trigger` (`link` or `qr`). Filters combine with AND. For `domain`,
    `device`, `referrer`, `bot`, `utm_*` and `variant` an empty value matches
    clicks where that field is null (direct traffic, default domain, not a
    bot); an empty value on any other filter is `422`.

    A `: ping` comment follows every 15 seconds of quiet. Reconnect with the
    `Last-Event-ID` header to resume (the browser does this itself); the
    server keeps about the last 500 clicks for a few minutes. Clicks made
    while no stream was open are not replayed, use `GET /clicks` for those.

    At most 5 streams can be open per account, more answer `429`.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    _check_link(filters)
    session = await live.open(str(user.user_id), request.headers.get("last-event-id"))

    async def recheck() -> str | None:
        if user.token_exp is not None and time.time() >= user.token_exp:
            return "unauthorized"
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
            filters=filters, is_disconnected=request.is_disconnected, recheck=recheck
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
    Filter with `link`, `domain`, `short_code`, `country`, `city`, `browser`,
    `os`, `device`, `referrer`, `bot`, `utm_source`, `utm_medium`,
    `utm_campaign`, `variant` and `trigger` (`link` or `qr`; AND-combined,
    exact match, 256 characters at most). For `domain`, `device`, `referrer`, `bot`, `utm_*` and `variant`
    an empty value matches clicks where that field is null; an empty value
    on any other filter is `422`.

    `from` (inclusive) and `to` (exclusive) are ISO 8601 times, naive means
    UTC, and `from` must be before `to`. They combine with `before`.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.

    **Rate Limits**: 60/min
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    _check_link(query)
    since = _bounded_since(query.from_, entitlements.limit("analytics_window_days"))
    return await history.page(
        user.user_id,
        limit=query.limit,
        before=query.before,
        filters=query,
        since=since,
        until=query.to,
    )


@router.get(
    "/clicks/histogram",
    responses=ERROR_RESPONSES,
    operation_id="clickHistogram",
    summary="Click Counts Over Time",
)
@limiter.limit(Limits.DASHBOARD_READ)
async def click_histogram_v1(
    request: Request,
    query: Annotated[ClickHistogramQuery, Query()],
    user: JwtUser,
    entitlements: Entitled,
    flag_svc: FeatureFlagSvc,
    history: ClickHistorySvc,
) -> ClickHistogramResponse:
    """Click counts per time bucket across your links, for the timeline above
    the click table. Takes the same filters as `GET /clicks`.

    `from` is required, `to` defaults to now, and the range is at most 31
    days. `buckets` (10 to 240, default 60) is a target: the server uses the
    smallest of 1s, 5s, 10s, 15s, 30s, 1m, 5m, 10m, 15m, 30m, 1h, 3h, 6h, 12h
    or 1d that gives at most that many buckets, aligned to UTC multiples of
    the step. Every bucket in range is returned, empty ones as zeros. `bots`
    counts the clicks that carry a bot name.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.

    **Rate Limits**: 60/min
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    _check_link(query)
    until = query.to or datetime.now(timezone.utc)
    return await history.histogram(
        user.user_id,
        since=query.from_,
        until=until,
        buckets=query.buckets,
        filters=query,
    )


@router.get(
    "/clicks/export",
    responses={
        **ERROR_RESPONSES,
        200: {
            "description": "A `text/csv` or `application/json` attachment.",
            "content": {
                "text/csv": {"schema": {"type": "string"}},
                "application/json": {"schema": {"type": "array", "items": {}}},
            },
        },
    },
    operation_id="exportClicks",
    summary="Export Your Clicks",
)
@limiter.limit(Limits.EXPORT)
async def export_clicks_v1(
    request: Request,
    query: Annotated[ClickExportQuery, Query()],
    user: JwtUser,
    entitlements: Entitled,
    flag_svc: FeatureFlagSvc,
    history: ClickHistorySvc,
) -> StreamingResponse:
    """Download your clicks, newest first, as `format=csv` (default) or
    `format=json`. At most 50,000 rows; narrow the range with the same filters
    as `GET /clicks`, including `from` and `to`.

    Columns: `clicked_at`, `click_id`, `domain`, `short_code`, `url_id`,
    `country`, `city`, `browser`, `os`, `device`, `referrer`, `bot_name`,
    `utm_source`, `utm_medium`, `utm_campaign`, `variant_index`, `trigger`,
    `redirect_ms`. CSV leaves null cells empty and prefixes cells that start
    with `=`, `+`, `-`, `@`, tab or carriage return with an apostrophe so
    spreadsheets do not run them as formulas. The visitor's IP is never
    included.

    **Authentication**: Dashboard session cookie. **Plan**: Pro.

    **Rate Limits**: 10/min
    """
    await flag_svc.require(LIVE_CLICK_STREAM_FLAG, user, entitlements=entitlements)
    _check_link(query)
    rows = history.export(
        user.user_id, filters=query, since=query.from_, until=query.to
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if query.format == "json":
        body, media_type = json_stream(rows), "application/json"
    else:
        body, media_type = csv_stream(rows), "text/csv; charset=utf-8"
    return StreamingResponse(
        body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="spoo-clicks-{stamp}.{query.format}"',
            "Cache-Control": "no-store",
        },
    )


def _check_link(filters: ClickFilters) -> None:
    if filters.link is not None:
        parse_object_id(filters.link, message=_BAD_LINK)


def _bounded_since(since: datetime | None, window_days: int) -> datetime | None:
    if window_days == UNLIMITED:
        return since
    earliest = datetime.now(timezone.utc) - timedelta(days=window_days)
    if since is None or since < earliest:
        return earliest
    return since
