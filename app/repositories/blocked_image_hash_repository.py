"""Repository for the `blocked_image_hashes` MongoDB collection.

Each document's ``_id`` is the lowercase 64-char SHA-256 hex digest of an
image confirmed banned (e.g. via a Cloudflare CSAM match). Using ``_id``
gives an O(1) indexed lookup on every image upload with no extra index.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId
from pymongo.errors import PyMongoError

from app.infrastructure.logging import get_logger
from app.repositories.base import BaseRepository

log = get_logger(__name__)


class BlockedImageHashRepository(BaseRepository[None]):
    async def is_blocked(self, sha256: str) -> bool:
        """Return True when *sha256* is on the banned-image list."""
        digest = sha256.strip().lower()
        if not digest:
            return False
        try:
            doc = await self._col.find_one({"_id": digest}, {"_id": 1})
            return doc is not None
        except PyMongoError as exc:
            log.error(
                "repo_blocked_image_check_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def add(
        self,
        sha256: str,
        *,
        reason: str = "csam",
        source: str = "cloudflare_csam",
        incident_id: ObjectId | None = None,
    ) -> bool:
        """Idempotently record *sha256* as blocked.

        Returns True when newly inserted, False when already present.
        """
        digest = sha256.strip().lower()
        now = datetime.now(timezone.utc)
        doc: dict = {
            "_id": digest,
            "reason": reason,
            "source": source,
            "created_at": now,
        }
        if incident_id is not None:
            doc["incident_id"] = incident_id
        try:
            res = await self._col.update_one(
                {"_id": digest},
                {"$setOnInsert": doc},
                upsert=True,
            )
            return res.upserted_id is not None
        except PyMongoError as exc:
            log.error(
                "repo_blocked_image_add_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
