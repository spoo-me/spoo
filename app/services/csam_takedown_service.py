"""CSAM takedown and hash-ban orchestration.

Cloudflare's CSAM Scanning Tool hashes images passing through the proxied
R2 custom domain, blocks matches at the edge (HTTP 451), reports to NCMEC,
and emails the matched URL/path. This service handles spoo's side in one
idempotent call:

1. Parse the flagged URL, R2 key, or bare SHA-256 to extract asset kind,
   owner storage prefix, and SHA-256 digest.
2. Resolve the uploader via ``users.storage_prefix`` and every affected
   link, profile picture, and QR logo.
3. Strip the asset, optionally block affected links, and evict Redis +
   Edge KV so nothing stale keeps serving.
4. Delete the public R2 object, record a metadata-only incident in
   ``csam_incidents``, and ban the SHA-256 in ``blocked_image_hashes`` so
   no account can re-upload the file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from bson import ObjectId

from app.infrastructure.logging import get_logger
from app.schemas.models.user import UserStatus
from app.services.edge_cache.contract import cache_key

if TYPE_CHECKING:
    from app.infrastructure.cache.url_cache import UrlCache
    from app.infrastructure.cloudflare_kv import CloudflareKVClient
    from app.infrastructure.storage.r2 import R2StorageClient
    from app.repositories.blocked_image_hash_repository import (
        BlockedImageHashRepository,
    )
    from app.repositories.csam_incident_repository import CsamIncidentRepository
    from app.repositories.url_repository import UrlRepository
    from app.repositories.user_repository import UserRepository

log = get_logger(__name__)

_KEY_RE = re.compile(
    r"^(?P<kind>og|profile-pictures|qr-logos)/(?P<prefix>[0-9a-f]{16})/"
    r"(?P<sha256>[0-9a-f]{64})(?:\.[a-z0-9]+)?$",
    re.IGNORECASE,
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_R2_IMAGE_PREFIXES = ("og/", "profile-pictures/", "qr-logos/")


def _url_matches_target(
    url: str | None, *, public_url: str | None, sha256: str | None
) -> bool:
    if not url:
        return False
    if public_url and url == public_url:
        return True
    if sha256:
        tail = url.rsplit("/", 1)[-1].split("?", 1)[0].split("#", 1)[0].lower()
        digest = sha256.lower()
        return tail == digest or tail.startswith(f"{digest}.")
    return False


def _key_matches_sha256(key: str, sha256: str) -> bool:
    tail = key.rsplit("/", 1)[-1].lower()
    digest = sha256.lower()
    return tail == digest or tail.startswith(f"{digest}.")


@dataclass(frozen=True)
class ParsedAssetTarget:
    key: str | None
    public_url: str | None
    asset_kind: str
    owner_prefix: str | None
    sha256: str | None


def parse_r2_asset_target(
    target: str, *, public_base_url: str | None = None
) -> ParsedAssetTarget:
    """Parse a flagged URL, R2 object key, path, or bare SHA-256 hex string."""
    raw = target.strip()
    if not raw:
        raise ValueError("Target URL, R2 key, or SHA-256 is required")

    if _SHA256_RE.match(raw):
        return ParsedAssetTarget(
            key=None,
            public_url=None,
            asset_kind="unknown",
            owner_prefix=None,
            sha256=raw.lower(),
        )

    base = (public_base_url or "").rstrip("/")
    public_url: str | None = None
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        key = parsed.path.lstrip("/")
        if not key:
            raise ValueError("Target URL has no object path")
        public_url = f"{parsed.scheme}://{parsed.netloc}/{key}"
    else:
        key = raw.lstrip("/").split("?", 1)[0].split("#", 1)[0]
        if not key:
            raise ValueError("Target R2 key is empty")
        if base:
            public_url = f"{base}/{key}"

    m = _KEY_RE.match(key)
    if m is None:
        return ParsedAssetTarget(
            key=key,
            public_url=public_url,
            asset_kind="unknown",
            owner_prefix=None,
            sha256=None,
        )
    return ParsedAssetTarget(
        key=key,
        public_url=public_url,
        asset_kind=m.group("kind").lower(),
        owner_prefix=m.group("prefix").lower(),
        sha256=m.group("sha256").lower(),
    )


@dataclass(frozen=True)
class CsamTakedownResult:
    dry_run: bool
    key: str | None
    public_url: str | None
    asset_kind: str
    owner_prefix: str | None
    sha256: str | None
    owner_id: str | None
    owner_email: str | None
    affected_url_ids: list[str]
    links_remediated: int
    cache_invalidated: int
    pfp_cleared: bool
    qr_logos_removed: int
    r2_deleted: bool
    user_suspended: bool
    hash_newly_blocked: bool
    incident_id: str | None


class CsamTakedownService:
    def __init__(
        self,
        *,
        user_repo: UserRepository,
        url_repo: UrlRepository,
        blocked_hashes: BlockedImageHashRepository,
        incidents: CsamIncidentRepository,
        url_cache: UrlCache | None = None,
        edge_kv: CloudflareKVClient | None = None,
        r2_storage: R2StorageClient | None = None,
        public_base_url: str | None = None,
        system_default_domain: str = "spoo.me",
    ) -> None:
        self._user_repo = user_repo
        self._url_repo = url_repo
        self._blocked_hashes = blocked_hashes
        self._incidents = incidents
        self._url_cache = url_cache
        self._edge_kv = edge_kv
        self._r2_storage = r2_storage
        self._public_base_url = public_base_url
        self._system_domain = system_default_domain

    async def takedown(
        self,
        target: str,
        *,
        source: str = "cloudflare_csam",
        reason: str = "csam_image",
        block_links: bool = True,
        suspend_user: bool = False,
        report_ref: str | None = None,
        note: str | None = None,
        dry_run: bool = False,
    ) -> CsamTakedownResult:
        """Resolve, neutralize, and audit a flagged image asset across all accounts."""
        parsed = parse_r2_asset_target(target, public_base_url=self._public_base_url)

        owner = (
            await self._user_repo.find_by_storage_prefix(parsed.owner_prefix)
            if parsed.owner_prefix
            else None
        )
        affected_links = (
            await self._url_repo.find_by_image_url(
                parsed.public_url, sha256=parsed.sha256
            )
            if (parsed.public_url or parsed.sha256)
            else []
        )
        affected_ids = [link.id for link in affected_links if link.id is not None]

        affected_users: dict[ObjectId, object] = {}
        if owner is not None and owner.id is not None:
            affected_users[owner.id] = owner
        if parsed.public_url or parsed.sha256:
            for user_doc in await self._user_repo.find_by_image_asset(
                image_url=parsed.public_url, sha256=parsed.sha256
            ):
                if user_doc.id is not None:
                    affected_users[user_doc.id] = user_doc
        for link in affected_links:
            if (
                link.owner_id is not None
                and link.owner_id not in affected_users
                and isinstance(link.owner_id, ObjectId)
            ):
                link_owner = await self._user_repo.find_by_id(link.owner_id)
                if link_owner is not None and link_owner.id is not None:
                    affected_users[link_owner.id] = link_owner
        if owner is None and len(affected_users) == 1:
            owner = next(iter(affected_users.values()))

        user_actions: list[tuple[object, bool, list[str]]] = []
        for u in affected_users.values():
            pfp_match = bool(
                u.pfp is not None
                and _url_matches_target(
                    u.pfp.url, public_url=parsed.public_url, sha256=parsed.sha256
                )
            )
            logo_ids = [
                logo.id
                for logo in u.qr_logos
                if (parsed.sha256 and logo.id.lower() == parsed.sha256.lower())
                or _url_matches_target(
                    logo.url, public_url=parsed.public_url, sha256=parsed.sha256
                )
            ]
            user_actions.append((u, pfp_match, logo_ids))

        any_pfp_matches = any(pfp_m for _, pfp_m, _ in user_actions)
        total_logo_matches = sum(len(lids) for _, _, lids in user_actions)

        if dry_run:
            return CsamTakedownResult(
                dry_run=True,
                key=parsed.key,
                public_url=parsed.public_url,
                asset_kind=parsed.asset_kind,
                owner_prefix=parsed.owner_prefix,
                sha256=parsed.sha256,
                owner_id=str(owner.id) if owner and owner.id else None,
                owner_email=owner.email if owner else None,
                affected_url_ids=[str(uid) for uid in affected_ids],
                links_remediated=len(affected_links),
                cache_invalidated=0,
                pfp_cleared=any_pfp_matches,
                qr_logos_removed=total_logo_matches,
                r2_deleted=False,
                user_suspended=bool(suspend_user and bool(affected_users)),
                hash_newly_blocked=False,
                incident_id=None,
            )

        # Ban the SHA-256 first so partial failures still stop exact re-uploads.
        hash_newly_blocked = False
        if parsed.sha256:
            hash_newly_blocked = await self._blocked_hashes.add(
                parsed.sha256,
                reason=reason,
                source=source,
            )

        links_remediated = 0
        if (parsed.public_url or parsed.sha256) and affected_links:
            links_remediated = await self._url_repo.remediate_image_url(
                parsed.public_url,
                sha256=parsed.sha256,
                block_links=block_links,
                reason=reason,
            )

        cache_invalidated = await self._evict_links(affected_links)

        pfp_cleared = False
        qr_logos_removed = 0
        user_suspended = False
        for u, pfp_match, logo_ids in user_actions:
            if u.id is None:
                continue
            if pfp_match and await self._user_repo.update(
                u.id, {"$set": {"pfp": None}}
            ):
                pfp_cleared = True
            if logo_ids:
                await self._user_repo.update(
                    u.id,
                    {"$pull": {"qr_logos": {"id": {"$in": logo_ids}}}},
                )
                qr_logos_removed += len(logo_ids)
            if suspend_user and await self._user_repo.update(
                u.id,
                {"$set": {"status": UserStatus.INACTIVE.value}},
            ):
                user_suspended = True

        r2_deleted = await self._delete_r2_objects(parsed)

        incident_id: ObjectId = await self._incidents.record(
            {
                "sha256": parsed.sha256,
                "object_key": parsed.key,
                "public_url": parsed.public_url,
                "asset_kind": parsed.asset_kind,
                "owner_prefix": parsed.owner_prefix,
                "owner_id": owner.id if owner is not None else None,
                "owner_email": owner.email if owner is not None else None,
                "affected_owner_ids": list(affected_users.keys()),
                "source": source,
                "reason": reason,
                "report_ref": report_ref,
                "note": note,
                "affected_url_ids": affected_ids,
                "links_remediated": links_remediated,
                "links_blocked": links_remediated if block_links else 0,
                "pfp_cleared": pfp_cleared,
                "qr_logos_removed": qr_logos_removed,
                "r2_deleted": r2_deleted,
                "user_suspended": user_suspended,
                "created_at": datetime.now(timezone.utc),
            }
        )

        log.warning(
            "csam_takedown_completed",
            incident_id=str(incident_id),
            sha256=parsed.sha256,
            key=parsed.key,
            asset_kind=parsed.asset_kind,
            owner_id=str(owner.id) if owner and owner.id else None,
            affected_owners=len(affected_users),
            links_remediated=links_remediated,
            cache_invalidated=cache_invalidated,
            pfp_cleared=pfp_cleared,
            qr_logos_removed=qr_logos_removed,
            r2_deleted=r2_deleted,
            user_suspended=user_suspended,
            hash_newly_blocked=hash_newly_blocked,
        )
        return CsamTakedownResult(
            dry_run=False,
            key=parsed.key,
            public_url=parsed.public_url,
            asset_kind=parsed.asset_kind,
            owner_prefix=parsed.owner_prefix,
            sha256=parsed.sha256,
            owner_id=str(owner.id) if owner and owner.id else None,
            owner_email=owner.email if owner else None,
            affected_url_ids=[str(uid) for uid in affected_ids],
            links_remediated=links_remediated,
            cache_invalidated=cache_invalidated,
            pfp_cleared=pfp_cleared,
            qr_logos_removed=qr_logos_removed,
            r2_deleted=r2_deleted,
            user_suspended=user_suspended,
            hash_newly_blocked=hash_newly_blocked,
            incident_id=str(incident_id),
        )

    async def _delete_r2_objects(self, parsed: ParsedAssetTarget) -> bool:
        if self._r2_storage is None or not self._r2_storage.is_configured:
            return False
        keys: set[str] = set()
        if parsed.key:
            keys.add(parsed.key)
        if parsed.sha256:
            for prefix in _R2_IMAGE_PREFIXES:
                for key in await self._r2_storage.list_keys(prefix):
                    if _key_matches_sha256(key, parsed.sha256):
                        keys.add(key)
        deleted_any = False
        for key in sorted(keys):
            if await self._r2_storage.delete_object(key):
                deleted_any = True
        return deleted_any

    async def _evict_links(self, links) -> int:
        evicted = 0
        for link in links:
            domain = link.domain or self._system_domain
            if self._url_cache is not None:
                await self._url_cache.invalidate(link.alias, domain)
                evicted += 1
            if self._edge_kv is not None:
                await self._edge_kv.delete(cache_key(domain, link.alias))
        return evicted
