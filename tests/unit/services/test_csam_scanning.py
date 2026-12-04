"""Tests for CSAM scanning primitives: hash blocklist, R2 cache warm, and takedown."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bson import ObjectId

from app.errors import ValidationError
from app.infrastructure.storage.r2 import R2StorageClient, is_r2_dev_url
from app.schemas.models.qr_style import QrLogoDoc
from app.schemas.models.user import ProfilePicture, UserStatus
from app.services.csam_takedown_service import (
    CsamTakedownService,
    parse_r2_asset_target,
)
from app.services.meta_tags.images import ingest_meta_image
from app.services.meta_tags.validator import MetaImageValidator
from app.services.profile_picture_service import ProfilePictureService
from app.services.qr_logo_service import QrLogoService

OWNER = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
LINK_ID = ObjectId("bbbbbbbbbbbbbbbbbbbbbbbb")
INCIDENT_ID = ObjectId("cccccccccccccccccccccccc")
PREFIX = "0123456789abcdef"
DIGEST = "a" * 64


def _png_bytes(width=4, height=4) -> bytes:
    ihdr = struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00"
    chunk = (
        struct.pack(">I", 13)
        + b"IHDR"
        + ihdr
        + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    )
    return b"\x89PNG\r\n\x1a\n" + chunk


def _data_uri(data: bytes) -> str:
    return f"data:image/png;base64,{base64.b64encode(data).decode()}"


class _StubBlocklist:
    def __init__(self, blocked: set[str] | None = None) -> None:
        self.blocked = {h.lower() for h in (blocked or set())}
        self.added: list[tuple[str, str, str, ObjectId | None]] = []

    async def is_blocked(self, sha256: str) -> bool:
        return sha256.lower() in self.blocked

    async def add(
        self,
        sha256: str,
        *,
        reason: str = "csam",
        source: str = "cloudflare_csam",
        incident_id: ObjectId | None = None,
    ) -> bool:
        d = sha256.lower()
        is_new = d not in self.blocked
        self.blocked.add(d)
        self.added.append((d, reason, source, incident_id))
        return is_new


class TestParseTarget:
    def test_parses_full_og_url(self):
        parsed = parse_r2_asset_target(
            f"https://media.spoo.me/og/{PREFIX}/{DIGEST}.png"
        )
        assert parsed.key == f"og/{PREFIX}/{DIGEST}.png"
        assert parsed.public_url == f"https://media.spoo.me/og/{PREFIX}/{DIGEST}.png"
        assert parsed.asset_kind == "og"
        assert parsed.owner_prefix == PREFIX
        assert parsed.sha256 == DIGEST

    def test_parses_leading_slash_path_with_base_url(self):
        parsed = parse_r2_asset_target(
            f"/profile-pictures/{PREFIX}/{DIGEST}.webp?v=1",
            public_base_url="https://media.spoo.me/",
        )
        assert parsed.key == f"profile-pictures/{PREFIX}/{DIGEST}.webp"
        assert (
            parsed.public_url
            == f"https://media.spoo.me/profile-pictures/{PREFIX}/{DIGEST}.webp"
        )
        assert parsed.asset_kind == "profile-pictures"
        assert parsed.owner_prefix == PREFIX
        assert parsed.sha256 == DIGEST

    def test_parses_bare_qr_logo_key(self):
        parsed = parse_r2_asset_target(
            f"qr-logos/{PREFIX}/{DIGEST}.jpg",
            public_base_url="https://media.spoo.me",
        )
        assert parsed.asset_kind == "qr-logos"
        assert parsed.owner_prefix == PREFIX
        assert parsed.sha256 == DIGEST

    def test_parses_bare_sha256(self):
        parsed = parse_r2_asset_target(DIGEST.upper())
        assert parsed.key is None
        assert parsed.public_url is None
        assert parsed.sha256 == DIGEST

    def test_rejects_empty_target(self):
        with pytest.raises(ValueError):
            parse_r2_asset_target("   ")


class TestHashBlocklistGates:
    @pytest.mark.asyncio
    async def test_meta_image_upload_rejects_blocked_hash(self):
        data = _png_bytes()
        digest = hashlib.sha256(data).hexdigest()
        storage = MagicMock(is_configured=True, put_object=AsyncMock())
        blocklist = _StubBlocklist({digest})

        with pytest.raises(ValidationError) as exc:
            await ingest_meta_image(
                _data_uri(data),
                owner_id=OWNER,
                storage=storage,
                max_bytes=512_000,
                blocked_image_hashes=blocklist,
            )

        assert exc.value.field == "meta_tags.image"
        storage.put_object.assert_not_called()

    @pytest.mark.asyncio
    async def test_profile_picture_upload_rejects_blocked_hash(self):
        data = _png_bytes()
        digest = hashlib.sha256(data).hexdigest()
        user_doc = SimpleNamespace(id=OWNER, storage_prefix=PREFIX)
        user_repo = MagicMock(find_by_id=AsyncMock(return_value=user_doc))
        storage = MagicMock(is_configured=True, put_object=AsyncMock())
        svc = ProfilePictureService(
            user_repo,
            r2_storage=storage,
            blocked_image_hashes=_StubBlocklist({digest}),
        )

        with pytest.raises(ValidationError) as exc:
            await svc.upload_picture(OWNER, _data_uri(data))

        assert exc.value.field == "image"
        storage.put_object.assert_not_called()

    @pytest.mark.asyncio
    async def test_qr_logo_upload_rejects_blocked_hash(self):
        data = _png_bytes()
        digest = hashlib.sha256(data).hexdigest()
        user_doc = SimpleNamespace(id=OWNER, storage_prefix=PREFIX, qr_logos=[])
        user_repo = MagicMock(find_by_id=AsyncMock(return_value=user_doc))
        storage = MagicMock(is_configured=True, put_object=AsyncMock())
        svc = QrLogoService(
            user_repo,
            r2_storage=storage,
            blocked_image_hashes=_StubBlocklist({digest}),
        )

        with pytest.raises(ValidationError) as exc:
            await svc.add(OWNER, _data_uri(data), "Logo")

        assert exc.value.field == "image"
        storage.put_object.assert_not_called()

    @pytest.mark.asyncio
    async def test_external_meta_validator_clears_blocked_hash(self):
        data = _png_bytes()
        digest = hashlib.sha256(data).hexdigest()
        url_repo = MagicMock(
            clear_meta_image=AsyncMock(return_value=True),
            record_meta_image_validation=AsyncMock(),
        )
        url_cache = MagicMock(invalidate=AsyncMock())
        validator = MetaImageValidator(
            url_repo,
            url_cache,
            blocked_image_hashes=_StubBlocklist({digest}),
        )
        fetched = SimpleNamespace(data=data, content_type="image/png")

        with patch(
            "app.services.meta_tags.validator.fetch_public_image",
            AsyncMock(return_value=fetched),
        ):
            await validator.consume(
                {
                    "url_id": str(LINK_ID),
                    "alias": "abc",
                    "domain": "spoo.me",
                    "image_url": "https://cdn.example.com/bad.png",
                }
            )

        url_repo.clear_meta_image.assert_awaited_once_with(
            LINK_ID, "https://cdn.example.com/bad.png"
        )
        url_repo.record_meta_image_validation.assert_not_called()
        url_cache.invalidate.assert_awaited_once_with("abc", "spoo.me")


class TestR2WarmOnPut:
    def test_is_r2_dev_url(self):
        assert is_r2_dev_url("https://pub-1234.r2.dev") is True
        assert is_r2_dev_url("https://r2.dev/foo") is True
        assert is_r2_dev_url("https://media.spoo.me") is False
        assert is_r2_dev_url(None) is False

    @pytest.mark.asyncio
    async def test_put_warms_custom_domain_in_background(self):
        put_resp = SimpleNamespace(status_code=200, text="", headers={})
        get_resp = SimpleNamespace(
            status_code=200, text="", headers={"cf-cache-status": "MISS"}
        )
        http = MagicMock(request=AsyncMock(side_effect=[put_resp, get_resp]))
        client = R2StorageClient(
            http_client=http,
            account_id="acct",
            access_key_id="ak",
            secret_access_key="sk",
            bucket="spoo-media",
            public_base_url="https://media.spoo.me",
            warm_on_put=True,
        )

        url = await client.put_object(
            f"og/{PREFIX}/{DIGEST}.png", b"png", content_type="image/png"
        )
        await asyncio.gather(*list(client._bg_tasks))

        assert url == f"https://media.spoo.me/og/{PREFIX}/{DIGEST}.png"
        assert http.request.await_count == 2
        assert http.request.await_args_list[1].args[:2] == ("GET", url)

    @pytest.mark.asyncio
    async def test_put_skips_warm_for_r2_dev(self):
        put_resp = SimpleNamespace(status_code=200, text="", headers={})
        http = MagicMock(request=AsyncMock(return_value=put_resp))
        client = R2StorageClient(
            http_client=http,
            account_id="acct",
            access_key_id="ak",
            secret_access_key="sk",
            bucket="spoo-media",
            public_base_url="https://pub-abc123.r2.dev",
            warm_on_put=True,
        )

        await client.put_object(
            f"og/{PREFIX}/{DIGEST}.png", b"png", content_type="image/png"
        )
        assert len(client._bg_tasks) == 0
        assert http.request.await_count == 1

    @pytest.mark.asyncio
    async def test_warm_failure_does_not_fail_put(self):
        put_resp = SimpleNamespace(status_code=200, text="", headers={})
        http = MagicMock(
            request=AsyncMock(side_effect=[put_resp, RuntimeError("network down")])
        )
        client = R2StorageClient(
            http_client=http,
            account_id="acct",
            access_key_id="ak",
            secret_access_key="sk",
            bucket="spoo-media",
            public_base_url="https://media.spoo.me",
            warm_on_put=True,
        )

        url = await client.put_object(
            f"og/{PREFIX}/{DIGEST}.png", b"png", content_type="image/png"
        )
        await asyncio.gather(*list(client._bg_tasks))
        assert url == f"https://media.spoo.me/og/{PREFIX}/{DIGEST}.png"


class TestCsamTakedownService:
    @pytest.mark.asyncio
    async def test_full_takedown_remediates_links_cache_r2_user_and_bans_hash(self):
        key = f"qr-logos/{PREFIX}/{DIGEST}.png"
        other_key = f"og/0123456789abcdef/{DIGEST}.png"
        public_url = f"https://media.spoo.me/{key}"
        owner = SimpleNamespace(
            id=OWNER,
            email="bad@example.com",
            pfp=ProfilePicture(url=public_url, source="upload"),
            qr_logos=[QrLogoDoc(id=DIGEST, url=public_url, name="Bad")],
        )
        other_owner_id = ObjectId()
        other_owner = SimpleNamespace(
            id=other_owner_id,
            email="copy@example.com",
            pfp=None,
            qr_logos=[
                QrLogoDoc(
                    id=DIGEST, url=f"https://media.spoo.me/{other_key}", name="Copy"
                )
            ],
        )
        link = SimpleNamespace(
            id=LINK_ID, alias="promo", domain="go.acme.dev", owner_id=OWNER
        )

        user_repo = MagicMock(
            find_by_storage_prefix=AsyncMock(return_value=owner),
            find_by_image_asset=AsyncMock(return_value=[owner, other_owner]),
            find_by_id=AsyncMock(return_value=owner),
            update=AsyncMock(return_value=True),
        )
        url_repo = MagicMock(
            find_by_image_url=AsyncMock(return_value=[link]),
            remediate_image_url=AsyncMock(return_value=1),
        )
        blocklist = _StubBlocklist()
        incidents = MagicMock(record=AsyncMock(return_value=INCIDENT_ID))
        url_cache = MagicMock(invalidate=AsyncMock())
        edge_kv = MagicMock(delete=AsyncMock())
        r2 = MagicMock(
            is_configured=True,
            list_keys=AsyncMock(side_effect=[[other_key], [], [key]]),
            delete_object=AsyncMock(return_value=True),
        )

        svc = CsamTakedownService(
            user_repo=user_repo,
            url_repo=url_repo,
            blocked_hashes=blocklist,
            incidents=incidents,
            url_cache=url_cache,
            edge_kv=edge_kv,
            r2_storage=r2,
            public_base_url="https://media.spoo.me",
        )

        res = await svc.takedown(
            public_url,
            suspend_user=True,
            report_ref="CF-99",
            note="Cloudflare CSAM alert",
        )

        assert res.dry_run is False
        assert res.owner_id == str(OWNER)
        assert res.owner_email == "bad@example.com"
        assert res.affected_url_ids == [str(LINK_ID)]
        assert res.links_remediated == 1
        assert res.cache_invalidated == 1
        assert res.pfp_cleared is True
        assert res.qr_logos_removed == 2
        assert res.r2_deleted is True
        assert res.user_suspended is True
        assert res.hash_newly_blocked is True
        assert res.incident_id == str(INCIDENT_ID)

        url_repo.remediate_image_url.assert_awaited_once_with(
            public_url, sha256=DIGEST, block_links=True, reason="csam_image"
        )
        url_cache.invalidate.assert_awaited_once_with("promo", "go.acme.dev")
        edge_kv.delete.assert_awaited_once_with("cache:go.acme.dev:promo")
        r2.delete_object.assert_any_await(key)
        r2.delete_object.assert_any_await(other_key)
        assert DIGEST in blocklist.blocked
        user_repo.update.assert_any_await(
            OWNER, {"$set": {"status": UserStatus.INACTIVE.value}}
        )
        user_repo.update.assert_any_await(
            other_owner_id, {"$set": {"status": UserStatus.INACTIVE.value}}
        )

    @pytest.mark.asyncio
    async def test_dry_run_makes_zero_mutations(self):
        public_url = f"https://media.spoo.me/og/{PREFIX}/{DIGEST}.png"
        owner = SimpleNamespace(id=OWNER, email="u@example.com", pfp=None, qr_logos=[])
        link = SimpleNamespace(
            id=LINK_ID, alias="abc", domain="spoo.me", owner_id=OWNER
        )
        user_repo = MagicMock(
            find_by_storage_prefix=AsyncMock(return_value=owner),
            find_by_image_asset=AsyncMock(return_value=[]),
            find_by_id=AsyncMock(return_value=owner),
            update=AsyncMock(),
        )
        url_repo = MagicMock(
            find_by_image_url=AsyncMock(return_value=[link]),
            remediate_image_url=AsyncMock(),
        )
        blocklist = _StubBlocklist()
        incidents = MagicMock(record=AsyncMock())
        r2 = MagicMock(
            is_configured=True,
            list_keys=AsyncMock(return_value=[]),
            delete_object=AsyncMock(),
        )

        svc = CsamTakedownService(
            user_repo=user_repo,
            url_repo=url_repo,
            blocked_hashes=blocklist,
            incidents=incidents,
            r2_storage=r2,
        )

        res = await svc.takedown(public_url, suspend_user=True, dry_run=True)

        assert res.dry_run is True
        assert res.owner_id == str(OWNER)
        assert res.affected_url_ids == [str(LINK_ID)]
        assert res.user_suspended is True
        url_repo.remediate_image_url.assert_not_called()
        user_repo.update.assert_not_called()
        r2.delete_object.assert_not_called()
        incidents.record.assert_not_called()
        assert len(blocklist.blocked) == 0

    @pytest.mark.asyncio
    async def test_bare_sha256_takedown_sweeps_links_users_and_r2(self):
        other_key = f"og/0123456789abcdef/{DIGEST}.webp"
        link = SimpleNamespace(
            id=LINK_ID, alias="bare", domain="spoo.me", owner_id=OWNER
        )
        user_repo = MagicMock(
            find_by_storage_prefix=AsyncMock(),
            find_by_image_asset=AsyncMock(return_value=[]),
            find_by_id=AsyncMock(return_value=None),
            update=AsyncMock(return_value=True),
        )
        url_repo = MagicMock(
            find_by_image_url=AsyncMock(return_value=[link]),
            remediate_image_url=AsyncMock(return_value=1),
        )
        blocklist = _StubBlocklist()
        incidents = MagicMock(record=AsyncMock(return_value=INCIDENT_ID))
        r2 = MagicMock(
            is_configured=True,
            list_keys=AsyncMock(side_effect=[[other_key], [], []]),
            delete_object=AsyncMock(return_value=True),
        )

        svc = CsamTakedownService(
            user_repo=user_repo,
            url_repo=url_repo,
            blocked_hashes=blocklist,
            incidents=incidents,
            r2_storage=r2,
        )

        res = await svc.takedown(DIGEST, source="manual")

        assert res.sha256 == DIGEST
        assert res.hash_newly_blocked is True
        assert res.links_remediated == 1
        assert res.r2_deleted is True
        assert res.incident_id == str(INCIDENT_ID)
        assert DIGEST in blocklist.blocked
        url_repo.find_by_image_url.assert_awaited_once_with(None, sha256=DIGEST)
        r2.delete_object.assert_awaited_once_with(other_key)

    @pytest.mark.asyncio
    async def test_hash_is_banned_before_r2_delete_on_partial_failure(self):
        key = f"og/{PREFIX}/{DIGEST}.png"
        user_repo = MagicMock(
            find_by_storage_prefix=AsyncMock(return_value=None),
            find_by_image_asset=AsyncMock(return_value=[]),
            update=AsyncMock(),
        )
        url_repo = MagicMock(
            find_by_image_url=AsyncMock(return_value=[]),
            remediate_image_url=AsyncMock(return_value=0),
        )
        blocklist = _StubBlocklist()
        incidents = MagicMock(record=AsyncMock(return_value=INCIDENT_ID))
        r2 = MagicMock(
            is_configured=True,
            list_keys=AsyncMock(return_value=[]),
            delete_object=AsyncMock(side_effect=RuntimeError("r2 outage")),
        )

        svc = CsamTakedownService(
            user_repo=user_repo,
            url_repo=url_repo,
            blocked_hashes=blocklist,
            incidents=incidents,
            r2_storage=r2,
        )

        with pytest.raises(RuntimeError, match="r2 outage"):
            await svc.takedown(f"https://media.spoo.me/{key}")
        assert DIGEST in blocklist.blocked


class TestCsamRepositoryAndCli:
    @pytest.mark.asyncio
    async def test_url_repo_remediates_qr_logo_field_and_cross_account_sha256(self):
        from datetime import datetime, timezone

        from app.repositories.url_repository import UrlRepository
        from tests.fake_mongo import FakeCollection

        col = FakeCollection("urlsV2")
        now = datetime.now(timezone.utc)
        url_a = f"https://media.spoo.me/qr-logos/{PREFIX}/{DIGEST}.png"
        url_b = f"https://media.spoo.me/og/1111222233334444/{DIGEST}.png"
        await col.insert_one(
            {
                "_id": ObjectId(),
                "alias": "qrlink",
                "long_url": "https://example.com/a",
                "domain": "spoo.me",
                "owner_id": OWNER,
                "status": "ACTIVE",
                "created_at": now,
                "qr_style": {"logo": "custom", "logo_url": url_a},
            }
        )
        await col.insert_one(
            {
                "_id": ObjectId(),
                "alias": "oglink",
                "long_url": "https://example.com/b",
                "domain": "spoo.me",
                "owner_id": ObjectId(),
                "status": "ACTIVE",
                "created_at": now,
                "meta_tags": {
                    "title": "Demo",
                    "image": url_b,
                    "image_meta": {"width": 100, "checked_at": now},
                },
            }
        )

        repo = UrlRepository(col)
        found = await repo.find_by_image_url(url_a, sha256=DIGEST)
        assert len(found) == 2

        modified = await repo.remediate_image_url(
            url_a, sha256=DIGEST, block_links=True, reason="csam_image"
        )
        assert modified == 2

        qr_doc = await col.find_one({"alias": "qrlink"})
        assert qr_doc["qr_style"]["logo"] == "none"
        assert qr_doc["qr_style"]["logo_url"] is None
        assert "logo_kind" not in qr_doc["qr_style"]
        assert qr_doc["status"] == "BLOCKED"

        og_doc = await col.find_one({"alias": "oglink"})
        assert og_doc["meta_tags"]["image"] is None
        assert og_doc["meta_tags"]["image_meta"] is None
        assert og_doc["status"] == "BLOCKED"

    @pytest.mark.asyncio
    async def test_cli_run_exits_cleanly_and_closes_http_client(self, monkeypatch):
        import argparse
        from unittest.mock import patch

        import scripts.csam_takedown as cli
        from app.services.csam_takedown_service import CsamTakedownResult

        fake_mongo = MagicMock()
        fake_mongo.close = AsyncMock()
        fake_mongo.__getitem__ = MagicMock(return_value=MagicMock())
        fake_result = CsamTakedownResult(
            dry_run=True,
            key=None,
            public_url=None,
            asset_kind="unknown",
            owner_prefix=None,
            sha256=DIGEST,
            owner_id=None,
            owner_email=None,
            affected_url_ids=[],
            links_remediated=0,
            cache_invalidated=0,
            pfp_cleared=False,
            qr_logos_removed=0,
            r2_deleted=False,
            user_suspended=False,
            hash_newly_blocked=False,
            incident_id=None,
        )

        with (
            patch.object(cli, "AsyncMongoClient", return_value=fake_mongo),
            patch.object(
                cli.CsamTakedownService,
                "takedown",
                new=AsyncMock(return_value=fake_result),
            ),
        ):
            args = argparse.Namespace(
                target=DIGEST,
                dry_run=True,
                no_block_links=False,
                suspend_user=False,
                source="cloudflare_csam",
                report_ref=None,
                note=None,
            )
            rc = await cli._run(args)
        assert rc == 0
        fake_mongo.close.assert_awaited_once()
