"""The logos an account can put in the middle of its QR codes.

Uploads ride the same R2 plumbing and abuse gates as profile pictures and
og:images (services.image_ingest), under qr-logos/{prefix}/.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.errors import NotFoundError, ValidationError
from app.infrastructure.logging import get_logger
from app.schemas.models.qr_style import QrLogoDoc
from app.services.image_ingest import (
    ImageHashBlocklist,
    decode_image_data_uri,
    reject_if_image_blocked,
    resolve_owner_prefix,
    split_image_data_uri,
)
from app.shared.image_sniff import EXT

if TYPE_CHECKING:
    from bson import ObjectId

    from app.infrastructure.storage.r2 import R2StorageClient
    from app.repositories.user_repository import UserRepository

log = get_logger(__name__)

MAX_LOGOS = 20


class QrLogoService:
    def __init__(
        self,
        user_repo: UserRepository,
        *,
        r2_storage: R2StorageClient | None = None,
        upload_max_bytes: int = 512_000,
        key_secret: str = "",
        blocked_image_hashes: ImageHashBlocklist | None = None,
    ) -> None:
        self._user_repo = user_repo
        self._r2_storage = r2_storage
        self._upload_max_bytes = upload_max_bytes
        self._key_secret = key_secret
        self._blocked_image_hashes = blocked_image_hashes

    async def list(self, user_id: ObjectId) -> list[QrLogoDoc]:
        user = await self._user_repo.find_by_id(user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user.qr_logos

    async def add(self, user_id: ObjectId, image: str, name: str) -> QrLogoDoc:
        logos = await self.list(user_id)
        parts = split_image_data_uri(image)
        if parts is None:
            raise ValidationError(
                "image must be a base64 data URI (image/png, image/jpeg, image/webp)",
                field="image",
            )
        if self._r2_storage is None or not self._r2_storage.is_configured:
            raise ValidationError(
                "Image upload is not available on this deployment", field="image"
            )
        fmt, b64 = parts
        decoded = decode_image_data_uri(
            fmt, b64, max_bytes=self._upload_max_bytes, field="image"
        )
        digest = await reject_if_image_blocked(
            decoded.data,
            blocklist=self._blocked_image_hashes,
            field="image",
            owner_id=user_id,
        )
        existing = next((logo for logo in logos if logo.id == digest), None)
        if existing is not None:
            return existing
        if len(logos) >= MAX_LOGOS:
            raise ValidationError(
                f"You can keep up to {MAX_LOGOS} logos; remove one first",
                field="image",
            )
        prefix = await resolve_owner_prefix(user_id, self._key_secret, self._user_repo)
        key = f"qr-logos/{prefix}/{digest}.{EXT[decoded.info.format]}"
        url = await self._r2_storage.put_object(
            key, decoded.data, content_type=decoded.content_type
        )
        logo = QrLogoDoc(id=digest, url=url, name=name)
        added = await self._user_repo.add_qr_logo(
            user_id, logo.model_dump(), max_logos=MAX_LOGOS
        )
        if not added:
            refreshed = await self.list(user_id)
            duplicate = next((item for item in refreshed if item.id == digest), None)
            if duplicate is not None:
                return duplicate
            raise ValidationError(
                f"You can keep up to {MAX_LOGOS} logos; remove one first",
                field="image",
            )
        log.info(
            "qr_logo_uploaded",
            user_id=str(user_id),
            bytes=len(decoded.data),
            format=decoded.info.format,
        )
        return logo

    async def remove(self, user_id: ObjectId, logo_id: str) -> None:
        """Links already using the logo keep drawing it: the object stays."""
        if not any(logo.id == logo_id for logo in await self.list(user_id)):
            raise NotFoundError("Logo not found")
        await self._user_repo.update(user_id, {"$pull": {"qr_logos": {"id": logo_id}}})

    async def require_owned(self, user_id: ObjectId, url: str | None) -> None:
        if url is None or not any(logo.url == url for logo in await self.list(user_id)):
            raise ValidationError(
                "logo_url must be one of your uploaded logos", field="logo_url"
            )
