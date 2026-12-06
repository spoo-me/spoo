"""Repository for the append-only ``entitlement_events`` audit collection."""

from __future__ import annotations

from datetime import datetime

from bson import ObjectId

from app.repositories.base import BaseRepository
from app.schemas.models.entitlement_event import (
    EntitlementEventDoc,
    EntitlementEventKind,
)

_VERSIONLESS_KINDS = (EntitlementEventKind.REMINDER_SENT.value,)


class EntitlementEventRepository(BaseRepository[EntitlementEventDoc]):
    async def append(self, event: EntitlementEventDoc) -> ObjectId:
        return await self._insert(event.to_mongo())

    async def count_for(self, user_id: ObjectId) -> int:
        """The user's entitlement version: one per write that changed what
        they hold. Reminder events are audit only and do not bump it."""
        return await self._count(
            {"user_id": user_id, "kind": {"$nin": list(_VERSIONLESS_KINDS)}}
        )

    async def has_reminder(
        self, user_id: ObjectId, kind: EntitlementEventKind, period: str
    ) -> bool:
        doc = await self._find_one_raw(
            {"user_id": user_id, "kind": kind.value, "period": period}, {"_id": 1}
        )
        return doc is not None

    async def has_welcome_eligible_change_since(
        self, user_id: ObjectId, since: datetime
    ) -> bool:
        """True if a recent change activated Paddle Pro from free, lapsed,
        grace, or a manual grant rather than a routine renewal."""
        doc = await self._find_one_raw(
            {
                "user_id": user_id,
                "kind": EntitlementEventKind.SUBSCRIPTION_CHANGED.value,
                "at": {"$gte": since},
                "after.provider": "paddle",
                "after.status": "active",
                "$or": [
                    {"before": None},
                    {"before.provider": "manual"},
                    {"before.status": {"$in": ["lapsed", "grace"]}},
                ],
            },
            {"_id": 1},
        )
        return doc is not None

    async def users_with_override_writes_since(self, since: datetime) -> list[ObjectId]:
        return await self._col.distinct(
            "user_id",
            {
                "kind": {
                    "$in": [
                        EntitlementEventKind.OVERRIDE_GRANTED.value,
                        EntitlementEventKind.OVERRIDE_REVOKED.value,
                    ]
                },
                "at": {"$gte": since},
            },
        )

    async def delete_by_user(self, user_id: ObjectId) -> int:
        return await self._delete_many({"user_id": user_id})
