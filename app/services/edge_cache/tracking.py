"""Who may have edge-served clicks recorded.

One rule for both ends: promotion stamps ``track`` into the KV entry and
the ingest endpoint re-checks it per click, so a lapsed owner stops
accumulating clicks within one request instead of one KV TTL.
"""

from __future__ import annotations

from bson import ObjectId

from app.schemas.models.base import ANONYMOUS_OWNER_ID
from app.services.entitlements.service import EntitlementService

EDGE_TRACKING_FEATURE = "viral_full_tracking"


async def owner_tracks_edge_clicks(
    entitlements: EntitlementService | None,
    owner_id: str | None,
    *,
    if_degraded: bool,
) -> bool:
    """Whether the owner holds the full-tracking feature right now.

    ``if_degraded`` is the answer when the entitlement stores are down:
    promotion says no (it can retry next window), ingest says yes (the
    edge only stamped ``track`` for an owner who had it minutes ago, and
    dropping the click would lose it for good).
    """
    if (
        entitlements is None
        or not owner_id
        or owner_id == str(ANONYMOUS_OWNER_ID)
        or not ObjectId.is_valid(owner_id)
    ):
        return False
    resolved = await entitlements.resolve_for(ObjectId(owner_id))
    if resolved.degraded:
        return if_degraded
    return resolved.has(EDGE_TRACKING_FEATURE)
