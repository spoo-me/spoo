"""Repository for the `csam_incidents` MongoDB audit collection.

Stores metadata only (timestamps, SHA-256 hash, R2 key, uploader id/email,
affected link ids, and remediation counts). Raw image bytes are never
stored in MongoDB.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId
from pymongo.errors import PyMongoError

from app.infrastructure.logging import get_logger
from app.repositories.base import BaseRepository

log = get_logger(__name__)


class CsamIncidentRepository(BaseRepository[None]):
    async def record(self, incident: dict) -> ObjectId:
        """Insert a CSAM takedown audit document and return its ``_id``."""
        doc = {
            **incident,
            "created_at": incident.get("created_at") or datetime.now(timezone.utc),
        }
        try:
            result = await self._col.insert_one(doc)
            return result.inserted_id
        except PyMongoError as exc:
            log.error(
                "repo_csam_incident_insert_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

    async def find_by_sha256(self, sha256: str) -> list[dict]:
        """Return all incident records for a given image SHA-256."""
        digest = sha256.strip().lower()
        try:
            cursor = self._col.find({"sha256": digest}).sort("created_at", -1)
            return await cursor.to_list(length=None)
        except PyMongoError as exc:
            log.error(
                "repo_csam_incident_find_failed",
                collection=self._collection_name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
