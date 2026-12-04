"""Unit tests for CSAM repositories and UserRepository.find_by_image_asset."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId
from pymongo.errors import PyMongoError

from app.repositories.blocked_image_hash_repository import BlockedImageHashRepository
from app.repositories.csam_incident_repository import CsamIncidentRepository
from app.repositories.user_repository import UserRepository
from tests.fake_mongo import FakeCollection


def _user_doc(
    *,
    email: str = "u@example.com",
    pfp_url: str | None = None,
    qr_logos: list[dict] | None = None,
) -> dict:
    doc: dict = {
        "_id": ObjectId(),
        "email": email,
        "password_hash": "hash",
        "email_verified": True,
        "status": "ACTIVE",
        "auth_providers": [],
        "qr_logos": qr_logos or [],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    if pfp_url is not None:
        doc["pfp"] = {"url": pfp_url, "source": "upload"}
    return doc


class TestBlockedImageHashRepository:
    async def test_add_is_idempotent_and_is_blocked_normalizes_digest(self):
        col = FakeCollection("blocked_image_hashes")
        repo = BlockedImageHashRepository(col)
        digest = "a" * 64
        incident_id = ObjectId()

        assert await repo.is_blocked("") is False
        assert await repo.is_blocked("   ") is False
        assert await repo.is_blocked(digest) is False

        assert await repo.add(f"  {digest.upper()}  ", incident_id=incident_id) is True
        assert await repo.add(digest) is False
        assert await repo.is_blocked(digest.upper()) is True
        assert col.docs[0]["incident_id"] == incident_id

    async def test_reraises_pymongo_errors(self):
        col = MagicMock()
        col.name = "blocked_image_hashes"
        col.find_one = AsyncMock(side_effect=PyMongoError("boom"))
        col.update_one = AsyncMock(side_effect=PyMongoError("boom"))
        repo = BlockedImageHashRepository(col)

        with pytest.raises(PyMongoError):
            await repo.is_blocked("b" * 64)
        with pytest.raises(PyMongoError):
            await repo.add("b" * 64)


class TestCsamIncidentRepository:
    async def test_record_and_find_by_sha256_sorted_newest_first(self):
        col = FakeCollection("csam_incidents")
        repo = CsamIncidentRepository(col)
        digest = "c" * 64
        t1 = datetime.now(timezone.utc) - timedelta(hours=2)
        t2 = datetime.now(timezone.utc) - timedelta(hours=1)

        id1 = await repo.record({"sha256": digest, "r2_key": "og/1", "created_at": t1})
        id2 = await repo.record({"sha256": digest, "r2_key": "og/2", "created_at": t2})
        await repo.record({"sha256": "d" * 64, "r2_key": "og/other"})

        found = await repo.find_by_sha256(f"  {digest.upper()} ")
        assert [d["_id"] for d in found] == [id2, id1]

    async def test_reraises_pymongo_errors(self):
        col = MagicMock()
        col.name = "csam_incidents"
        col.insert_one = AsyncMock(side_effect=PyMongoError("insert failed"))
        col.find = MagicMock(side_effect=PyMongoError("find failed"))
        repo = CsamIncidentRepository(col)

        with pytest.raises(PyMongoError):
            await repo.record({"sha256": "e" * 64})
        with pytest.raises(PyMongoError):
            await repo.find_by_sha256("e" * 64)


class TestUserRepositoryFindByImageAsset:
    async def test_matches_pfp_and_qr_logos_by_url_or_sha256(self):
        col = FakeCollection("users")
        repo = UserRepository(col)
        digest = "f" * 64

        u_pfp_url = _user_doc(
            email="pfp@example.com",
            pfp_url=f"https://cdn.spoo.me/profile-pictures/u1/{digest}.webp",
        )
        u_logo_id = _user_doc(
            email="logoid@example.com",
            qr_logos=[
                {
                    "id": digest,
                    "url": "https://cdn.spoo.me/qr-logos/legacy/custom-name.png",
                }
            ],
        )
        u_logo_url = _user_doc(
            email="logourl@example.com",
            qr_logos=[
                {
                    "id": "other-id",
                    "url": f"https://cdn.spoo.me/qr-logos/u3/{digest.upper()}.png",
                }
            ],
        )
        u_other = _user_doc(
            email="other@example.com",
            pfp_url="https://cdn.spoo.me/profile-pictures/u4/clean.webp",
            qr_logos=[{"id": "0" * 64, "url": "https://cdn.spoo.me/qr-logos/u4/0.png"}],
        )
        for doc in (u_pfp_url, u_logo_id, u_logo_url, u_other):
            await col.insert_one(doc)

        assert await repo.find_by_image_asset() == []

        by_sha = await repo.find_by_image_asset(sha256=digest.upper())
        assert {u.id for u in by_sha} == {
            u_pfp_url["_id"],
            u_logo_id["_id"],
            u_logo_url["_id"],
        }

        by_pfp_url = await repo.find_by_image_asset(image_url=u_pfp_url["pfp"]["url"])
        assert [u.id for u in by_pfp_url] == [u_pfp_url["_id"]]

        by_logo_url = await repo.find_by_image_asset(
            image_url="https://cdn.spoo.me/qr-logos/legacy/custom-name.png"
        )
        assert [u.id for u in by_logo_url] == [u_logo_id["_id"]]
